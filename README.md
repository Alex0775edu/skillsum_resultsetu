# SkillSum ResultSetu

> **Simplify bulk academic result processing.**

[![License: MIT](https://img.shields.io/badge/License-MIT-saddlebrown.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/python-3.9+-blue.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.100+-teal.svg)](https://fastapi.tiangolo.com)
[![Design: Brown & Cream](https://img.shields.io/badge/Design-Brown%20%26%20Cream-654321.svg)]()
[![Status: Live](https://img.shields.io/badge/Status-Live-success.svg)]()

**SkillSum ResultSetu** is an independent, free, and open-source academic result processing platform developed by **SkillSum Innovations**, founded by **Aditya Kumar**. It converts tedious manual marksheet queries into an automated bulk extraction pipeline for colleges, polytechnics, department heads, and educational administrators.

**Live app:** <https://skillsumresultsetu.vercel.app/> (deployed on Vercel; checked working on 20 Dec 2026)
Official Website: [https://skillsum.in/](https://skillsum.in/)

---

## 🌟 Key Highlights

- **100% Free & Open Source**: MIT Licensed with no subscriptions, paid APIs, user registration, accounts, or payment gates.
- **Dual Branding**: Developed by **SkillSum Innovations**, founded by **Aditya Kumar**.
- **Brown & Cream Design System**: Clean, premium, accessible visual identity (`#654321` Primary Brown, `#3E2723` Dark Brown, `#F8F1E5` Cream).
- **Dedicated 8-Step User Guide**: Complete workflow guide with troubleshooting and interactive FAQs for students and faculty.
- **Privacy-First Architecture**: Excel student spreadsheets are parsed locally inside the client browser. No persistent database of student records is maintained.
- **Pluggable Connector Architecture**: Modular adapter pattern allowing custom university portals (e.g., BTEUP, standard semester portals) to be connected cleanly without altering the core engine.
- **Comprehensive Dynamic Exports**:
  - **Consolidated Master Excel (`.xlsx`)**: Formatted master spreadsheet with student details, evaluated subjects, competition rankings (tied 1224), and cohort statistics.
  - **Subject-Wise Excel (`.xlsx`)**: Dedicated workbook tabs per subject displaying Theory, Practical, and Sessional components.
  - **Marksheets Archive (`.zip`)**: Compressed bundle of all downloaded student marksheet PDFs.
  - **Complete Package (`.zip`)**: Consolidated Excel, Subject-wise sheets, marksheets folder, and summary report.
- **Real-Time Progress & Retry**: Live progress bar, counters, privacy-masked terminal logs, safe job cancellation, and single-click retry for failed queries.
- **Security & Integrity**: Formula injection sanitization (CWE-1236), built-in SSRF guards, path traversal sanitizers, 5MB upload size limits, and a 30-minute automated Time-To-Live (TTL) temporary file purge.

---

## 🏗 System Architecture

```
skillsum-resultsetu/
├── connectors/               # Pluggable university portal connectors
│   ├── base.py              # BaseConnector, StudentResult, SubjectMarks
│   ├── bteup_connector.py   # BTEUP automation & CDP PDF capture
│   ├── demo_connector.py    # Reference demo college connector
│   └── registry.py          # Portal registry & SSRF-protected URL matching
├── engine/                  # Core processing engine
│   ├── analytics.py         # Academic rankings (1224), statistics, ResultVerifier
│   ├── excel_parser.py      # Column auto-detect (.xlsx/.xls) & deduplication
│   ├── exporter.py          # Dynamic OpenPyXL & zipfile exporters (Formula-safe)
│   ├── jobstore.py          # Durable job state: memory / file / Upstash REST
│   ├── processor.py         # Resumable job runner, retry queue, 30-min retention
│   └── security.py          # SSRF protection, path traversal sanitization
├── static/                  # Responsive web frontend (Brown & Cream Theme)
│   ├── css/style.css        # Responsive, accessible Brown & Cream design system
│   ├── js/app.js            # SPA routing & real-time live streaming
│   ├── js/translations.js   # Complete English & Hindi (हिन्दी) translations
│   ├── js/vendor/           # Self-contained offline client parsing (xlsx.full.min.js)
│   ├── manifest.json        # PWA application manifest
│   ├── sw.js                # Privacy-preserving Service Worker
│   ├── logo.webp            # SkillSum official brand logo
│   └── index.html           # 15 integrated views including User Guide & About
├── app.py                   # FastAPI web application server
├── brand_config.py          # Centralized branding & configuration module
├── result.py                # Preserved CLI runner
├── sample_students.xlsx     # Sample Excel template
├── requirements.txt         # Python dependencies
├── .env.example             # Environment configuration template
├── vercel.json              # Vercel deployment configuration
├── .gitignore               # Git ignore configuration
├── LICENSE                  # MIT License
├── test_suite.py            # Unit + API test suite (13 tests)
└── tests/                   # tests/test_durability.py, tests/production_check.py
```

---

## 🔒 Privacy & Data Flow

```
[User Excel File (.xlsx / .xls)]
             │
             ▼
┌─────────────────────────────────────────────────────────────┐
│                      CLIENT BROWSER                         │
│  1. Read ArrayBuffer via FileReader                         │
│  2. Local parsing using static/js/vendor/xlsx.full.min.js   │
│  3. Detect columns (Enrollment, DOB, Name) via synonyms     │
│  4. Calculate total rows, empty rows, duplicate rows        │
│  5. Render 10-row preview table inside browser RAM          │
│  * The original Excel spreadsheet is NEVER uploaded *       │
└─────────────────────────────────────────────────────────────┘
             │ Only validated query rows transmitted
             │ via POST /api/process/start_direct
             ▼
┌─────────────────────────────────────────────────────────────┐
│                      SERVER BACKEND                         │
│  1. Validate URL against SSRF (blocks private/loopback IPs) │
│  2. Route query to matching portal connector                │
│  3. Query portal via headless browser & CDP printToPDF      │
│  4. Extract subject marks from marksheet DOM                │
│  5. Generate Consolidated & Subject-wise XLSX (OpenPyXL)    │
│  6. Package into ZIP archives in temp_storage/{job_id}/     │
└─────────────────────────────────────────────────────────────┘
             │
             ▼
[User Downloads: XLSX / PDF / ZIP]
             │
      (After 30 minutes)
             │
             ▼
[Automatic TTL Purge deletes temp_storage/{job_id}/ from disk]
```

### Privacy Guarantees
1. **Zero Tracking**: No Google Analytics, cookies, advertising trackers, or external telemetry scripts.
2. **Masked Logs**: Application logs privacy-mask student roll numbers (e.g. `...4001`) and never record student names or marks in console logs.
3. **30-Minute Retention**: batch state and generated files expire 30 minutes after the batch starts. Expiry is enforced every time a batch is read, and every stored entry also carries its own expiry, so an abandoned batch disappears even on a host where no background thread runs.
4. **No Student Database**: nothing about a student survives its batch. The only optional external service is a shared job store (see "Serverless behaviour"), which holds batch state and generated files with the same 30-minute expiry and no student table.

---

## 🚀 Installation & Local Development

### Prerequisites
- Python 3.9 or higher.
- No browser is required: the BTEUP and RBSE connectors talk plain HTTP and the PDF reports are generated with ReportLab.

### 1. Clone the Repository
```bash
git clone https://github.com/Alex0775edu/skillsum_resultsetu.git
cd skillsum_resultsetu
```

### 2. Create and Activate a Virtual Environment
```bash
# Windows
python -m venv venv
venv\Scripts\activate

# Linux / macOS
python3 -m venv venv
source venv/bin/activate
```

### 3. Install Dependencies
```bash
pip install -r requirements.txt
```

### 4. Run the Web Application
```bash
python app.py
```
Open **`http://127.0.0.1:8000`** in your browser to launch the dashboard.

### 5. Running in Command-Line Mode (CLI) — legacy
`result.py` is the original single-user Selenium script kept for reference. It is **not** part of the web app, and Selenium is not a web dependency, so it needs extra setup:
```bash
pip install selenium            # plus a matching Chrome/ChromeDriver
python result.py
```

### 6. Run the Automated Test Suite
```bash
python -m unittest test_suite.py          # connectors, exports, API, security guards
python -m unittest discover -s tests      # durability: store backends, resume, retry, expiry
python tests/production_check.py --base http://127.0.0.1:8000   # live smoke + security checks
```

---

## 🌐 Supported Universities & Portals

1. **Board of Technical Education Uttar Pradesh (BTEUP)**:
   - Portal: `https://result.bteexam.com/even/main/rollno.aspx`
   - Required Fields: Enrollment Number, Date of Birth.
2. **Standard University Demo Portal**:
   - URL: `demo://standard-university` (offline demo connector, no network)
   - Required Fields: Enrollment / Roll Number.
   - Purpose: Multi-subject reference portal for testing, evaluation, and grading verification.

### Adding a New University Connector
Create an adapter in `connectors/` inheriting from `BaseConnector`:
```python
from connectors.base import BaseConnector, StudentResult

class CustomUniversityConnector(BaseConnector):
    id = "custom_univ"
    name = "Custom University Examination Portal"
    default_url = "https://results.customuniv.edu"
    description = "Semester results portal"
    required_fields = [
        {"key": "enrollment", "label": "Roll Number", "type": "text", "required": True}
    ]

    def can_handle(self, url: str) -> bool:
        return "customuniv.edu" in url.lower()

    def fetch_result(self, portal_url, student_data, options, output_dir):
        # Implement extraction logic
        ...
```
Register your connector in `connectors/registry.py`.

---

## ☁️ Deployment & Vercel Readiness

A [`vercel.json`](vercel.json) configuration is included for deploying the API routes and static frontend to Vercel Serverless Functions.

### Serverless behaviour
- **Client-side parsing and the web UI** run on the static edge with no cold start.
- **REST endpoints** (validation, column mapping, config, sample template) run as standard serverless functions.
- **Job progress**: serverless hosts freeze background threads once a response is sent, so each status poll also advances the running job by a couple of records. The same code path runs unchanged on a normal server, where the worker thread does the work on its own.
- **Job state lives in a job store** (`engine/jobstore.py`), never in a module-level dictionary:
  - `JOBS_STORE=memory` — process-local, for tests.
  - `JOBS_STORE=file` (default) — JSON state and files under the runtime storage folder. Correct on **one long-running instance**; on a multi-instance serverless host the next request can land elsewhere and no longer see the batch.
  - `JOBS_STORE=redis` (or simply set the two Upstash variables) — Upstash Redis over its HTTPS REST API, so every instance sees the same state and files. No Python client library is needed.
- **A short lease** per batch stops two instances from processing the same record at once; the holder renews it while it works, and it expires on its own if the holder dies.
- **Restarting a batch does not re-query the portal.** The browser sends a `client_job_key` with every start request; the same key returns the existing job (same id and token) instead of starting over. A batch therefore resumes where it stopped.

#### Optional: shared job store on Vercel (Upstash Redis)
Only needed if you deploy to a host that runs several instances (Vercel). Without it the app still runs — a batch simply stays on the instance that created it.

1. Create a free Upstash Redis database (free tier: 250 MB, 500K commands/month, **no credit card**), region `ap-south-1` (Mumbai) to sit next to `bom1`.
2. Copy its REST URL and REST token.
3. Add them to the deployment as `UPSTASH_REDIS_REST_URL` and `UPSTASH_REDIS_REST_TOKEN` (and optionally `JOBS_STORE=redis`).
4. `/api/health` then reports `"job_store": "redis", "job_store_shared": true`.

The store only ever holds batch state and generated files, each with a 30-minute expiry. Nothing is written if the variables are absent.

**No external service needed on a single instance.** On Render, Railway, Fly.io or a VPS the default file store is enough — a batch lives on that one instance's disk for its 30 minutes, and no account, card or third-party service is involved.
- **No browser is needed for BTEUP or RBSE**: both connectors talk plain HTTP. Nothing in the current connectors uses Selenium, so the Vercel Python runtime is enough for them.

---

## 🎓 Supported boards

| Connector | Result | Identifier | Notes |
| --- | --- | --- | --- |
| `bteup` | BTEUP diploma, sem/annual | Enrollment + DOB | Plain HTTP POST to the ASP.NET form; no browser. **Verified end-to-end against the live portal with one authorised record** (19 papers, totals, percentage, result line, grade, PDF) |
| `rbse` | RBSE 2026 (Sr. Sec Science/Commerce/Arts, Secondary, Praveshika, CWSN streams) | Stream + roll number | Plain HTTP POST to `Roll_Output.asp`; no captcha. **Connectivity verified** (the board answers the server); parsing of a real result page is **not verified** — that needs a real roll number, and we were not given one |
| `upmsp` | UPMSP High School (10th) & Intermediate (12th) | Class + district + exam year + roll number | Captcha read from the page's own hidden field; the site sits behind a Cloudflare bot check that server requests cannot pass, so the connector says so instead of hanging |
| `demo_university` | Offline demo | Enrollment | No network; used for tests and the UI demo |

Every connector that touches a board server goes through a small process-wide
semaphore (2-3 concurrent) with a minimum gap between calls, so a bulk run never
floods a government portal. Boards that need only a roll number (RBSE, UPMSP)
also get a tighter per-client lookup limit, because any roll number would
otherwise be queryable by anyone.

## 🛡️ Production notes (security, limits, concurrency)

### Job isolation
- Each batch gets a 32-character random `job_id` **and** a separate `job_token`. Status, downloads, retries, cancellation and cleanup all require the token (`?token=` or `X-Job-Token`), so one visitor can never read, cancel or delete another visitor's batch.
- Results live in a per-job directory under the runtime storage root, keyed by the unguessable job id. No two jobs share a path.
- Job state is dropped after `JOB_RETENTION_MINUTES` (30) and that expiry is enforced on read, not only by the cleaner thread.

### Abuse controls
- Per-client limits (per source IP): 30 batch starts/minute and 200/hour, 40 single lookups/minute, 12 uploads/minute, 300 status polls/minute, 900 API calls/minute overall.
- At most 5 active batches per client and 12 running jobs per process; a saturated process answers `429` instead of queuing work forever.
- Request bodies are capped before they are read (2 MB JSON, 5 MB upload), a batch is capped at `MAX_STUDENTS_PER_JOB` (default 1000, env-configurable), and a workbook is capped at 5000 rows / 60 columns / 80 MB uncompressed.
- Uploads are checked as real workbooks first (zip structure, entry count, uncompressed size, `.xls` magic bytes), so a zip bomb is rejected before a parser touches it.

### SSRF
- Portal URLs must be HTTP(S) with a hostname: raw IP literals, `localhost`, `*.internal`, `*.local`, embedded credentials and unusual ports are refused, and any resolved address must be public.
- A connector may only open the hostnames it declares in `PORTAL_HOST_ALLOWLIST` (`bteup` → `bteexam.com`, `bteup.ac.in`, `bteup.org`, `bteup.in`).
- Redirects are not followed automatically. `connectors/http_client.py` walks each hop itself and validates the target against the same allowlist first, so a 302 cannot move a connector to another host (or to a metadata address). Covered by `tests/test_http_guard.py`.

### Transport / browser
- No CORS wildcard: the SPA is same-origin and no `Access-Control-Allow-Origin` is emitted.
- Every response carries `Content-Security-Policy` (`script-src 'self'`), `X-Content-Type-Options`, `X-Frame-Options: DENY`, `Referrer-Policy` and `Permissions-Policy`.
- API responses never include server filesystem paths; internal exceptions are logged server-side and returned as a generic message.
- `/docs`, `/redoc` and `/openapi.json` are disabled in production builds.

### Concurrency: state has to be shared, or the host has to be single
Batch state is written to the job store after every step, so a poll or a download served by another instance still finds it. Two things make that work: a shared store, and a lease so only one instance advances a batch at a time.

- **One long-running instance** (Render, Railway, Fly.io, VPS): the default `file` store is enough. No external service.
- **Multi-instance serverless** (Vercel): configure Upstash Redis as above. Without it, a batch stays on the instance that created it and a poll that lands elsewhere answers 404 — the browser then resumes with its `client_job_key`, which only helps if the store is shared.

### Single result lookup
`POST /api/lookup/start` runs a one-record batch through the same connector, validation, rate limits and token model:

```json
{
  "portal_url": "https://result.bteexam.com/even/main/rollno.aspx",
  "connector_id": "bteup",
  "student": { "enrollment": "2101234567", "dob": "01/01/2005" },
  "options": { "download_pdf": true }
}
```

It returns `job_id` + `job_token`; poll `/api/process/status/{job_id}?token=...` exactly like a bulk run. The UI exposes it as the **Single Result** tab, and the form fields come from the connector's `required_fields`, so a new connector needs no UI work.

### Verifying a deployment

```bash
python tests/production_check.py --base https://your-deployment.example
```

45 checks: headers, SSRF blocks, token isolation, download integrity, upload hardening, rate limits, single lookup and a concurrent-batch run. Run the load phase first on a fresh instance (`--skip-load` skips it): the script's own rate-limit probes consume the per-IP start budget that the load phase needs.

---

## 📄 License & Attribution

- **License**: Released under the [MIT License](LICENSE).
- **Ownership**: Independent open-source project by **SkillSum Innovations**.
- **Support**: For inquiries, contact aaditya0775@gmail.com.
- **Disclaimer**: This is an independent utility not affiliated with, endorsed by, or an official product of any university, college, or examination board.
