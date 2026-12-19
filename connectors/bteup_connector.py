"""
BTEUP (Board of Technical Education Uttar Pradesh) Result Portal Connector.

The portal is a plain ASP.NET WebForms page: one GET returns the form with
``__VIEWSTATE`` / ``__EVENTVALIDATION`` hidden fields, and one POST with the
enrollment number, the date of birth and the submit button returns the
marksheet as static HTML. No JavaScript runs to build the result, so this
connector uses plain HTTP (requests) and needs no browser at all.

Verified against the live portal: the POST response contains the institute,
branch, student and father name, the semester/roll numbers, every paper with
maximum/minimum/obtained marks and credits, the grand total and the result
line, all inside the served HTML.

Because this talks to a government portal, requests are serialised through a
small global semaphore with a polite delay, so a bulk run never fires dozens
of parallel queries at the board's servers.
"""
import html as html_lib
import os
import re
import threading
import time
from datetime import datetime
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple

import requests

from .http_client import request_with_guard, BlockedRedirect

from .base import BaseConnector, StudentResult, SubjectMarks

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0 Safari/537.36"
)

# Never more than this many BTEUP requests in flight, process-wide.
PORTAL_CONCURRENCY = int(os.environ.get("BTEUP_CONCURRENCY", "3"))
_REQUEST_GATE = threading.Semaphore(max(1, PORTAL_CONCURRENCY))
_MIN_GAP_SECONDS = float(os.environ.get("BTEUP_MIN_GAP_SECONDS", "0.8"))
_last_request_at = 0.0
_gap_lock = threading.Lock()

REQUEST_TIMEOUT = (10, 35)
MAX_RETRIES = 2

NOT_FOUND_MARKERS = (
    "no record found",
    "record not found",
    "invalid enrollment",
    "invalid roll",
    "please enter valid",
    "not exist",
)


