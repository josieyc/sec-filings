import csv
import os
import tempfile
import unittest

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

from common import (
    _progress_paths,
    _remove_progress_files,
    _write_year_workbook,
    read_workbook_records,
)
from config import DETAIL_OUTPUT_FIELDS, MAIN_OUTPUT_FIELDS


class ProgressFileTests(unittest.TestCase):
    def test_progress_files_are_migrated_and_removed_after_success(self) -> None:
        with tempfile.TemporaryDirectory() as output_directory:
            output_path = os.path.join(output_directory, "sample.xlsx")
            legacy_paths = (
                output_path + ".main-progress.csv",
                output_path + ".detail-progress.csv",
            )
            for path in legacy_paths:
                with open(path, "w", encoding="utf-8") as progress_file:
                    progress_file.write("checkpoint")

            main_path, detail_path = _progress_paths(output_path)
            self.assertTrue(all(os.path.exists(path) for path in (main_path, detail_path)))
            self.assertFalse(any(os.path.exists(path) for path in legacy_paths))

            _remove_progress_files(
                {
                    "sample": {
                        "main_progress_path": main_path,
                        "detail_progress_path": detail_path,
                    }
                }
            )

            self.assertFalse(os.path.exists(main_path))
            self.assertFalse(os.path.exists(detail_path))
            self.assertFalse(os.path.exists(os.path.dirname(main_path)))


class WorkbookExportTests(unittest.TestCase):
    def test_skips_formatted_but_empty_input_rows(self) -> None:
        with tempfile.TemporaryDirectory() as input_directory:
            input_path = os.path.join(input_directory, "input.xlsx")
            workbook = Workbook()
            sheet = workbook.active
            sheet.append(["CIK", "cname", "FILEDATE", "filename"])
            sheet["A2"].font = Font(bold=True)
            sheet["C3"].number_format = "yyyy-mm-dd"
            sheet.append(
                [
                    "1800",
                    "ABBOTT LABORATORIES",
                    "2015-03-13",
                    "https://example.test/filing.txt",
                ]
            )
            workbook.save(input_path)
            workbook.close()

            records = list(read_workbook_records(input_path, 2, None))

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["source_row"], 4)
        self.assertEqual(records[0]["cik"], "1800")

    def test_primary_key_is_hidden_but_retained_for_internal_matching(self) -> None:
        with tempfile.TemporaryDirectory() as output_directory:
            output_path = os.path.join(output_directory, "sample.xlsx")
            main_path = os.path.join(output_directory, "main.csv")
            detail_path = os.path.join(output_directory, "detail.csv")
            primary_key = "1234|2016-01-02"

            for path, fields in (
                (main_path, MAIN_OUTPUT_FIELDS),
                (detail_path, DETAIL_OUTPUT_FIELDS),
            ):
                with open(path, "w", encoding="utf-8-sig", newline="") as file:
                    writer = csv.DictWriter(file, fieldnames=fields)
                    writer.writeheader()
                    writer.writerow(
                        {
                            field: primary_key if field == "PRIMARY KEY" else ""
                            for field in fields
                        }
                    )

            _write_year_workbook(output_path, main_path, detail_path)

            workbook = load_workbook(output_path, read_only=False)
            for sheet_name in ("Main Analysis Table", "Raw Paragraph Detail"):
                sheet = workbook[sheet_name]
                self.assertTrue(sheet.column_dimensions["A"].hidden)
                self.assertEqual(sheet["A1"].value, "PRIMARY KEY")
                self.assertEqual(sheet["A2"].value, primary_key)
            workbook.close()


if __name__ == "__main__":
    unittest.main()
