from __future__ import annotations

import unittest

from backend.json_server import _resolve_upload_destination


class BackendUploadTests(unittest.TestCase):
    def test_resolve_upload_destination_prefers_explicit_path(self) -> None:
        self.assertEqual(
            _resolve_upload_destination(path="docs/report.pdf", filename="ignored.pdf"),
            "docs/report.pdf",
        )

    def test_resolve_upload_destination_falls_back_to_filename_basename(self) -> None:
        self.assertEqual(
            _resolve_upload_destination(path=None, filename="/tmp/report.pdf"),
            "report.pdf",
        )

    def test_resolve_upload_destination_keeps_relative_current_directory_targets(self) -> None:
        self.assertEqual(
            _resolve_upload_destination(path="./report.pdf", filename="ignored.pdf"),
            "./report.pdf",
        )

    def test_resolve_upload_destination_requires_path_or_filename(self) -> None:
        with self.assertRaises(ValueError):
            _resolve_upload_destination(path=None, filename=None)


if __name__ == "__main__":
    unittest.main()
