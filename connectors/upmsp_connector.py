"""
UPMSP (Uttar Pradesh Madhyamik Shiksha Parishad) Result Connector.

Form fields on the portal (verified on the live page):
    ctl00$cphBody$ddl_districtCode   select  district code, e.g. 34 = Lucknow
    ctl00$cphBody$ddl_ExamYear       select  2026 .. 2023
    ctl00$cphBody$txt_RollNumber     text
    ctl00$cphBody$TxtCAPTCHA         text    what the user sees in the image
    ctl00$cphBody$HiddenField_CaptchaCode  hidden  the same code in plaintext
    ctl00$cphBody$btnSubmit          submit

The captcha value is present in the served HTML, so no OCR is needed: the
connector reads it from the hidden field and submits it back with the form.

IMPORTANT: results.upmsp.edu.in sits behind Cloudflare. A plain server-side
request from a datacenter network is answered with "Attention Required" (403).
This connector detects that and fails with a clear message instead of hanging;
it works from a network Cloudflare does not challenge (for example an Indian
residential connection).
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

PORTAL_CONCURRENCY = int(os.environ.get("UPMSP_CONCURRENCY", "2"))
_REQUEST_GATE = threading.Semaphore(max(1, PORTAL_CONCURRENCY))
_MIN_GAP_SECONDS = float(os.environ.get("UPMSP_MIN_GAP_SECONDS", "1.5"))
_last_request_at = 0.0
_gap_lock = threading.Lock()

REQUEST_TIMEOUT = (10, 40)

CLASS_PATHS = {
    "10": "ResultHighSchool_2023.aspx",
    "12": "ResultIntermediate_2023.aspx",
}

YEARS = ["2026", "2025", "2024", "2023"]

DISTRICTS = [
    ("01", "AGRA"), ("06", "ALIGARH"), ("64", "AMBEDKAR NAGAR"), ("65", "AMETHI"),
    ("22", "AMROHA"), ("43", "AURIYA"), ("62", "AYODHYA"), ("80", "AZAMGARH"),
    ("13", "BAGPAT"), ("66", "BAHRAICH"), ("82", "BALLIA"), ("69", "BALRAMPUR"),
    ("51", "BANDA"), ("63", "BARABANKI"), ("26", "BAREILLY"), ("71", "BASTI"),
    ("88", "BHADOHI"), ("23", "BIJNOR"), ("27", "BUDAUN"), ("09", "BULANDSHAHR"),
    ("86", "CHANDAULI"), ("52", "CHITRAKOOT"), ("77", "DEORIA"), ("04", "ETAH"),
    ("41", "ETAWAH"), ("40", "FARRUKHABAD"), ("56", "FATEHPUR"), ("02", "FIROZABAD"),
    ("11", "GAUTAM BUDH NAGAR"), ("10", "GHAZIABAD"), ("84", "GHAZIPUR"),
    ("68", "GONDA"), ("75", "GORAKHPUR"), ("49", "HAMIRPUR"), ("14", "HAPUR"),
    ("33", "HARDOI"), ("07", "HATHRAS"), ("45", "JALAUN"), ("83", "JAUNPUR"),
    ("47", "JHANSI"), ("42", "KANNAUJ"), ("39", "KANPUR DEHAT"), ("38", "KANPUR NAGAR"),
    ("08", "KASGANJ"), ("57", "KAUSHAMBI"), ("78", "KUSHINAGAR"), ("31", "LAKHIMPUR KHIRI"),
    ("48", "LALITPUR"), ("34", "LUCKNOW"), ("76", "MAHARAJGANJ"), ("50", "MAHOBA"),
    ("03", "MAINPURI"), ("05", "MATHURA"), ("81", "MAU"), ("12", "MEERUT"),
    ("89", "MIRZAPUR"), ("21", "MORADABAD"), ("15", "MUZAFFAR NAGAR"), ("29", "PILIBHIT"),
    ("54", "PRATAPGARH"), ("55", "PRAYAGRAJ"), ("36", "RAE BARAILI"), ("24", "RAMPUR"),
    ("25", "SAMBHAL"), ("72", "SANT KABIR NAGAR"), ("16", "SHAHARANPUR"),
    ("28", "SHAHJAHANPUR"), ("17", "SHAMLI"), ("67", "SHRAWASTI"),
    ("73", "SIDDHARTA NAGAR"), ("32", "SITAPUR"), ("90", "SONBHADRA"),
    ("61", "SULTANPUR"), ("35", "UNNAO"), ("85", "VARANASI"),
]

BLOCK_MARKERS = (
    "just a moment",
    "attention required",
    "cf-error",
    "cloudflare",
    "checking your browser",
)

NOT_FOUND_MARKERS = (
    "no record",
    "record not found",
    "invalid roll",
    "roll number does not exist",
    "please enter valid",
)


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


class UPMSPConnector(BaseConnector):
    """Connector for the Uttar Pradesh board result portal (plain HTTP)."""

    id = "upmsp"
    name = "Uttar Pradesh Madhyamik Shiksha Parishad (UPMSP, 10th & 12th)"
    default_url = "https://results.upmsp.edu.in/ResultHighSchool_2023.aspx"
    description = (
        "UPMSP High School (10th) and Intermediate (12th) results. Needs district, "
        "exam year and roll number; the captcha is read from the page itself."
    )

    server_side = False
    server_side_note = (
        "UPMSP's site is behind a Cloudflare bot check that blocks server requests. "
        "Open results.upmsp.edu.in in your own browser for this board."
    )

    required_fields = [
        {
            "key": "class_level",
            "label": "Class",
            "type": "select",
            "required": True,
            "options": [
                {"value": "10", "label": "High School (10th)"},
                {"value": "12", "label": "Intermediate (12th)"},
            ],
        },
        {
            "key": "district",
            "label": "District",
            "type": "select",
            "required": True,
            "options": [{"value": code, "label": name} for code, name in DISTRICTS],
        },
        {
            "key": "exam_year",
            "label": "Exam Year",
            "type": "select",
            "required": True,
            "options": [{"value": year, "label": year} for year in YEARS],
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
        return "upmsp.edu.in" in url.lower()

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
    def _hidden(html: str, element_id: str) -> str:
        m = re.search(r'id="%s"[^>]*value="([^"]*)"' % re.escape(element_id), html) or \
            re.search(r'name="%s"[^>]*value="([^"]*)"' % re.escape(element_id), html)
        return m.group(1) if m else ""

    def _parse(self, html: str, student: Dict[str, Any]) -> StudentResult:
        roll = str(student.get("roll_number") or student.get("enrollment") or "").strip()
        result = StudentResult(
            enrollment=roll,
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )

        lowered = html.lower()
        if any(marker in lowered for marker in NOT_FOUND_MARKERS):
            result.status = "Failed"
            result.error_message = "UPMSP has no result for this roll number in the selected district and year."
            return result

        text = _clean(re.sub(r"<[^>]+>", " ", html_lib.unescape(html)))
        rows = _rows(html)

        for pattern, attr in (
            (r"(?:student|candidate)?\s*name\s*[:\-]\s*([A-Za-z][A-Za-z .]{2,60})", "student_name"),
            (r"father(?:'s)?\s*name\s*[:\-]\s*([A-Za-z][A-Za-z .]{2,60})", "father_name"),
            (r"mother(?:'s)?\s*name\s*[:\-]\s*([A-Za-z][A-Za-z .]{2,60})", "mother_name"),
            (r"(?:school|institute)\s*(?:name)?\s*[:\-]\s*([A-Za-z0-9][A-Za-z0-9 .,&()\-/]{3,90})", "institute"),
            (r"roll\s*(?:no|number)\.?\s*[:\-]?\s*([0-9]{5,10})", "roll_number"),
        ):
            m = re.search(pattern, text, re.I)
            if m and hasattr(result, attr):
                setattr(result, attr, _clean(m.group(1)))

        subjects: List[SubjectMarks] = []
        for row in rows:
            if len(row) < 3:
                continue
            nums = []
            label = ""
            code = ""
            for cell in row:
                cleaned = cell.replace(",", "").strip()
                if re.match(r"^\d{1,3}(?:\.\d+)?$", cleaned):
                    nums.append(float(cleaned))
                elif not label and len(cell.strip()) > 2 and not re.match(r"^[\d.]+$", cell.strip()):
                    label = cell.strip()
                elif not code and re.match(r"^[A-Z0-9\-]{2,10}$", cell.strip()):
                    code = cell.strip()
            if not label or len(nums) < 2:
                continue
            subjects.append(SubjectMarks(
                code=code,
                name=label,
                total_max=max(nums),
                total_obtained=nums[-1],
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

        if not subjects and not result.student_name:
            result.status = "Failed"
            result.error_message = "The UPMSP page was returned but no student details could be read from it."
            return result

        result.status = "Success"
        return result

    def fetch_result(
        self,
        portal_url: str,
        student_data: Dict[str, Any],
        options: Dict[str, Any],
        output_dir: str,
    ) -> StudentResult:
        from engine.security import validate_portal_for_connector

        roll = str(student_data.get("roll_number") or student_data.get("enrollment") or "").strip()
        class_level = str(student_data.get("class_level") or "10").strip()
        district = str(student_data.get("district") or "").strip()
        year = str(student_data.get("exam_year") or YEARS[0]).strip()

        result = StudentResult(
            enrollment=roll,
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )

        if not roll or not re.match(r"^[0-9]{4,10}$", roll):
            result.status = "Skipped"
            result.error_message = "A numeric roll number is required."
            return result
        if not district:
            result.status = "Skipped"
            result.error_message = "Choose a district."
            return result

        page = CLASS_PATHS.get(class_level, CLASS_PATHS["10"])
        url = f"https://results.upmsp.edu.in/{page}"
        allowed, why = validate_portal_for_connector(portal_url or url, self.id)
        if not allowed:
            result.status = "Failed"
            result.error_message = f"Blocked portal URL: {why}"
            return result

        base_name = "".join(ch for ch in roll if ch.isalnum())
        pdf_path = os.path.join(output_dir, f"upmsp_{class_level}_{base_name}.pdf")

        try:
            with _REQUEST_GATE:
                self._throttle()
                session = requests.Session()
                session.headers.update({
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml",
                    "Accept-Language": "en-IN,en;q=0.9",
                })
                page_response = request_with_guard(session, "GET", url, self.id, timeout=REQUEST_TIMEOUT)

                if page_response.status_code in (403, 429) or any(
                    marker in page_response.text.lower() for marker in BLOCK_MARKERS
                ):
                    result.status = "Failed"
                    result.error_message = (
                        f"UPMSP's site answered HTTP {page_response.status_code} with a Cloudflare bot check "
                        "that a server request cannot pass. Open the portal in your own browser to see the result."
                    )
                    return result

                if page_response.status_code >= 400:
                    result.status = "Failed"
                    result.error_message = f"The UPMSP server answered HTTP {page_response.status_code}."
                    return result

                captcha = self._hidden(page_response.text, "ctl00_cphBody_HiddenField_CaptchaCode") or \
                    self._hidden(page_response.text, "ctl00$cphBody$HiddenField_CaptchaCode")
                if not captcha:
                    m = re.search(r'HiddenField_CaptchaCode[^>]*value="([^"]+)"', page_response.text)
                    captcha = m.group(1) if m else ""

                payload = {
                    "__EVENTTARGET": "",
                    "__EVENTARGUMENT": "",
                    "ctl00$cphBody$ddl_districtCode": district,
                    "ctl00$cphBody$ddl_ExamYear": year,
                    "ctl00$cphBody$txt_RollNumber": roll,
                    "ctl00$cphBody$TxtCAPTCHA": captcha,
                    "ctl00$cphBody$btnSubmit": "Submit",
                }
                for name in ("__VIEWSTATE", "__VIEWSTATEGENERATOR", "__EVENTVALIDATION",
                             "__VIEWSTATEENCRYPTED", "ctl00$cphBody$HiddenField_CaptchaCode"):
                    value = self._hidden(page_response.text, name.replace("$", "_")) or \
                        self._hidden(page_response.text, name)
                    if value:
                        payload[name] = value

                posted = request_with_guard(
                    session, "POST", url, self.id,
                    data=payload,
                    timeout=REQUEST_TIMEOUT,
                    headers={"Referer": url, "Content-Type": "application/x-www-form-urlencoded"},
                )

            if posted.status_code in (403, 429) or any(marker in posted.text.lower() for marker in BLOCK_MARKERS):
                result.status = "Failed"
                result.error_message = (
                    f"UPMSP's site answered HTTP {posted.status_code} with a Cloudflare challenge. "
                    "Open the portal in your own browser to see the result."
                )
                return result

            parsed = self._parse(posted.text, student_data)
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
            result.status = "Failed"
            result.error_message = "The UPMSP server did not respond in time."
        except requests.RequestException as exc:
            result.status = "Failed"
            result.error_message = f"Could not reach the UPMSP server ({exc.__class__.__name__})."
        return result
