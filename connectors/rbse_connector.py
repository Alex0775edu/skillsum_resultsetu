"""
RBSE (Board of Secondary Education, Rajasthan) Result Connector.

Flow (verified against the live site):
    RESULT2026/Result2026.htm            -> download centre, one link per stream
    RESULT2026/<STREAM>/Roll_Input.htm   -> form with a single "roll_no" field
    POST Roll_Output.asp  roll_no, B1    -> result page

No captcha, no token, no JavaScript. The result page itself is only served for
a real roll number, so the parser here is deliberately tolerant: it looks for
labelled fields and any marks table instead of fixed positions.

Like the BTEUP connector, requests are serialised through a small process-wide
semaphore with a gap between calls so the board's servers are never flooded.
"""
import html as html_lib
import os
import re
import threading
import time
from datetime import datetime
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional

import requests

from .http_client import request_with_guard, BlockedRedirect

from .base import BaseConnector, StudentResult, SubjectMarks

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0 Safari/537.36"
)

PORTAL_CONCURRENCY = int(os.environ.get("RBSE_CONCURRENCY", "2"))
_REQUEST_GATE = threading.Semaphore(max(1, PORTAL_CONCURRENCY))
_MIN_GAP_SECONDS = float(os.environ.get("RBSE_MIN_GAP_SECONDS", "1.0"))
_last_request_at = 0.0
_gap_lock = threading.Lock()

REQUEST_TIMEOUT = (10, 40)
MAX_RETRIES = 2

# stream code -> label (all of these exist as RESULT2026/<code>/Roll_Input.htm)
STREAMS = [
    ("SCIENCE", "Senior Secondary 2026 - Science"),
    ("COMM", "Senior Secondary 2026 - Commerce"),
    ("ARTS", "Senior Secondary 2026 - Arts"),
    ("SEV", "Secondary & Vocational 2026"),
    ("PRAV", "Praveshika & Vocational 2026"),
    ("UPD", "Varishtha Upadhayay 2026"),
    ("DEAFSRS", "Sr. Sec Deaf & Dumb / CWSN 2026"),
    ("DEAFSEC", "Secondary Deaf & Dumb / CWSN 2026"),
    ("DEAFPRAV", "Praveshika (CWSN) 2026"),
    ("DEAFUPD", "Varishtha Upadhyay (CWSN) 2026"),
]


class _TableCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: List[List[List[str]]] = []
        self._stack: List[List[List[str]]] = []
        self._row: Optional[List[str]] = None
        self._cell: Optional[List[str]] = None

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "table":
            self._stack.append([])
        elif tag == "tr" and self._stack:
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
        elif tag == "tr" and self._row is not None and self._stack:
            if self._row:
                self._stack[-1].append(self._row)
            self._row = None
        elif tag == "table" and self._stack:
            table = self._stack.pop()
            if self._stack:
                self._stack[-1].extend(table)
            else:
                self.tables.append(table)

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def _clean(text: str) -> str:
    text = html_lib.unescape(str(text)).replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def _rows(html: str) -> List[List[str]]:
    parser = _TableCollector()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        pass
    while parser._stack:
        table = parser._stack.pop()
        if parser._stack:
            parser._stack[-1].extend(table)
        elif table:
            parser.tables.append(table)
    return [row for table in parser.tables for row in table]


