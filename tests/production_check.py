#!/usr/bin/env python3
"""
Production smoke + security check for SkillSum ResultSetu.

Runs against a local server or the live deployment:

    python tests/production_check.py --base http://127.0.0.1:8000
    python tests/production_check.py --base https://skillsumresultsetu.vercel.app

Exit code is 0 when every check passes. Each check prints PASS/FAIL with the
evidence used, so the output can be pasted into a report.

Requires: requests
"""
import argparse
import io
import json
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor

import requests

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))
    return ok


def payload(tag, n=3, portal="demo://standard-university", connector="demo_university"):
    return {
        "portal_url": portal,
        "connector_id": connector,
        "students": [
            {"enrollment": f"{tag}{i:04d}", "dob": "01/01/2005", "name": f"Student {i}",
             "father_name": "Guardian", "branch": "CSE"}
            for i in range(n)
        ],
        "options": {"download_pdf": True},
    }


def start(base, body):
    return requests.post(f"{base}/api/process/start_direct", json=body, timeout=60)


def wait_job(base, job_id, token, limit=120):
    deadline = time.time() + limit
    while time.time() < deadline:
        r = requests.get(f"{base}/api/process/status/{job_id}", params={"token": token}, timeout=60)
        if r.status_code != 200:
            return None, r
        job = r.json()["job"]
        if job["status"] in ("completed", "failed", "cancelled"):
            return job, r
        time.sleep(0.4)
    return None, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--skip-load", action="store_true")
    ap.add_argument("--concurrency", type=int, default=20)
    ap.add_argument("--students", type=int, default=5)
    args = ap.parse_args()
    base = args.base.rstrip("/")

    # --- basic surface ---
    h = requests.get(f"{base}/api/health", timeout=30)
    check("health endpoint", h.status_code == 200, f"{h.status_code} {h.text[:80]}")
    c = requests.get(f"{base}/api/config", timeout=30)
    check("config endpoint", c.status_code == 200 and c.json().get("success") is True)

    # --- security headers ---
    page = requests.get(f"{base}/", timeout=30)
    hdrs = {k.lower(): v for k, v in page.headers.items()}
    check("CSP header present", "content-security-policy" in hdrs)
    check("nosniff header present", hdrs.get("x-content-type-options") == "nosniff")
    check("no wildcard CORS with credentials",
          not (hdrs.get("access-control-allow-origin") == "*" and hdrs.get("access-control-allow-credentials") == "true"),
          str(hdrs.get("access-control-allow-origin")))
    evil = requests.get(f"{base}/api/config", headers={"Origin": "https://evil.example"}, timeout=30)
    check("cross-origin caller gets no ACAO",
          "access-control-allow-origin" not in {k.lower() for k in evil.headers},
          str(evil.headers.get("access-control-allow-origin")))

    # --- URL validation / SSRF ---
    def validate(url, connector="demo_university"):
        r = requests.post(f"{base}/api/portals/validate", json={"url": url}, timeout=30)
        return r.json()

    v = validate("demo://standard-university")
    check("demo scheme accepted", v.get("valid") is True and v.get("supported") is True, json.dumps(v)[:120])
    v = validate("https://result.bteexam.com/even/main/rollno.aspx")
    check("official BTEUP URL accepted", v.get("valid") is True and v.get("supported") is True, json.dumps(v)[:120])
    for bad in ["http://169.254.169.254/latest/meta-data/", "http://localhost:8000/",
                "http://127.0.0.1/", "http://[::1]/", "http://10.0.0.5/", "file:///etc/passwd"]:
        v = validate(bad)
        check(f"blocked: {bad}", v.get("valid") is False, json.dumps(v)[:100])
    r = start(base, payload("70", 1, portal="https://example.com/demo", connector="bteup"))
    check("bteup connector refuses non-portal host", r.status_code == 400, r.text[:120])

    # --- job lifecycle + token isolation ---
    r = start(base, payload("71", 3))
    ok = r.status_code == 200 and r.json().get("job_id") and r.json().get("job_token")
    check("job starts with id + token", ok, r.text[:120])
    if not ok:
        return finish()
    jid = r.json()["job_id"]
    token = r.json()["job_token"]
    check("job id is unguessable length", len(jid) >= 24, f"len={len(jid)}")

    r_no = requests.get(f"{base}/api/process/status/{jid}", timeout=30)
    check("status without token rejected", r_no.status_code == 401, str(r_no.status_code))
    r_bad = requests.get(f"{base}/api/process/status/{jid}", params={"token": "x" * 40}, timeout=30)
    check("status with wrong token rejected", r_bad.status_code == 401, str(r_bad.status_code))
    r_dl = requests.get(f"{base}/api/download/{jid}/complete_zip", timeout=30)
    check("download without token rejected", r_dl.status_code == 401, str(r_dl.status_code))
    r_del = requests.delete(f"{base}/api/cleanup/{jid}", timeout=30)
    check("cleanup without token rejected", r_del.status_code == 401, str(r_del.status_code))

    job, _ = wait_job(base, jid, token)
    check("job completes", bool(job) and job.get("status") == "completed",
          json.dumps({k: job.get(k) for k in ("status", "processed", "successful")}) if job else "no job")
    if job:
        check("no server paths leaked in status", "/tmp" not in json.dumps(job) and "temp_storage" not in json.dumps(job))
        check("has_pdf flag present", all("has_pdf" in r for r in job["results"]))

    for ft in ("consolidated_excel", "subject_excel", "marksheets_zip", "complete_zip"):
        r = requests.get(f"{base}/api/download/{jid}/{ft}", params={"token": token}, timeout=60)
        good = r.status_code == 200 and len(r.content) > 500
        if good and ft.endswith("zip"):
            try:
                with zipfile.ZipFile(io.BytesIO(r.content)) as z:
                    names = z.namelist()
                good = all(not n.startswith("/") and ".." not in n for n in names) and len(names) > 0
            except Exception:
                good = False
        check(f"download {ft}", good, f"{r.status_code} {len(r.content)}B")

    r = requests.get(f"{base}/api/process/status/{jid}", params={"token": token}, timeout=30)
    check("status with token works", r.status_code == 200)

    # second job cannot touch the first
    r2 = start(base, payload("72", 2))
    if r2.status_code == 200:
        jid2, tok2 = r2.json()["job_id"], r2.json()["job_token"]
        cross = requests.get(f"{base}/api/process/status/{jid}", params={"token": tok2}, timeout=30)
        check("other job token cannot read this job", cross.status_code == 401, str(cross.status_code))
        cross_del = requests.delete(f"{base}/api/cleanup/{jid}", params={"token": tok2}, timeout=30)
        check("other job token cannot delete this job", cross_del.status_code == 401, str(cross_del.status_code))
        wait_job(base, jid2, tok2)

    # --- single result lookup ---
    single = requests.post(f"{base}/api/lookup/start", json={
        "portal_url": "demo://standard-university",
        "connector_id": "demo_university",
        "student": {"enrollment": "2600199901", "name": "Single Student"},
        "options": {"download_pdf": True},
    }, timeout=60)
    ok = single.status_code == 200 and single.json().get("job_id") and single.json().get("job_token")
    check("single lookup starts", ok, single.text[:120])
    if ok:
        s_body = single.json()
        s_job, _ = wait_job(base, s_body["job_id"], s_body["job_token"], limit=90)
        check("single lookup returns one result",
              bool(s_job) and s_job.get("status") == "completed" and len(s_job.get("results", [])) == 1,
              json.dumps({"status": s_job.get("status"), "n": len(s_job.get("results", []))}) if s_job else "no job")
        if s_job:
            check("single result has subjects", len(s_job["results"][0].get("subjects") or []) > 0)
        pdf = requests.get(f"{base}/api/download/{s_body['job_id']}/pdf",
                           params={"token": s_body["job_token"], "enrollment": "2600199901"}, timeout=60)
        check("single lookup marksheet download", pdf.status_code == 200 and len(pdf.content) > 800,
              f"{pdf.status_code} {len(pdf.content)}B")
        no_token = requests.get(f"{base}/api/process/status/{s_body['job_id']}", timeout=30)
        check("single lookup status needs token", no_token.status_code == 401, str(no_token.status_code))

    missing = requests.post(f"{base}/api/lookup/start", json={
        "portal_url": "https://result.bteexam.com/even/main/rollno.aspx",
        "connector_id": "bteup",
        "student": {"enrollment": "2600199902"},
        "options": {},
    }, timeout=30)
    check("single lookup enforces connector required fields", missing.status_code == 400, missing.text[:120])

    single_ssrf = requests.post(f"{base}/api/lookup/start", json={
        "portal_url": "http://169.254.169.254/latest/meta-data/",
        "connector_id": "demo_university",
        "student": {"enrollment": "2600199903"},
        "options": {},
    }, timeout=30)
    check("single lookup applies SSRF guard", single_ssrf.status_code == 400, single_ssrf.text[:120])

    # missing job is clearly reported
    r = requests.get(f"{base}/api/process/status/aaaaaaaaaaaaaaaaaaaaaaaa", params={"token": "x"}, timeout=30)
    check("unknown job reports 404", r.status_code in (401, 404), str(r.status_code))

    # --- upload hardening ---
    garbage = requests.post(f"{base}/api/upload",
                            files={"file": ("x.xlsx", b"not excel", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
    check("garbage upload rejected cleanly",
          garbage.status_code == 400 and "pandas" not in garbage.text.lower() and "Traceback" not in garbage.text,
          garbage.text[:120])

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("xl/worksheets/sheet1.xml", "A" * (90 * 1024 * 1024))
    bomb = buf.getvalue()
    rb = requests.post(f"{base}/api/upload",
                       files={"file": ("bomb.xlsx", bomb, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
    check("zip bomb rejected", rb.status_code == 400, f"{rb.status_code} {len(bomb)}B {rb.text[:100]}")

    fake_xls = requests.post(f"{base}/api/upload",
                             files={"file": ("old.xls", b"\x00" * 600, "application/vnd.ms-excel")})
    check("fake .xls rejected", fake_xls.status_code == 400, fake_xls.text[:100])

    # --- rate limiting cannot be dodged with a forged forwarding header ---
    spoof_codes = []
    for i in range(20):
        spoof_codes.append(requests.post(
            f"{base}/api/process/start_direct",
            json=payload(f"6{i}", 1),
            headers={"X-Forwarded-For": f"198.51.100.{i}", "X-Real-IP": "203.0.113.77"},
            timeout=30,
        ).status_code)
    check("forged X-Forwarded-For does not reset the limit",
          spoof_codes.count(429) >= 5,
          f"codes={ {c: spoof_codes.count(c) for c in set(spoof_codes)} }")

    # --- rate limiting ---
    codes = []
    for i in range(18):
        codes.append(start(base, payload(f"8{i}", 1)).status_code)
    limited = any(code == 429 for code in codes)
    check("job creation rate limited", limited, f"codes={ {c: codes.count(c) for c in set(codes)} }")

    # --- load ---
    if not args.skip_load:
        def one(i):
            r = start(base, payload(f"{i + 1:02d}9", args.students))
            if r.status_code != 200:
                return ("start", r.status_code)
            body = r.json()
            job, _ = wait_job(base, body["job_id"], body["job_token"], limit=180)
            if not job:
                return ("lost", body["job_id"])
            own = all(str(x["enrollment"]).startswith(f"{i + 1:02d}9") for x in job["results"])
            return ("ok" if job["status"] == "completed" and own else "bad", job["status"])

        t0 = time.time()
        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            outcomes = list(pool.map(one, range(args.concurrency)))
        wall = round(time.time() - t0, 1)
        ok_count = sum(1 for kind, _ in outcomes if kind == "ok")
        check(f"{args.concurrency} concurrent batches completed",
              ok_count == args.concurrency,
              f"{ok_count}/{args.concurrency} in {wall}s; failures={[o for o in outcomes if o[0] != 'ok'][:5]}")

    return finish()


def finish():
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
