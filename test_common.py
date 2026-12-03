import os
import tempfile
import unittest

from common import _progress_paths, _remove_progress_files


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


if __name__ == "__main__":
    unittest.main()