class _TableCollector(HTMLParser):
    """Collect every <table> as a list of rows of cell texts."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: List[List[List[str]]] = []
        self._table_stack: List[List[List[str]]] = []
        self._row: Optional[List[str]] = None
        self._cell: Optional[List[str]] = None

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "table":
            self._table_stack.append([])
        elif tag == "tr" and self._table_stack:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []
        elif tag == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(_clean("".join(self._cell)))
            self._cell = None
        elif tag == "tr" and self._row is not None and self._table_stack:
            if self._row:
                self._table_stack[-1].append(self._row)
            self._row = None
        elif tag == "table" and self._table_stack:
            table = self._table_stack.pop()
            if self._table_stack:
                # Nested table: flatten its rows into the parent
                self._table_stack[-1].extend(table)
            else:
                self.tables.append(table)

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def _clean(text: str) -> str:
    text = html_lib.unescape(str(text)).replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def _table_rows(html: str) -> List[List[List[str]]]:
    parser = _TableCollector()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        pass
    # The portal's markup is not always balanced: flush whatever is still open
    # instead of dropping every table.
    while parser._table_stack:
        table = parser._table_stack.pop()
        if parser._table_stack:
            parser._table_stack[-1].extend(table)
        elif table:
            parser.tables.append(table)
    return parser.tables


def _field(rows: List[List[str]], label: str) -> str:
    """Return the value that follows a label cell (label/value table layout)."""
    wanted = label.lower()
    for row in rows:
        for idx, cell in enumerate(row):
            if wanted in cell.lower():
                for nxt in row[idx + 1:]:
                    if nxt and nxt.lower() != wanted:
                        return nxt
    return ""


class BTEUPConnector(BaseConnector):
    """Connector for the BTEUP result portal (plain HTTP, no browser)."""

    id = "bteup"
    name = "Board of Technical Education Uttar Pradesh (BTEUP)"
    default_url = "https://result.bteexam.com/even/main/rollno.aspx"
    description = (
        "Supports BTEUP semester & annual diploma examination result portals. "
        "Requires Student Enrollment Number and Date of Birth (DD/MM/YYYY)."
    )

    required_fields = [
        {
            "key": "enrollment",
            "label": "Enrollment Number",
            "type": "text",
            "required": True,
            "synonyms": [
                "enrollment", "enrolment", "enrollment_no", "enrollment no",
                "roll", "rollno", "roll no", "roll number", "reg_no", "regno",
                "student_id", "enr", "enr_no"
            ]
        },
        {
            "key": "dob",
            "label": "Date of Birth (DD/MM/YYYY)",
            "type": "date",
            "required": True,
            "synonyms": [
                "dob", "date_of_birth", "date of birth", "birthdate", "birth date",
                "birth", "dateofbirth"
            ]
        },
        {
            "key": "name",
            "label": "Student Name (Optional)",
            "type": "text",
            "required": False,
            "synonyms": ["name", "student_name", "student name", "candidate_name"]
        },
    ]

    def can_handle(self, url: str) -> bool:
        if not url:
            return False
        clean_url = url.lower().strip()
        return any(k in clean_url for k in [
            "bteexam.com", "bteup.ac.in", "bteup.org", "bteup", "rollno.aspx"
        ])

    def initialize(self) -> None:
        """No browser or long-lived session to start."""

    def cleanup(self) -> None:
        """Nothing to release."""

    # --- helpers ---------------------------------------------------------

    @staticmethod
    def format_dob(value: Any) -> Optional[str]:
        if value is None:
            return None
        text = str(value).strip()
        if not text or text.lower() == "nan":
            return None
        # Already DD/MM/YYYY
        if re.match(r"^\d{2}/\d{2}/\d{4}$", text):
            return text
        # DD-MM-YYYY or DD.MM.YYYY
        m = re.match(r"^(\d{1,2})[-.](\d{1,2})[-.](\d{4})$", text)
        if m:
            return f"{int(m.group(1)):02d}/{int(m.group(2)):02d}/{m.group(3)}"
        # YYYY-MM-DD
        m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", text)
        if m:
            return f"{int(m.group(3)):02d}/{int(m.group(2)):02d}/{m.group(1)}"
        return text

    @staticmethod
    def safe_filename(text: str) -> str:
        return "".join(ch for ch in str(text) if ch.isalnum() or ch in ("_", "-"))

    @staticmethod
    def _throttle() -> None:
        global _last_request_at
        with _gap_lock:
            wait = _MIN_GAP_SECONDS - (time.time() - _last_request_at)
            if wait > 0:
                time.sleep(wait)
            _last_request_at = time.time()

    @staticmethod
    def _hidden_fields(html: str) -> Dict[str, str]:
        fields: Dict[str, str] = {}
        for name in ("__VIEWSTATE", "__VIEWSTATEGENERATOR", "__EVENTVALIDATION"):
            m = re.search(r'id="%s"[^>]*value="([^"]*)"' % name, html) or \
                re.search(r'name="%s"[^>]*value="([^"]*)"' % name, html)
            if m:
                fields[name] = m.group(1)
        return fields

    # --- parsing ---------------------------------------------------------

    def _parse_result(self, html: str, student: Dict[str, Any]) -> StudentResult:
        result = StudentResult(
            enrollment=str(student.get("enrollment") or "").strip(),
            student_name=str(student.get("name") or "").strip(),
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )

        lowered = html.lower()
        if any(marker in lowered for marker in NOT_FOUND_MARKERS):
            result.status = "Failed"
            result.error_message = "The portal has no result for this enrollment number and date of birth."
            return result

        tables = _table_rows(html)
        if not tables:
            result.status = "Failed"
            result.error_message = "The portal returned a page without any result table."
            return result

        flat_rows: List[List[str]] = [row for table in tables for row in table]

        institute = _field(flat_rows, "institute name")
        branch = _field(flat_rows, "branch name")
        student_cell = _field(flat_rows, "student name")
        father = ""
        if "father name" in student_cell.lower():
            parts = re.split(r"father\s*name\s*:?", student_cell, flags=re.I)
            student_cell = parts[0]
            father = parts[1].strip(" :") if len(parts) > 1 else ""

        if not student_cell and not institute:
            result.status = "Failed"
            result.error_message = "Could not read the student details from the portal response."
            return result

        result.student_name = _clean(student_cell) or result.student_name
        result.father_name = _clean(father)
        result.institute = institute
        result.branch = branch

        # Semester / roll numbers appear as "semester : 03 -- roll No 2537..."
        semester = ""
        rolls = re.findall(r"semester\s*:\s*(\d+)\s*--\s*roll\s*no\.?\s*(\w+)", html, re.I)
        if rolls:
            semester = "/".join(sorted({r[0] for r in rolls}))
            result.roll_number = rolls[-1][1]
        if not semester:
            m = re.search(r"(\d{2})\s*Semster", branch, re.I)
            semester = m.group(1) if m else ""
        result.semester = semester

        m = re.search(r"(even|odd)\s+semester\s+marks?\s*sheet\s*result\s*([A-Za-z0-9\-]+)", html, re.I)
        if m:
            result.exam_session = f"{m.group(1).upper()} {m.group(2)}"

        # Paper rows: 6-digit code, name, max, min, obtained, credit max, credit obt
        subjects: List[SubjectMarks] = []
        seen_codes = set()
        for row in flat_rows:
            if len(row) < 5:
                continue
            code = row[0].strip()
            if not re.match(r"^\d{5,7}$", code) or code in seen_codes:
                continue
            numbers = []
            for cell in row[2:]:
                try:
                    numbers.append(float(cell.replace(",", "")))
                except ValueError:
                    numbers.append(None)
            if len(numbers) < 3 or numbers[0] is None or numbers[2] is None:
                continue
            seen_codes.add(code)
            maximum, minimum, obtained = numbers[0], numbers[1], numbers[2]
            status = "PASS"
            if minimum is not None and obtained < minimum:
                status = "FAIL"
            subjects.append(SubjectMarks(
                code=code,
                name=row[1],
                total_max=maximum,
                total_obtained=obtained,
                percentage=round((obtained / maximum) * 100, 2) if maximum else None,
                status=status,
            ))

        result.subjects = subjects

        # Grand total and result line live after the tables
        text = _clean(re.sub(r"<[^>]+>", " ", html_lib.unescape(html)))
        m = re.search(r"Grand\s+Total\s*:?\s*([\d.,]+)\s*/\s*([\d.,]+)", text, re.I)
        if m:
            try:
                result.total_obtained = float(m.group(1).replace(",", ""))
                result.total_max = float(m.group(2).replace(",", ""))
                if result.total_max:
                    result.overall_percentage = round((result.total_obtained / result.total_max) * 100, 2)
            except ValueError:
                pass
        elif subjects:
            result.total_obtained = round(sum(s.total_obtained or 0 for s in subjects), 1)
            result.total_max = round(sum(s.total_max or 0 for s in subjects), 1)
            if result.total_max:
                result.overall_percentage = round((result.total_obtained / result.total_max) * 100, 2)

        m = re.search(r"Result\s*:?\s*([A-Z][A-Za-z0-9\s\-/]{2,40})", text)
        if m:
            raw_result = _clean(m.group(1)).split("Disclaimer")[0].strip()
            result.result_status = raw_result
            grade = re.search(r"GR[-\s]*([0-9]+)", raw_result, re.I)
            if "pass" in raw_result.lower():
                result.division = f"Grade {grade.group(1)}" if grade else "Pass"
            elif "fail" in raw_result.lower() or "reappear" in raw_result.lower():
                result.division = "Fail"
        elif subjects:
            result.result_status = "PASS" if all(s.status == "PASS" for s in subjects) else "FAIL"

        if not subjects and not result.total_obtained:
            result.status = "Failed"
            result.error_message = "The portal page was returned but no paper rows could be read from it."
            return result

        result.status = "Success"
        return result

    # --- main entry point ------------------------------------------------

    def fetch_result(
        self,
        portal_url: str,
        student_data: Dict[str, Any],
        options: Dict[str, Any],
        output_dir: str,
    ) -> StudentResult:
        from engine.security import validate_portal_for_connector

        enrollment = str(student_data.get("enrollment") or "").strip()
        dob = self.format_dob(student_data.get("dob"))
        target_url = (portal_url or "").strip() or self.default_url

        result = StudentResult(
            enrollment=enrollment,
            student_name=str(student_data.get("name") or "").strip(),
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )

        if not enrollment or enrollment.lower() == "nan":
            result.status = "Skipped"
            result.error_message = "Empty enrollment number"
            return result
        if not dob:
            result.status = "Skipped"
            result.error_message = "Invalid or missing Date of Birth"
            return result

        allowed, why = validate_portal_for_connector(target_url, self.id)
        if not allowed:
            result.status = "Failed"
            result.error_message = f"Blocked portal URL: {why}"
            return result

        base_name = self.safe_filename(enrollment)
        pdf_path = os.path.join(output_dir, f"{base_name}.pdf")

        if not options.get("force_download", False) and os.path.exists(pdf_path) and os.path.getsize(pdf_path) > 1000:
            result.status = "Cached"
            result.pdf_path = pdf_path
            return result

        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-IN,en;q=0.9",
        }

        last_error = ""
        for attempt in range(MAX_RETRIES + 1):
            try:
                with _REQUEST_GATE:
                    self._throttle()
                    session = requests.Session()
                    session.headers.update(headers)
                    page = request_with_guard(session, "GET", target_url, self.id, timeout=REQUEST_TIMEOUT)
                    if page.status_code >= 400:
                        last_error = f"Portal returned HTTP {page.status_code}."
                        if page.status_code < 500:
                            break
                        time.sleep(1.5 * (attempt + 1))
                        continue

                    payload = {
                        "__EVENTTARGET": "",
                        "__EVENTARGUMENT": "",
                        "txtRollNo": enrollment,
                        "txt_dob": dob,
                        "btnSave": "Show Result",
                    }
                    payload.update(self._hidden_fields(page.text))
                    posted = request_with_guard(
                        session, "POST", target_url, self.id,
                        data=payload,
                        timeout=REQUEST_TIMEOUT,
                        headers={"Referer": target_url,
                                 "Content-Type": "application/x-www-form-urlencoded"},
                    )

                if posted.status_code >= 400:
                    last_error = f"Portal rejected the request with HTTP {posted.status_code}."
                    if posted.status_code < 500:
                        break
                    time.sleep(1.5 * (attempt + 1))
                    continue

                parsed = self._parse_result(posted.text, student_data)
                if parsed.status == "Failed" and "no result" in parsed.error_message.lower():
                    # A genuine "no record" answer: retrying will not change it.
                    return parsed
                if parsed.status == "Failed" and attempt < MAX_RETRIES:
                    last_error = parsed.error_message
                    time.sleep(1.5 * (attempt + 1))
                    continue

                if parsed.status == "Success" and options.get("download_pdf", True):
                    try:
                        os.makedirs(output_dir, exist_ok=True)
                        from engine.exporter import ResultExporter
                        ResultExporter.generate_individual_student_pdf(parsed, pdf_path)
                        if os.path.exists(pdf_path) and os.path.getsize(pdf_path) > 500:
                            parsed.pdf_path = pdf_path
                    except Exception:
                        pass
                return parsed

            except requests.Timeout:
                last_error = "The portal did not respond in time."
                time.sleep(1.5 * (attempt + 1))
            except requests.RequestException:
                last_error = "Is portal URL tak nahi pahunch paye. URL check karke dobara try karein."
                time.sleep(1.5 * (attempt + 1))

        result.status = "Failed"
        result.error_message = last_error or "Could not reach the BTEUP portal."
        return result