class RBSEConnector(BaseConnector):
    """Connector for the Rajasthan board result portal (plain HTTP)."""

    id = "rbse"
    name = "Board of Secondary Education, Rajasthan (RBSE)"
    default_url = "https://rajeduboard.rajasthan.gov.in/RESULT2026/Result2026.htm"
    description = (
        "RBSE 2026 results. Choose the stream and enter the roll number; "
        "no date of birth or captcha is required."
    )

    server_side = True
    # Queries do reach the RBSE server from our Mumbai region, but parsing of a
    # real result page is still unverified: that needs a real roll number, which
    # we have not been given permission to use.
    server_side_note = (
        "Server-side query works from our Mumbai region. Parsing of an actual "
        "result page is not verified yet, because that needs a real roll number."
    )

    required_fields = [
        {
            "key": "stream",
            "label": "Stream",
            "type": "select",
            "required": True,
            "options": [{"value": code, "label": label} for code, label in STREAMS],
        },
        {
            "key": "roll_number",
            "label": "Roll Number",
            "type": "text",
            "required": True,
            "synonyms": ["roll", "rollno", "roll no", "roll_number", "enrollment"],
        },
    ]

    def can_handle(self, url: str) -> bool:
        if not url:
            return False
        return "rajeduboard.rajasthan.gov.in" in url.lower() or "/result2026" in url.lower()

    def initialize(self) -> None:
        """No browser or session to open."""

    def cleanup(self) -> None:
        """Nothing to release."""

    @staticmethod
    def _throttle() -> None:
        global _last_request_at
        with _gap_lock:
            wait = _MIN_GAP_SECONDS - (time.time() - _last_request_at)
            if wait > 0:
                time.sleep(wait)
            _last_request_at = time.time()

    @staticmethod
    def _stream_base(portal_url: str, stream: str) -> str:
        url = (portal_url or "").strip() or RBSEConnector.default_url
        base = url.split("Result2026.htm")[0]
        if not base.endswith("/"):
            base += "/"
        return f"{base}{stream}/"

    # --- parsing ---------------------------------------------------------

    def _parse(self, html: str, student: Dict[str, Any]) -> StudentResult:
        roll = str(student.get("roll_number") or student.get("enrollment") or "").strip()
        result = StudentResult(
            enrollment=roll,
            student_name=str(student.get("name") or "").strip(),
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )

        rows = _rows(html)
        text = _clean(re.sub(r"<[^>]+>", " ", html_lib.unescape(html)))

        marks_rows = []
        for row in rows:
            if len(row) < 3:
                continue
            numbers = 0
            for cell in row:
                try:
                    float(cell.replace(",", ""))
                    numbers += 1
                except ValueError:
                    pass
            if numbers >= 2 and any(len(c) > 2 and not c.replace(",", "").replace(".", "").isdigit() for c in row):
                marks_rows.append(row)

        name = ""
        m = re.search(r"(?:student\s*name|candidate\s*name|name)\s*[:\-]\s*([A-Za-z][A-Za-z .]{2,60})", text, re.I)
        if m:
            name = _clean(m.group(1))
        if name:
            result.student_name = name

        m = re.search(r"father(?:'s)?\s*name\s*[:\-]\s*([A-Za-z][A-Za-z .]{2,60})", text, re.I)
        if m:
            result.father_name = _clean(m.group(1))

        m = re.search(r"(?:school|institute)\s*(?:name)?\s*[:\-]\s*([A-Za-z0-9][A-Za-z0-9 .,&()\-/]{3,90})", text, re.I)
        if m:
            result.institute = _clean(m.group(1))

        m = re.search(r"roll\s*(?:no|number)\.?\s*[:\-]?\s*(\d{5,10})", text, re.I)
        if m:
            result.roll_number = m.group(1)

        subjects: List[SubjectMarks] = []
        for row in marks_rows:
            code = ""
            name_cell = ""
            nums: List[float] = []
            for cell in row:
                cleaned = cell.replace(",", "").strip()
                if re.match(r"^\d{1,3}(?:\.\d+)?$", cleaned):
                    nums.append(float(cleaned))
                elif not code and re.match(r"^[A-Z0-9\-]{2,12}$", cell.strip()):
                    code = cell.strip()
                elif not name_cell and len(cell.strip()) > 2 and not re.match(r"^[\d.]+$", cell.strip()):
                    name_cell = cell.strip()
            if not name_cell and not code:
                continue
            if not nums:
                continue
            total_max = max(nums) if nums else None
            total_obtained = nums[-1]
            subjects.append(SubjectMarks(
                code=code,
                name=name_cell or code,
                total_max=total_max,
                total_obtained=total_obtained,
                status="PASS",
            ))

        result.subjects = subjects

        m = re.search(r"(?:grand\s*)?total\s*[:\-]?\s*([\d.]+)\s*(?:/|out of)\s*([\d.]+)", text, re.I)
        if m:
            try:
                result.total_obtained = float(m.group(1))
                result.total_max = float(m.group(2))
                if result.total_max:
                    result.overall_percentage = round(result.total_obtained / result.total_max * 100, 2)
            except ValueError:
                pass
        elif subjects:
            result.total_obtained = round(sum(s.total_obtained or 0 for s in subjects), 1)
            result.total_max = round(sum(s.total_max or 0 for s in subjects), 1)
            if result.total_max:
                result.overall_percentage = round(result.total_obtained / result.total_max * 100, 2)

        m = re.search(r"result\s*[:\-]\s*([A-Za-z][A-Za-z ]{2,30})", text, re.I)
        if m:
            result.result_status = _clean(m.group(1))
        elif subjects:
            result.result_status = "PASS"

        if not subjects and not name:
            result.status = "Failed"
            lowered = text.lower()
            if "please enter your roll" in lowered or (
                re.search(r"roll[\s_-]*(no|number)", html, re.I) and "roll_output" not in html.lower()
            ):
                # The board served its input form again: the POST was accepted
                # but no result page came back for this roll/stream.
                result.error_message = (
                    "The portal returned its roll-number form instead of a result. "
                    "Check the roll number and the selected stream."
                )
            else:
                result.error_message = (
                    "No result was found for this roll number in the selected stream. "
                    "Reading a real RBSE result page has not been verified yet, so this "
                    "can also mean the page layout is not recognised."
                )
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

        roll = str(student_data.get("roll_number") or student_data.get("enrollment") or "").strip()
        stream = str(student_data.get("stream") or "").strip().upper()

        result = StudentResult(
            enrollment=roll,
            student_name=str(student_data.get("name") or "").strip(),
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )

        if not roll or not re.match(r"^[0-9]{4,10}$", roll):
            result.status = "Skipped"
            result.error_message = "A numeric roll number is required."
            return result
        if not stream or stream not in {code for code, _ in STREAMS}:
            result.status = "Skipped"
            result.error_message = "Choose a valid stream."
            return result

        allowed, why = validate_portal_for_connector(portal_url or self.default_url, self.id)
        if not allowed:
            result.status = "Failed"
            result.error_message = f"Blocked portal URL: {why}"
            return result

        base = self._stream_base(portal_url, stream)
        target = base + "Roll_Output.asp"
        base_name = "".join(ch for ch in roll if ch.isalnum())
        pdf_path = os.path.join(output_dir, f"{stream}_{base_name}.pdf")

        last_error = ""
        for attempt in range(MAX_RETRIES + 1):
            try:
                with _REQUEST_GATE:
                    self._throttle()
                    session = requests.Session()
                    session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "en-IN,en;q=0.9"})
                    response = request_with_guard(
                        session, "POST", target, self.id,
                        data={"roll_no": roll, "B1": "Submit"},
                        timeout=REQUEST_TIMEOUT,
                        headers={"Referer": base + "Roll_Input.htm",
                                 "Content-Type": "application/x-www-form-urlencoded"},
                    )

                if response.status_code >= 400:
                    last_error = f"The RBSE server answered HTTP {response.status_code}."
                    if response.status_code < 500:
                        break
                    time.sleep(2 * (attempt + 1))
                    continue

                parsed = self._parse(response.text, student_data)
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
                last_error = "The RBSE server did not respond in time."
                time.sleep(2 * (attempt + 1))
            except requests.RequestException as exc:
                last_error = f"Could not reach the RBSE server ({exc.__class__.__name__})."
                time.sleep(2 * (attempt + 1))

        result.status = "Failed"
        result.error_message = last_error or "Could not reach the RBSE server."
        return result
