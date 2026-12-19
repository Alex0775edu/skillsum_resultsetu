"""Excel parsing and report generation edge cases.

Every case here is local: no portal is contacted.
"""
import io
import os
import tempfile
import unittest
import zipfile

os.environ.setdefault("JOBS_STORE", "memory")

import pandas as pd
import openpyxl

from connectors.base import StudentResult, SubjectMarks
from engine.analytics import AcademicAnalytics
from engine.excel_parser import ExcelParser
from engine.exporter import ResultExporter


def workbook_bytes(rows, columns=None):
    frame = pd.DataFrame(rows, columns=columns)
    buffer = io.BytesIO()
    frame.to_excel(buffer, index=False)
    return buffer.getvalue()


class TestExcelParsing(unittest.TestCase):
    def test_empty_workbook_is_rejected(self):
        data = workbook_bytes([])
        with self.assertRaises(ValueError):
            ExcelParser.parse_file(data, "empty.xlsx")

    def test_header_only_workbook_has_no_rows(self):
        data = workbook_bytes([], columns=["Enrollment", "DOB"])
        parsed = ExcelParser.parse_file(data, "header.xlsx")
        self.assertEqual(parsed["total_rows"], 0)

    def test_duplicates_are_counted_and_removed(self):
        data = workbook_bytes([
            {"Enrollment_Number": "E001", "Date_of_Birth": "01/01/2005"},
            {"Enrollment_Number": "E001", "Date_of_Birth": "01/01/2005"},
            {"Enrollment_Number": "E002", "Date_of_Birth": "02/02/2005"},
        ])
        parsed = ExcelParser.parse_file(data, "dupes.xlsx")
        self.assertEqual(parsed["duplicate_count"], 1)
        records, stats = ExcelParser.extract_student_records(
            data, "dupes.xlsx", {"enrollment": "Enrollment_Number", "dob": "Date_of_Birth"},
            remove_duplicates=True)
        self.assertEqual(len(records), 2)
        self.assertEqual(stats["duplicates"], 1)

    def test_missing_enrollment_column_is_reported(self):
        data = workbook_bytes([{"Name": "A", "DOB": "01/01/2005"}])
        with self.assertRaises(ValueError):
            ExcelParser.extract_student_records(data, "missing.xlsx", {"enrollment": "Enrollment"})

    def test_dob_formats_are_normalised(self):
        data = workbook_bytes([
            {"Enrollment_Number": "E001", "Date_of_Birth": "2005-07-05"},
            {"Enrollment_Number": "E002", "Date_of_Birth": "5.7.2005"},
            {"Enrollment_Number": "E003", "Date_of_Birth": "05/07/2005"},
        ])
        records, _stats = ExcelParser.extract_student_records(
            data, "dob.xlsx", {"enrollment": "Enrollment_Number", "dob": "Date_of_Birth"})
        self.assertEqual([r["dob"] for r in records], ["05/07/2005", "05/07/2005", "05/07/2005"])

    def test_row_limit_is_enforced(self):
        data = workbook_bytes([{"Enrollment_Number": f"E{i:05d}"} for i in range(5001)])
        with self.assertRaises(ValueError):
            ExcelParser.parse_file(data, "big.xlsx")

    def test_hindi_names_survive_a_round_trip(self):
        data = workbook_bytes([
            {"Enrollment_Number": "E001", "Student_Name": "आदित्य कुमार"},
            {"Enrollment_Number": "E002", "Student_Name": "प्रिया वर्मा"},
        ])
        parsed = ExcelParser.parse_file(data, "hindi.xlsx")
        names = [row["Student_Name"] for row in parsed["preview_records"]]
        self.assertIn("आदित्य कुमार", names)


class TestReports(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="resultsetu-report-")
        self.results = [
            StudentResult(enrollment="E001", student_name="आदित्य कुमार", total_obtained=450,
                          total_max=500, overall_percentage=90.0, result_status="PASS",
                          division="Grade 1", status="Success",
                          subjects=[SubjectMarks(code="S1", name="Maths", total_max=100,
                                                 total_obtained=90, status="PASS")]),
            StudentResult(enrollment="E002", student_name="Priya", total_obtained=400,
                          total_max=500, overall_percentage=80.0, result_status="PASS",
                          division="Grade 2", status="Success",
                          subjects=[SubjectMarks(code="S1", name="Maths", total_max=100,
                                                 total_obtained=70, status="PASS")]),
            StudentResult(enrollment="E003", student_name="No Result", status="Failed",
                          error_message="Portal returned no record."),
        ]

    def test_missing_marks_are_not_invented(self):
        path = os.path.join(self.dir, "consolidated.xlsx")
        ResultExporter.generate_consolidated_excel(self.results, {"include_all_subjects": True}, path)
        wb = openpyxl.load_workbook(path)
        ws = wb["Consolidated Results"]
        headers = [c.value for c in ws[1]]
        total_col = headers.index("Total Obtained") + 1
        # Row 4 is the failed record: it must show a placeholder, never 0.
        # Excel hides the apostrophe the sanitiser adds to a leading "-".
        value = ws.cell(row=4, column=total_col).value
        self.assertIn(value, ("-", "'-"))
        self.assertNotEqual(value, 0)
        name_col = headers.index("Student Name") + 1
        self.assertEqual(ws.cell(row=2, column=name_col).value, "आदित्य कुमार")

    def test_formula_injection_is_neutralised(self):
        self.assertEqual(ResultExporter._sanitize_cell_value("=1+1"), "'=1+1")
        self.assertEqual(ResultExporter._sanitize_cell_value("safe"), "safe")

    def test_topper_ranking_handles_ties(self):
        tied = [
            StudentResult(enrollment="A", total_obtained=100, overall_percentage=80.0, status="Success"),
            StudentResult(enrollment="B", total_obtained=100, overall_percentage=80.0, status="Success"),
            StudentResult(enrollment="C", total_obtained=90, overall_percentage=70.0, status="Success"),
        ]
        ranks = [row["rank"] for row in AcademicAnalytics.calculate_rankings(tied)]
        self.assertEqual(ranks, [1, 1, 3])

    def test_pdf_and_zips(self):
        pdf = os.path.join(self.dir, "E001.pdf")
        ResultExporter.generate_individual_student_pdf(self.results[0], pdf)
        self.assertTrue(os.path.exists(pdf))
        self.assertGreater(os.path.getsize(pdf), 500)

        archive = os.path.join(self.dir, "marksheets.zip")
        ResultExporter.create_marksheets_zip([pdf], archive)
        with zipfile.ZipFile(archive) as zf:
            self.assertEqual(zf.namelist(), ["E001.pdf"])

        consolidated = os.path.join(self.dir, "consolidated.xlsx")
        ResultExporter.generate_consolidated_excel(self.results, {}, consolidated)
        complete = os.path.join(self.dir, "complete.zip")
        ResultExporter.create_complete_package_zip(consolidated, None, [pdf],
                                                   {"total_records": 3}, complete)
        with zipfile.ZipFile(complete) as zf:
            names = zf.namelist()
        self.assertIn("summary_report.json", names)
        self.assertIn("marksheets/E001.pdf", names)
        self.assertTrue(all(not n.startswith("/") and ".." not in n for n in names))


if __name__ == "__main__":
    unittest.main()
