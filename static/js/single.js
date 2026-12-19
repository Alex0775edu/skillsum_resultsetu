/**
 * Single Result lookup.
 *
 * Reuses the bulk pipeline end to end: the same connectors, the same portal
 * URL validation, the same job + token isolation and the same rate limits. It
 * simply starts a one-record batch and renders the result.
 */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);

  const modeBtnBulk = $("modeBtnBulk");
  const modeBtnSingle = $("modeBtnSingle");
  const singlePanel = $("singlePanel");
  const portalSelect = $("singlePortalSelect");
  const portalUrlInput = $("singlePortalUrl");
  const btnValidate = $("btnSingleValidate");
  const statusBox = $("singlePortalStatus");
  const statusName = $("singlePortalName");
  const statusText = $("singlePortalStatusText");
  const fieldsHost = $("singleFields");
  const btnFetch = $("btnSingleFetch");
  const btnReset = $("btnSingleReset");
  const statusLine = $("singleStatusLine");
  const resultPanel = $("singleResultPanel");

  let portals = [];
  let activePortal = null;      // {connector_id, name, required_fields}
  let validated = false;
  let jobId = null;
  let jobToken = "";
  let pollTimer = null;
  let lastRequest = null;

  function escapeHtml(value) {
    return String(value === null || value === undefined ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function icon(name) {
    return '<svg class="icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#i-' + name + '"></use></svg>';
  }

  function setStatus(message, tone) {
    statusLine.textContent = message || "";
    statusLine.style.color = tone === "error" ? "#B91C1C" : tone === "ok" ? "#2E7D32" : "var(--text-muted)";
  }

  function showPortalBox(ok, name, message) {
    statusBox.style.display = "flex";
    statusBox.className = "portal-status-box " + (ok ? "matched" : "unsupported");
    statusName.textContent = name || "Portal";
    statusText.textContent = message || "";
  }

  // --- Mode switch -------------------------------------------------------
  function showMode(mode) {
    const bulk = mode === "bulk";
    modeBtnBulk.classList.toggle("active", bulk);
    modeBtnSingle.classList.toggle("active", !bulk);
    modeBtnBulk.setAttribute("aria-selected", bulk ? "true" : "false");
    modeBtnSingle.setAttribute("aria-selected", bulk ? "false" : "true");
    document.querySelectorAll("#view-process .step-card").forEach((card) => {
      if (card.id === "singlePanel") return;
      if (bulk) {
        if (card.dataset.hiddenByMode === "1") {
          card.style.display = card.dataset.prevDisplay || "";
          delete card.dataset.hiddenByMode;
          delete card.dataset.prevDisplay;
        }
      } else if (card.style.display !== "none") {
        card.dataset.prevDisplay = card.style.display || "";
        card.style.display = "none";
        card.dataset.hiddenByMode = "1";
      }
    });
    singlePanel.style.display = bulk ? "none" : "block";
  }

  if (modeBtnBulk && modeBtnSingle) {
    modeBtnBulk.addEventListener("click", () => showMode("bulk"));
    modeBtnSingle.addEventListener("click", () => showMode("single"));
  }

  // --- Portal list + dynamic fields --------------------------------------
  async function loadPortals() {
    try {
      const res = await fetch("/api/portals");
      const data = await res.json();
      portals = data.portals || [];
    } catch (e) {
      portals = [];
    }
    if (!portalSelect) return;
    portalSelect.innerHTML = "";
    portals.forEach((portal) => {
      const option = document.createElement("option");
      option.value = portal.id;
      option.textContent = portal.name;
      portalSelect.appendChild(option);
    });
    if (portals.length) {
      portalSelect.value = portals[0].id;
      portalUrlInput.value = portals[0].default_url || "";
      renderFields(portals[0]);
    }
  }

  function renderFields(portal) {
    fieldsHost.innerHTML = "";
    if (!portal || !portal.required_fields) return;
    portal.required_fields.forEach((field) => {
      const group = document.createElement("div");
      group.className = "form-group";
      const inputId = "singleField_" + field.key;
      const label = document.createElement("label");
      label.setAttribute("for", inputId);
      label.textContent = field.label + (field.required ? "" : " (optional)");
      let input;
      if (field.type === "select" && Array.isArray(field.options) && field.options.length) {
        input = document.createElement("select");
        input.id = inputId;
        input.dataset.key = field.key;
        const placeholder = document.createElement("option");
        placeholder.value = "";
        placeholder.textContent = "Select " + field.label;
        input.appendChild(placeholder);
        field.options.forEach((opt) => {
          const option = document.createElement("option");
          option.value = opt.value;
          option.textContent = opt.label;
          input.appendChild(option);
        });
        if (field.options.length === 1) input.value = field.options[0].value;
      } else {
        input = document.createElement("input");
        input.type = "text";
        input.id = inputId;
        input.dataset.key = field.key;
        input.autocomplete = "off";
        input.placeholder = field.key === "dob" ? "DD/MM/YYYY" : "";
      }
      group.appendChild(label);
      group.appendChild(input);
      fieldsHost.appendChild(group);
    });
  }

  function portalById(id) {
    return portals.find((p) => p.id === id) || null;
  }

  if (portalSelect) {
    portalSelect.addEventListener("change", () => {
      const portal = portalById(portalSelect.value);
      if (!portal) return;
      portalUrlInput.value = portal.default_url || "";
      renderFields(portal);
      validated = false;
      statusBox.style.display = "none";
    });
  }

  document.querySelectorAll("#singleQuickBteup, #singleQuickDemo").forEach((btn) => {
    btn.addEventListener("click", () => {
      portalUrlInput.value = btn.getAttribute("data-url");
      validated = false;
      validatePortal();
    });
  });

  async function validatePortal() {
    const url = portalUrlInput.value.trim();
    if (!url) {
      setStatus("Enter the portal URL first.", "error");
      return false;
    }
    btnValidate.disabled = true;
    setStatus("Validating portal…");
    try {
      const res = await fetch("/api/portals/validate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: url })
      });
      const data = await res.json();
      if (data.valid && data.supported) {
        activePortal = {
          connector_id: data.connector_id,
          name: data.portal_name,
          required_fields: data.required_fields || []
        };
        validated = true;
        showPortalBox(true, data.portal_name, data.description || "Portal connector ready.");
        const oldNote = document.getElementById("singleServerSideNote");
        if (oldNote) oldNote.remove();
        if (data.server_side === false) {
          const note = document.createElement("div");
          note.id = "singleServerSideNote";
          note.className = "portal-status-box unsupported";
          note.style.display = "flex";
          note.style.marginTop = "0.6rem";
          note.innerHTML = "<div>" + icon("alert-triangle") + "</div><div><strong>This board cannot be queried from the server</strong>" +
            '<div style="font-size:0.85rem;">' + escapeHtml(data.server_side_note || "") +
            ' <a href="' + escapeHtml(portalUrlInput.value.trim()) + '" target="_blank" rel="noopener">Open the official portal</a></div></div>';
          statusBox.parentNode.insertBefore(note, statusBox.nextSibling);
        }
        renderFields(activePortal);
        setStatus("");
        return true;
      }
      validated = false;
      showPortalBox(false, data.portal_name || "Unsupported portal", data.message || "This portal is not supported yet.");
      setStatus("Portal not usable for a lookup.", "error");
      return false;
    } catch (e) {
      validated = false;
      setStatus("Could not validate the portal. Check your connection and try again.", "error");
      return false;
    } finally {
      btnValidate.disabled = false;
    }
  }

  if (btnValidate) btnValidate.addEventListener("click", validatePortal);

  // --- Lookup run ---------------------------------------------------------
  function collectStudent() {
    const student = {};
    fieldsHost.querySelectorAll("input[data-key], select[data-key]").forEach((input) => {
      student[input.dataset.key] = String(input.value || "").trim();
    });
    return student;
  }

  function renderResult(job) {
    const record = (job.results || [])[0];
    if (!record) {
      resultPanel.innerHTML = "";
      return;
    }

    if (record.status !== "Success" && record.status !== "Cached") {
      resultPanel.innerHTML =
        '<div class="portal-status-box unsupported" style="display:flex;">' +
        '<div>' + icon("alert-triangle") + '</div>' +
        '<div><strong>No result fetched</strong><div style="font-size:0.85rem;">' +
        escapeHtml(record.error_message || "The portal did not return a result for this student.") +
        "</div></div></div>";
      return;
    }

    const subjectRows = (record.subjects || []).map((s, idx) => {
      const total = (s.total_obtained !== null && s.total_obtained !== undefined)
        ? escapeHtml(s.total_obtained) + (s.total_max ? " / " + escapeHtml(s.total_max) : "")
        : "-";
      return "<tr>" +
        "<td>" + (idx + 1) + "</td>" +
        "<td>" + escapeHtml(s.code || "-") + "</td>" +
        "<td>" + escapeHtml(s.name || "-") + "</td>" +
        "<td>" + (s.theory_obtained !== null && s.theory_obtained !== undefined ? escapeHtml(s.theory_obtained) : "-") + "</td>" +
        "<td>" + (s.practical_obtained !== null && s.practical_obtained !== undefined ? escapeHtml(s.practical_obtained) : "-") + "</td>" +
        "<td>" + (s.internal_obtained !== null && s.internal_obtained !== undefined ? escapeHtml(s.internal_obtained) : "-") + "</td>" +
        "<td>" + total + "</td>" +
        "<td>" + escapeHtml(s.status || "-") + "</td>" +
        "</tr>";
    }).join("");

    const pdfLink = record.has_pdf
      ? '<a class="btn btn-primary" target="_blank" rel="noopener" href="' +
        escapeHtml(withToken("/api/download/" + job.job_id + "/pdf?enrollment=" + encodeURIComponent(record.enrollment))) +
        '">' + icon("download") + "<span>Download Marksheet</span></a>"
      : "";

    const packageLink = job.files && job.files.complete_zip
      ? '<a class="btn btn-secondary" href="' +
        escapeHtml(withToken("/api/download/" + job.job_id + "/complete_zip")) +
        '">' + icon("package") + "<span>Download Package</span></a>"
      : "";

    const flags = (record.verification_flags || []).length
      ? '<div class="portal-status-box unsupported" style="display:flex; margin-top:0.75rem;">' +
        "<div>" + icon("alert-triangle") + "</div><div><strong>Review needed</strong><div style=\"font-size:0.85rem;\">" +
        escapeHtml(record.verification_flags.join("; ")) + "</div></div></div>"
      : "";

    resultPanel.innerHTML =
      '<div class="step-card active" style="margin:0;">' +
      '<div class="step-header"><div class="step-number">2</div>' +
      '<div class="step-title">' + escapeHtml(record.student_name || record.enrollment) + "</div>" +
      '<div class="step-desc">' + escapeHtml(record.branch || "—") + " · " + escapeHtml(record.institute || "") + "</div></div>" +
      '<div class="metrics-cards" style="margin-bottom:0.75rem;">' +
      '<div class="metric-box total"><div class="metric-number">' + escapeHtml(record.enrollment) + '</div><div class="metric-title">Enrollment</div></div>' +
      '<div class="metric-box success"><div class="metric-number">' +
        (record.total_obtained !== null && record.total_obtained !== undefined ? escapeHtml(record.total_obtained) : "-") +
        (record.total_max ? " / " + escapeHtml(record.total_max) : "") + '</div><div class="metric-title">Total Marks</div></div>' +
      '<div class="metric-box total"><div class="metric-number">' +
        (record.overall_percentage !== null && record.overall_percentage !== undefined ? escapeHtml(record.overall_percentage) + "%" : "-") +
        '</div><div class="metric-title">Percentage</div></div>' +
      '<div class="metric-box ' + (String(record.result_status || "").toUpperCase().indexOf("PASS") >= 0 ? "success" : "failed") + '"><div class="metric-number">' + escapeHtml(record.result_status || "-") + '</div><div class="metric-title">Result</div></div>' +
      "</div>" +
      (subjectRows
        ? '<div class="table-container"><table><thead><tr><th>#</th><th>Code</th><th>Subject</th><th>Theory</th><th>Practical</th><th>Internal</th><th>Total</th><th>Status</th></tr></thead><tbody>' +
          subjectRows + "</tbody></table></div>"
        : "<p style=\"font-size:0.85rem;\">No subject-wise rows were extracted for this student.</p>") +
      flags +
      '<div style="margin-top:0.9rem; display:flex; gap:0.5rem; flex-wrap:wrap;">' + pdfLink + packageLink + "</div>" +
      "</div>";
  }

  function withToken(url) {
    if (!jobToken) return url;
    return url + (url.indexOf("?") >= 0 ? "&" : "?") + "token=" + encodeURIComponent(jobToken);
  }

  async function startLookup() {
    const student = collectStudent();
    if (!student.enrollment && !student.roll_number) {
      setStatus("Enrollment / roll number is required.", "error");
      return;
    }
    if (!validated || !activePortal) {
      const ok = await validatePortal();
      if (!ok) return;
    }

    lastRequest = {
      portal_url: portalUrlInput.value.trim(),
      connector_id: activePortal.connector_id,
      student: student,
      options: { download_pdf: true }
    };

    btnFetch.disabled = true;
    resultPanel.innerHTML = "";
    setStatus("Starting lookup…");

    try {
      const res = await fetch("/api/lookup/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(lastRequest)
      });
      const data = await res.json();
      if (!res.ok || !data.success) {
        setStatus(data.detail || "Could not start the lookup.", "error");
        btnFetch.disabled = false;
        return;
      }
      jobId = data.job_id;
      jobToken = data.job_token || "";
      btnReset.style.display = "inline-flex";
      setStatus("Fetching result from the portal…");
      poll();
    } catch (e) {
      setStatus("Network error while starting the lookup.", "error");
      btnFetch.disabled = false;
    }
  }

  function poll() {
    if (pollTimer) clearTimeout(pollTimer);
    pollTimer = setTimeout(async () => {
      try {
        const res = await fetch(withToken("/api/process/status/" + jobId));
        if (res.status === 404) {
          setStatus("This lookup was lost because the server restarted. Please run it again.", "error");
          btnFetch.disabled = false;
          return;
        }
        if (!res.ok) {
          pollTimer = setTimeout(poll, 1500);
          return;
        }
        const job = (await res.json()).job;
        if (job.status === "running" || job.status === "queued") {
          setStatus("Working… " + (job.current_display || job.percent + "%"));
          pollTimer = setTimeout(poll, 1200);
          return;
        }
        btnFetch.disabled = false;
        if (job.status === "completed") {
          setStatus("Done.", "ok");
          renderResult(job);
        } else if (job.status === "cancelled") {
          setStatus("Lookup cancelled.", "error");
        } else {
          setStatus("The portal lookup failed. " + ((job.recent_logs || []).slice(-1)[0] || ""), "error");
          renderResult(job);
        }
      } catch (e) {
        pollTimer = setTimeout(poll, 2000);
      }
    }, 800);
  }

  if (btnFetch) btnFetch.addEventListener("click", startLookup);

  if (btnReset) {
    btnReset.addEventListener("click", async () => {
      if (pollTimer) clearTimeout(pollTimer);
      if (jobId && jobToken) {
        try {
          await fetch(withToken("/api/cleanup/" + jobId), { method: "DELETE" });
        } catch (e) { /* ignore */ }
      }
      jobId = null;
      jobToken = "";
      resultPanel.innerHTML = "";
      setStatus("");
      btnFetch.disabled = false;
      btnReset.style.display = "none";
    });
  }

  loadPortals();
})();
