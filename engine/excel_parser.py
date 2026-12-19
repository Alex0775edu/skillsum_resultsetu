"""
Excel Upload Parser with Smart Validation, Column Auto-Detection,
Duplicate Review, and Record Verification.
"""
import io
import re
import zipfile
from datetime import datetime
from typing import Dict, List, Any, Optional, Tuple

import pandas as pd

# Hard limits that keep a hostile workbook from exhausting the server process.
MAX_ROWS = 5000
MAX_COLUMNS = 60
MAX_ZIP_ENTRIES = 2000
MAX_UNCOMPRESSED_BYTES = 80 * 1024 * 1024
MAX_CELL_LENGTH = 200
XLS_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


class ExcelParser:
    """Handles Excel file upload parsing, column auto-detection, preview, and validation."""

    COLUMN_SYNONYMS = {
        "enrollment": [
            "enrollment_number", "enrollment", "enrolment", "enrollmentno",
            "enrollment no", "enrolment no", "roll", "rollno", "roll no",
            "roll number", "registration", "reg no", "regno", "studentid",
            "student id", "enr", "enrno", "enr no", "enrollment_num", "roll_num", "seat_no"
        ],
        "dob": [
            "date_of_birth", "dob", "date of birth", "birthdate", "birth date",
            "birth", "dateofbirth", "d_o_b"
        ],
        "name": [
            "name", "student name", "student_name", "candidate name",
            "candidate_name", "student", "full_name"
        ],
        "father_name": [
            "father_name", "father name", "father's name", "fathers name", "guardian_name"
        ],
        "branch": [
            "branch", "branch_name", "department", "course", "stream", "discipline"
        ]
    }

    @staticmethod
    def _guard_workbook(file_bytes: bytes, filename: str) -> None:
        """Reject zip bombs, oversized workbooks and files that are not really
        Excel before a parser touches them."""
        if not file_bytes:
            raise ValueError("The uploaded file is empty.")

        if filename.lower().endswith(".xls"):
            if not file_bytes.startswith(XLS_MAGIC):
                raise ValueError("This file is not a valid .xls workbook. Save it as .xlsx and try again.")
            return

        if not file_bytes.startswith(b"PK"):
            raise ValueError("This file is not a valid .xlsx workbook. Export it from Excel or Google Sheets and try again.")
        try:
            with zipfile.ZipFile(io.BytesIO(file_bytes)) as archive:
                infos = archive.infolist()
                if len(infos) > MAX_ZIP_ENTRIES:
                    raise ValueError("This workbook has too many internal parts to process.")
                total = sum(info.file_size for info in infos)
                if total > MAX_UNCOMPRESSED_BYTES:
                    raise ValueError("This workbook expands to more than 80 MB of data, which is too large to process.")
                if "[Content_Types].xml" not in archive.namelist():
                    raise ValueError("This file is not a valid .xlsx workbook.")
        except zipfile.BadZipFile:
            raise ValueError("This file is not a valid .xlsx workbook.")

    @staticmethod
    def _check_shape(df: "pd.DataFrame") -> None:
        if len(df.columns) > MAX_COLUMNS:
            raise ValueError(f"The workbook has {len(df.columns)} columns; the limit is {MAX_COLUMNS}. Keep only the columns you need.")
        if len(df) > MAX_ROWS:
            raise ValueError(f"The workbook has {len(df)} rows; the limit is {MAX_ROWS} records per run. Split it into smaller files.")

    @staticmethod
    def normalise_dob(value: Any) -> str:
        """Return a DD/MM/YYYY string, or the original text when unrecognised.

        The format is decided by the text itself instead of a locale guess:
        ``YYYY-MM-DD`` is year-first, everything else with two separators is
        day-first (the convention on Indian board records). Pandas is only a
        fallback, because its own day-first guess can silently swap month and
        day on an ISO date.
        """
        text = str(value).strip()
        if not text:
            return ""
        iso = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", text)
        if iso:
            return f"{int(iso.group(3)):02d}/{int(iso.group(2)):02d}/{iso.group(1)}"
        dmy = re.match(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})$", text)
        if dmy:
            return f"{int(dmy.group(1)):02d}/{int(dmy.group(2)):02d}/{dmy.group(3)}"
        try:
            parsed = pd.to_datetime(text, dayfirst=True, errors="coerce")
            if parsed is not None and not pd.isna(parsed):
                return parsed.strftime("%d/%m/%Y")
        except Exception:
            pass
        return text

    @staticmethod
    def _normalize_name(name: Any) -> str:
        return re.sub(r"[^a-z0-9]", "", str(name).lower())

    @classmethod
    def auto_detect_columns(cls, columns: List[str]) -> Dict[str, Optional[str]]:
        """
        Auto-detect standard fields from given column names.
        Returns a dict mapping standard keys ('enrollment', 'dob', etc.) to actual column names.
        """
        detected: Dict[str, Optional[str]] = {key: None for key in cls.COLUMN_SYNONYMS}
        normalized_cols = {cls._normalize_name(c): c for c in columns}

        for std_key, syn_list in cls.COLUMN_SYNONYMS.items():
            for syn in syn_list:
                norm_syn = cls._normalize_name(syn)
                if norm_syn in normalized_cols:
                    detected[std_key] = normalized_cols[norm_syn]
                    break

        return detected

    @classmethod
    def parse_file(
        cls, file_bytes: bytes, filename: str
    ) -> Dict[str, Any]:
        """
        Parse uploaded Excel file into dataframe and generate summary, preview,
        validation issues, and auto-detected mappings.
        """
        cls._guard_workbook(file_bytes, filename)
        try:
            if filename.lower().endswith(".xls"):
                df = pd.read_excel(io.BytesIO(file_bytes), engine="xlrd")
            else:
                df = pd.read_excel(io.BytesIO(file_bytes), engine="openpyxl")
        except Exception:
            raise ValueError("Could not read this workbook. Please upload a valid .xlsx or .xls file.")

        if len(df.columns) == 0:
            raise ValueError("This workbook has no columns. Add an Enrollment/Roll Number column and try again.")
        cls._check_shape(df)
        columns = [str(c).strip() for c in df.columns]
        df.columns = columns

        detected_mapping = cls.auto_detect_columns(columns)

        # Detect preview rows (first 10)
        preview_records = []
        for idx, row in df.head(10).iterrows():
            rec = {}
            for col in columns:
                val = row[col]
                if pd.isna(val):
                    rec[col] = ""
                elif isinstance(val, (datetime, pd.Timestamp)):
                    rec[col] = val.strftime("%d/%m/%Y")
                else:
                    rec[col] = str(val).strip()
            preview_records.append(rec)

        total_rows = len(df)
        enrollment_col = detected_mapping.get("enrollment")

        duplicate_count = 0
        empty_count = 0
        valid_count = 0
        validation_issues: List[Dict[str, Any]] = []

        if enrollment_col and enrollment_col in df.columns:
            seen_enr = {}
            for row_idx, val in enumerate(df[enrollment_col], start=2):  # Row 2 is first data row
                if pd.isna(val) or str(val).strip() == "" or str(val).strip().lower() == "nan":
                    empty_count += 1
                    validation_issues.append({
                        "row": row_idx,
                        "type": "empty_identifier",
                        "severity": "warning",
                        "message": f"Row {row_idx}: Missing or blank identifier in '{enrollment_col}'."
                    })
                else:
                    val_str = str(int(val) if isinstance(val, float) and val.is_integer() else val).strip()
                    if val_str in seen_enr:
                        duplicate_count += 1
                        first_row = seen_enr[val_str]
                        validation_issues.append({
                            "row": row_idx,
                            "type": "duplicate_entry",
                            "severity": "warning",
                            "message": f"Row {row_idx}: Duplicate identifier '{val_str}' (first observed at Row {first_row})."
                        })
                    else:
                        seen_enr[val_str] = row_idx
                        valid_count += 1
        else:
            valid_count = total_rows

        return {
            "filename": filename,
            "total_rows": total_rows,
            "columns": columns,
            "detected_mapping": detected_mapping,
            "preview_records": preview_records,
            "duplicate_count": duplicate_count,
            "empty_count": empty_count,
            "valid_count": valid_count,
            "validation_issues": validation_issues[:50],  # Keep first 50 row issues
        }

    @classmethod
    def extract_student_records(
        cls,
        file_bytes: bytes,
        filename: str,
        column_mapping: Dict[str, str],
        remove_duplicates: bool = True
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """
        Extract clean student records using verified or user-mapped column names.
        Returns extracted student dicts and comprehensive validation statistics.
        """
        cls._guard_workbook(file_bytes, filename)
        try:
            if filename.lower().endswith(".xls"):
                df = pd.read_excel(io.BytesIO(file_bytes), engine="xlrd")
            else:
                df = pd.read_excel(io.BytesIO(file_bytes), engine="openpyxl")
        except Exception:
            raise ValueError("Could not read this workbook. Please upload a valid .xlsx or .xls file.")

        cls._check_shape(df)
        columns = [str(c).strip() for c in df.columns]
        df.columns = columns

        enrollment_col = column_mapping.get("enrollment")
        dob_col = column_mapping.get("dob")
        name_col = column_mapping.get("name")
        father_col = column_mapping.get("father_name")
        branch_col = column_mapping.get("branch")

        if not enrollment_col or enrollment_col not in df.columns:
            raise ValueError(f"Selected Enrollment/Roll column '{enrollment_col}' was not found in the file.")

        records = []
        seen_enrollments = {}
        row_issues = []
        stats = {
            "total": len(df),
            "valid": 0,
            "duplicates": 0,
            "empty": 0,
            "issues": []
        }

        for idx, row in df.iterrows():
            row_num = idx + 2
            raw_enr = row[enrollment_col]

            if pd.isna(raw_enr):
                stats["empty"] += 1
                row_issues.append({"row": row_num, "reason": "Empty enrollment field"})
                continue

            # Format enrollment (convert float like 210123.0 to integer string)
            if isinstance(raw_enr, float) and raw_enr.is_integer():
                enrollment = str(int(raw_enr)).strip()
            else:
                enrollment = str(raw_enr).strip()[:MAX_CELL_LENGTH]

            if not enrollment or enrollment.lower() == "nan":
                stats["empty"] += 1
                row_issues.append({"row": row_num, "reason": "Empty/NaN enrollment value"})
                continue

            # Check duplicate
            if enrollment in seen_enrollments:
                stats["duplicates"] += 1
                first_seen = seen_enrollments[enrollment]
                row_issues.append({"row": row_num, "reason": f"Duplicate of Row {first_seen} ({enrollment})"})
                if remove_duplicates:
                    continue
            else:
                seen_enrollments[enrollment] = row_num

            # Date of birth formatting
            dob_val = ""
            if dob_col and dob_col in df.columns:
                raw_dob = row[dob_col]
                if not pd.isna(raw_dob):
                    if isinstance(raw_dob, (datetime, pd.Timestamp)):
                        dob_val = raw_dob.strftime("%d/%m/%Y")
                    else:
                        dob_val = cls.normalise_dob(raw_dob)

            name_val = ""
            if name_col and name_col in df.columns and not pd.isna(row[name_col]):
                name_val = str(row[name_col]).strip()[:MAX_CELL_LENGTH]

            father_val = ""
            if father_col and father_col in df.columns and not pd.isna(row[father_col]):
                father_val = str(row[father_col]).strip()[:MAX_CELL_LENGTH]

            branch_val = ""
            if branch_col and branch_col in df.columns and not pd.isna(row[branch_col]):
                branch_val = str(row[branch_col]).strip()[:MAX_CELL_LENGTH]

            records.append({
                "row_index": row_num,
                "enrollment": enrollment,
                "roll_number": enrollment,
                "dob": dob_val,
                "name": name_val,
                "father_name": father_val,
                "branch": branch_val
            })
            stats["valid"] += 1

        stats["issues"] = row_issues
        return records, stats
