from __future__ import annotations

import base64
from pathlib import Path
import tempfile
import unittest
import zipfile

from executors.document_executor import DocumentExecutorToolRunner


class DocumentExecutorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self._temp_dir.name)
        self.runner = DocumentExecutorToolRunner(
            roots=[str(self.root)],
            unsafe_full_access=False,
            default_root=self.root,
        )

    def tearDown(self) -> None:
        self.runner.close()
        self._temp_dir.cleanup()

    def test_file_write_supports_base64_binary_uploads(self) -> None:
        path = self.root / "uploads" / "sample.pdf"
        payload = base64.b64encode(b"%PDF-sample").decode("ascii")

        result = self.runner.execute(
            "write_file",
            {"path": str(path), "content": payload, "encoding": "base64"},
        )

        self.assertEqual(result["bytes_written"], len(b"%PDF-sample"))
        self.assertEqual(path.read_bytes(), b"%PDF-sample")

    def test_relative_upload_path_lands_in_executor_root(self) -> None:
        payload = base64.b64encode(b"%PDF-root").decode("ascii")

        result = self.runner.execute(
            "write_file",
            {"path": "sample.pdf", "content": payload, "encoding": "base64"},
        )

        self.assertEqual(result["path"], str(self.root / "sample.pdf"))
        self.assertEqual((self.root / "sample.pdf").read_bytes(), b"%PDF-root")

    def test_file_mkdir_and_move_support_upload_relocation(self) -> None:
        source_path = self.root / "incoming.pdf"
        source_path.write_bytes(b"%PDF-move")

        mkdir_result = self.runner.execute("create_directory", {"path": "docs/uploads"})
        move_result = self.runner.execute(
            "move_file",
            {
                "old_path": "incoming.pdf",
                "new_path": "docs/uploads/final.pdf",
            },
        )

        self.assertTrue(mkdir_result["created"])
        self.assertEqual(move_result["new_path"], str(self.root / "docs" / "uploads" / "final.pdf"))
        self.assertFalse(source_path.exists())
        self.assertEqual((self.root / "docs" / "uploads" / "final.pdf").read_bytes(), b"%PDF-move")

    def test_file_find_matches_names_and_globs(self) -> None:
        reports_dir = self.root / "reports"
        reports_dir.mkdir()
        (reports_dir / "status-2026.pdf").write_text("placeholder", encoding="utf-8")
        (reports_dir / "summary.txt").write_text("hello", encoding="utf-8")

        by_query = self.runner.execute(
            "find_files",
            {"path": str(self.root), "query": "status"},
        )
        by_glob = self.runner.execute(
            "find_files",
            {"path": str(self.root), "glob": "*.txt"},
        )

        self.assertEqual(len(by_query["matches"]), 1)
        self.assertTrue(by_query["matches"][0]["path"].endswith("status-2026.pdf"))
        self.assertEqual(len(by_glob["matches"]), 1)
        self.assertTrue(by_glob["matches"][0]["path"].endswith("summary.txt"))

    def test_file_classify_reports_basic_type_information(self) -> None:
        path = self.root / "note.txt"
        path.write_text("hello", encoding="utf-8")

        result = self.runner.execute("classify_file", {"path": "note.txt"})

        self.assertEqual(result["path"], str(path))
        self.assertIn("text", result["mime_type"])
        self.assertTrue(result["description"])

    def test_document_read_png_returns_image_metadata(self) -> None:
        path = self.root / "pixel.png"
        png_bytes = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO7Z0ioAAAAASUVORK5CYII="
        )
        path.write_bytes(png_bytes)

        result = self.runner.execute("read_document", {"path": "pixel.png"})

        self.assertEqual(result["document_type"], "image")
        self.assertEqual(result["image_format"], "png")
        self.assertEqual(result["width"], 1)
        self.assertEqual(result["height"], 1)
        self.assertEqual(result["mime_type"], "image/png")

    def test_document_read_docx_returns_paragraphs_and_tables(self) -> None:
        path = self.root / "notes.docx"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(
                "word/document.xml",
                (
                    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                    "<w:body>"
                    "<w:p><w:r><w:t>Hello DOCX</w:t></w:r></w:p>"
                    "<w:tbl>"
                    "<w:tr><w:tc><w:p><w:r><w:t>A1</w:t></w:r></w:p></w:tc>"
                    "<w:tc><w:p><w:r><w:t>B1</w:t></w:r></w:p></w:tc></w:tr>"
                    "</w:tbl>"
                    "</w:body>"
                    "</w:document>"
                ),
            )

        result = self.runner.execute("read_document", {"path": str(path)})

        self.assertEqual(result["document_type"], "docx")
        self.assertEqual(result["paragraphs"], ["Hello DOCX"])
        self.assertEqual(result["tables"][0]["rows"][0], ["A1", "B1"])

    def test_document_read_pptx_returns_slide_text(self) -> None:
        path = self.root / "deck.pptx"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(
                "ppt/slides/slide1.xml",
                (
                    '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                    "<p:cSld><p:spTree><p:sp><p:txBody>"
                    "<a:p><a:r><a:t>Deck Title</a:t></a:r></a:p>"
                    "<a:p><a:r><a:t>Bullet one</a:t></a:r></a:p>"
                    "</p:txBody></p:sp></p:spTree></p:cSld>"
                    "</p:sld>"
                ),
            )

        result = self.runner.execute("read_document", {"path": str(path)})

        self.assertEqual(result["document_type"], "pptx")
        self.assertEqual(result["slide_count"], 1)
        self.assertEqual(result["slides"][0]["title"], "Deck Title")
        self.assertEqual(result["slides"][0]["text"], ["Deck Title", "Bullet one"])

    def test_document_read_xlsx_returns_sheet_rows(self) -> None:
        path = self.root / "sheet.xlsx"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(
                "xl/workbook.xml",
                (
                    '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                    '<sheets><sheet name="SheetOne" sheetId="1" r:id="rId1"/></sheets>'
                    "</workbook>"
                ),
            )
            archive.writestr(
                "xl/sharedStrings.xml",
                (
                    '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                    "<si><t>Name</t></si>"
                    "<si><t>Value</t></si>"
                    "</sst>"
                ),
            )
            archive.writestr(
                "xl/worksheets/sheet1.xml",
                (
                    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                    "<sheetData>"
                    '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
                    '<row r="2"><c r="A2"><v>42</v></c><c r="B2" t="inlineStr"><is><t>Answer</t></is></c></row>'
                    "</sheetData>"
                    "</worksheet>"
                ),
            )

        result = self.runner.execute("read_document", {"path": str(path)})

        self.assertEqual(result["document_type"], "xlsx")
        self.assertEqual(result["sheet_count"], 1)
        self.assertEqual(result["sheets"][0]["name"], "SheetOne")
        self.assertEqual(result["sheets"][0]["rows"][0], ["Name", "Value"])
        self.assertEqual(result["sheets"][0]["rows"][1], ["42", "Answer"])


if __name__ == "__main__":
    unittest.main()
