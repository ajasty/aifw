from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import struct
import sys
import tempfile
from typing import Any, Callable
import xml.etree.ElementTree as ET
import zipfile

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from executors.executor import BaseExecutorApp, BaseExecutorToolRunner
from executors.tool_support import canonical_executor_tool_name


_PDF_PAGE_LIMIT = 50
_DOCX_PARAGRAPH_LIMIT = 250
_DOCX_TABLE_LIMIT = 25
_DOCX_TABLE_ROW_LIMIT = 100
_DOCX_TABLE_COL_LIMIT = 20
_PPTX_SLIDE_LIMIT = 50
_XLSX_SHEET_LIMIT = 20
_XLSX_ROW_LIMIT = 200
_XLSX_COL_LIMIT = 30
_TEXT_BLOCK_CHAR_LIMIT = 4000
_DOCX_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
_PPTX_NS = {
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
}
_XLSX_NS = {"main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


class DocumentExecutorToolRunner(BaseExecutorToolRunner):
    def execute(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        request_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        del request_context
        tool_name = canonical_executor_tool_name(tool_name)
        if tool_name == "file.read":
            return self._read_file(arguments)
        if tool_name == "file.write":
            return self._write_file(arguments)
        if tool_name == "file.mkdir":
            return self._mkdir_path(arguments)
        if tool_name == "file.move":
            return self._move_path(arguments)
        if tool_name == "file.list":
            return self._list_path(arguments)
        if tool_name == "file.find":
            return self._find_files(arguments)
        if tool_name == "file.stat":
            return self._stat_path(arguments)
        if tool_name == "file.classify":
            return self._classify_path(arguments)
        if tool_name == "file.search_text":
            return self._search_text(arguments)
        if tool_name == "document.read":
            return self._read_document(arguments)
        raise RuntimeError(f"Unsupported tool: {tool_name}")

    def supported_tools(self) -> list[str]:
        return [
            "read_text_file",
            "write_file",
            "create_directory",
            "move_file",
            "list_files",
            "find_files",
            "stat_file",
            "classify_file",
            "search_text",
            "read_document",
        ]

    def _read_document(self, arguments: dict[str, Any]) -> dict[str, Any]:
        path = self._resolve_path(arguments.get("path"))
        suffix = path.suffix.lower()
        if not path.exists() or not path.is_file():
            raise RuntimeError(f"Document path does not exist: {path}")
        if suffix == ".pdf":
            return _read_pdf_document(path)
        if suffix in {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff"}:
            return _read_image_document(path)
        if suffix == ".docx":
            return _read_docx_document(path)
        if suffix == ".doc":
            return _read_legacy_doc_document(path)
        if suffix == ".pptx":
            return _read_pptx_document(path)
        if suffix == ".ppt":
            return _read_legacy_ppt_document(path)
        if suffix == ".xlsx":
            return _read_xlsx_document(path)
        if suffix == ".xls":
            return _read_legacy_xls_document(path)
        raise RuntimeError(
            f"Unsupported document format '{suffix or path.name}'. "
            "Supported formats: .pdf, .doc, .docx, .ppt, .pptx, .xls, .xlsx."
        )


class DocumentExecutorApp(BaseExecutorApp):
    description = "Headless document executor client for structured document reads"

    def create_runner(
        self,
        *,
        args: argparse.Namespace,
        roots: list[str],
        default_root: Path,
    ) -> DocumentExecutorToolRunner:
        return DocumentExecutorToolRunner(
            roots=roots,
            unsafe_full_access=bool(args.unsafe_full_access),
            default_root=default_root,
        )


def _read_pdf_document(path: Path) -> dict[str, Any]:
    pages: list[str] = []
    reader_name = ""
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]

        pdf = PdfReader(str(path))
        for page in pdf.pages:
            pages.append(_clean_text(page.extract_text() or ""))
        reader_name = "pypdf"
    except ModuleNotFoundError:
        pdftotext = shutil.which("pdftotext")
        if pdftotext is None:
            raise RuntimeError("PDF reading requires the `pypdf` package or the `pdftotext` command.")
        completed = subprocess.run(
            [pdftotext, "-layout", str(path), "-"],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()
            raise RuntimeError(detail or "pdftotext failed to extract text from the PDF.")
        raw_pages = completed.stdout.split("\f")
        pages = [_clean_text(page) for page in raw_pages if page.strip()]
        reader_name = "pdftotext"
    limited_pages = [
        {"page": index + 1, "text": _truncate_text(text)}
        for index, text in enumerate(pages[:_PDF_PAGE_LIMIT])
    ]
    return {
        "path": str(path),
        "sha256": _sha256_for_path(path),
        "document_type": "pdf",
        "reader": reader_name,
        "size": path.stat().st_size,
        "page_count": len(pages),
        "pages": limited_pages,
        "truncated": len(pages) > _PDF_PAGE_LIMIT,
    }


def _read_image_document(path: Path) -> dict[str, Any]:
    metadata = _read_image_metadata(path)
    return {
        "path": str(path),
        "sha256": _sha256_for_path(path),
        "document_type": "image",
        "reader": metadata.get("reader") or "image_header",
        "size": path.stat().st_size,
        "image_format": metadata.get("image_format") or path.suffix.lower().lstrip("."),
        "mime_type": metadata.get("mime_type") or _image_mime_type(path),
        "width": int(metadata.get("width") or 0),
        "height": int(metadata.get("height") or 0),
        "mode": str(metadata.get("mode") or "").strip(),
        "frame_count": int(metadata.get("frame_count") or 1),
        "animated": bool(metadata.get("frame_count", 1) and int(metadata.get("frame_count") or 1) > 1),
    }


def _read_docx_document(path: Path) -> dict[str, Any]:
    with zipfile.ZipFile(path) as archive:
        try:
            xml_bytes = archive.read("word/document.xml")
        except KeyError as exc:
            raise RuntimeError(f"Invalid DOCX file: missing word/document.xml in {path.name}") from exc
    root = ET.fromstring(xml_bytes)
    body = root.find("w:body", _DOCX_NS)
    if body is None:
        raise RuntimeError(f"Invalid DOCX file: missing document body in {path.name}")
    paragraphs: list[str] = []
    tables: list[dict[str, Any]] = []
    for child in body:
        tag = _local_name(child.tag)
        if tag == "p":
            text = _docx_paragraph_text(child)
            if text:
                paragraphs.append(text)
            continue
        if tag == "tbl":
            rows = _docx_table_rows(child)
            if rows:
                tables.append(
                    {
                        "index": len(tables) + 1,
                        "rows": rows[:_DOCX_TABLE_ROW_LIMIT],
                        "truncated": len(rows) > _DOCX_TABLE_ROW_LIMIT,
                    }
                )
    limited_paragraphs = [_truncate_text(text) for text in paragraphs[:_DOCX_PARAGRAPH_LIMIT]]
    return {
        "path": str(path),
        "sha256": _sha256_for_path(path),
        "document_type": "docx",
        "reader": "docx_xml",
        "size": path.stat().st_size,
        "paragraph_count": len(paragraphs),
        "table_count": len(tables),
        "paragraphs": limited_paragraphs,
        "tables": tables[:_DOCX_TABLE_LIMIT],
        "truncated": len(paragraphs) > _DOCX_PARAGRAPH_LIMIT or len(tables) > _DOCX_TABLE_LIMIT,
    }


def _read_legacy_doc_document(path: Path) -> dict[str, Any]:
    antiword = shutil.which("antiword")
    if antiword is not None:
        completed = subprocess.run(
            [antiword, str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()
            raise RuntimeError(detail or "antiword failed to extract text from the DOC file.")
        paragraphs = [_truncate_text(_clean_text(part)) for part in re.split(r"\n\s*\n", completed.stdout) if part.strip()]
        return {
            "path": str(path),
            "sha256": _sha256_for_path(path),
            "document_type": "doc",
            "reader": "antiword",
            "size": path.stat().st_size,
            "paragraph_count": len(paragraphs),
            "paragraphs": paragraphs[:_DOCX_PARAGRAPH_LIMIT],
            "truncated": len(paragraphs) > _DOCX_PARAGRAPH_LIMIT,
        }
    return _convert_with_soffice(path, ".docx", _read_docx_document)


def _read_pptx_document(path: Path) -> dict[str, Any]:
    with zipfile.ZipFile(path) as archive:
        slide_names = sorted(
            [name for name in archive.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", name)],
            key=_pptx_sort_key,
        )
        note_map = {
            _pptx_sort_key(name): _pptx_text_items(archive.read(name))
            for name in archive.namelist()
            if re.fullmatch(r"ppt/notesSlides/notesSlide\d+\.xml", name)
        }
        slides: list[dict[str, Any]] = []
        for slide_name in slide_names[:_PPTX_SLIDE_LIMIT]:
            slide_number = _pptx_sort_key(slide_name)
            text_items = _pptx_text_items(archive.read(slide_name))
            notes = note_map.get(slide_number, [])
            slides.append(
                {
                    "slide": slide_number,
                    "title": text_items[0] if text_items else "",
                    "text": [_truncate_text(item) for item in text_items],
                    "notes": [_truncate_text(item) for item in notes],
                }
            )
    return {
        "path": str(path),
        "sha256": _sha256_for_path(path),
        "document_type": "pptx",
        "reader": "pptx_xml",
        "size": path.stat().st_size,
        "slide_count": len(slide_names),
        "slides": slides,
        "truncated": len(slide_names) > _PPTX_SLIDE_LIMIT,
    }


def _read_legacy_ppt_document(path: Path) -> dict[str, Any]:
    return _convert_with_soffice(path, ".pptx", _read_pptx_document)


def _read_xlsx_document(path: Path) -> dict[str, Any]:
    with zipfile.ZipFile(path) as archive:
        shared_strings = _xlsx_shared_strings(archive)
        sheet_names = _xlsx_sheet_names(archive)
        worksheet_names = sorted(
            [name for name in archive.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", name)],
            key=_xlsx_sort_key,
        )
        sheets: list[dict[str, Any]] = []
        for index, worksheet_name in enumerate(worksheet_names[:_XLSX_SHEET_LIMIT]):
            sheet_label = sheet_names[index] if index < len(sheet_names) else f"Sheet{index + 1}"
            rows, rows_truncated, row_count = _xlsx_sheet_rows(archive.read(worksheet_name), shared_strings)
            sheets.append(
                {
                    "name": sheet_label,
                    "row_count": row_count,
                    "rows": rows[:_XLSX_ROW_LIMIT],
                    "truncated": rows_truncated or len(rows) > _XLSX_ROW_LIMIT,
                }
            )
    return {
        "path": str(path),
        "sha256": _sha256_for_path(path),
        "document_type": "xlsx",
        "reader": "xlsx_xml",
        "size": path.stat().st_size,
        "sheet_count": len(worksheet_names),
        "sheets": sheets,
        "truncated": len(worksheet_names) > _XLSX_SHEET_LIMIT,
    }


def _read_legacy_xls_document(path: Path) -> dict[str, Any]:
    try:
        import xlrd  # type: ignore[import-not-found]
    except ModuleNotFoundError:
        return _convert_with_soffice(path, ".xlsx", _read_xlsx_document)

    workbook = xlrd.open_workbook(str(path))
    sheets: list[dict[str, Any]] = []
    for sheet_index in range(min(workbook.nsheets, _XLSX_SHEET_LIMIT)):
        sheet = workbook.sheet_by_index(sheet_index)
        rows: list[list[str]] = []
        rows_truncated = False
        for row_index in range(min(sheet.nrows, _XLSX_ROW_LIMIT)):
            values = [
                _truncate_text(_clean_text(str(sheet.cell_value(row_index, col_index))))
                for col_index in range(min(sheet.ncols, _XLSX_COL_LIMIT))
            ]
            rows.append(values)
            if sheet.ncols > _XLSX_COL_LIMIT:
                rows_truncated = True
        if sheet.nrows > _XLSX_ROW_LIMIT:
            rows_truncated = True
        sheets.append(
            {
                "name": sheet.name,
                "row_count": sheet.nrows,
                "rows": rows,
                "truncated": rows_truncated,
            }
        )
    return {
        "path": str(path),
        "sha256": _sha256_for_path(path),
        "document_type": "xls",
        "reader": "xlrd",
        "size": path.stat().st_size,
        "sheet_count": workbook.nsheets,
        "sheets": sheets,
        "truncated": workbook.nsheets > _XLSX_SHEET_LIMIT,
    }


def _convert_with_soffice(
    path: Path,
    target_suffix: str,
    reader: Callable[[Path], dict[str, Any]],
) -> dict[str, Any]:
    soffice = shutil.which("soffice")
    if soffice is None:
        raise RuntimeError(
            f"Reading '{path.suffix.lower()}' requires an optional parser or LibreOffice (`soffice`) for conversion."
        )
    with tempfile.TemporaryDirectory(prefix="document-executor-") as temp_dir:
        completed = subprocess.run(
            [
                soffice,
                "--headless",
                "--convert-to",
                target_suffix.lstrip("."),
                "--outdir",
                temp_dir,
                str(path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()
            raise RuntimeError(detail or f"LibreOffice failed to convert {path.name}.")
        converted_path = Path(temp_dir, f"{path.stem}{target_suffix}")
        if not converted_path.exists():
            candidates = list(Path(temp_dir).glob(f"*{target_suffix}"))
            if not candidates:
                raise RuntimeError(f"LibreOffice did not produce a converted {target_suffix} file for {path.name}.")
            converted_path = candidates[0]
        result = reader(converted_path)
    result["path"] = str(path)
    result["sha256"] = _sha256_for_path(path)
    result["source_format"] = path.suffix.lower().lstrip(".")
    return result


def _docx_paragraph_text(element: ET.Element) -> str:
    parts = [text or "" for text in element.findall(".//w:t", _DOCX_NS) for text in [text.text]]
    return _clean_text("".join(parts))


def _docx_table_rows(element: ET.Element) -> list[list[str]]:
    rows: list[list[str]] = []
    for row in element.findall("w:tr", _DOCX_NS):
        cells: list[str] = []
        for cell in row.findall("w:tc", _DOCX_NS)[:_DOCX_TABLE_COL_LIMIT]:
            cell_parts = [
                _docx_paragraph_text(paragraph)
                for paragraph in cell.findall(".//w:p", _DOCX_NS)
            ]
            text = "\n".join(part for part in cell_parts if part)
            cells.append(_truncate_text(text))
        if cells:
            rows.append(cells)
    return rows


def _pptx_text_items(xml_bytes: bytes) -> list[str]:
    root = ET.fromstring(xml_bytes)
    items: list[str] = []
    for text_node in root.findall(".//a:t", _PPTX_NS):
        text = _clean_text(text_node.text or "")
        if text:
            items.append(text)
    return items


def _xlsx_shared_strings(archive: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in archive.namelist():
        return []
    root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
    values: list[str] = []
    for item in root.findall("main:si", _XLSX_NS):
        parts = [node.text or "" for node in item.findall(".//main:t", _XLSX_NS)]
        values.append(_clean_text("".join(parts)))
    return values


def _xlsx_sheet_names(archive: zipfile.ZipFile) -> list[str]:
    if "xl/workbook.xml" not in archive.namelist():
        return []
    root = ET.fromstring(archive.read("xl/workbook.xml"))
    return [
        str(sheet.attrib.get("name") or f"Sheet{index + 1}")
        for index, sheet in enumerate(root.findall("main:sheets/main:sheet", _XLSX_NS))
    ]


def _xlsx_sheet_rows(xml_bytes: bytes, shared_strings: list[str]) -> tuple[list[list[str]], bool, int]:
    root = ET.fromstring(xml_bytes)
    rows: list[list[str]] = []
    rows_truncated = False
    row_elements = root.findall(".//main:sheetData/main:row", _XLSX_NS)
    for row_index, row in enumerate(row_elements):
        cells: dict[int, str] = {}
        highest_index = -1
        for cell in row.findall("main:c", _XLSX_NS):
            column_index = _xlsx_column_index(str(cell.attrib.get("r") or ""))
            if column_index >= _XLSX_COL_LIMIT:
                rows_truncated = True
                continue
            value = _xlsx_cell_value(cell, shared_strings)
            cells[column_index] = _truncate_text(value)
            highest_index = max(highest_index, column_index)
        if not cells:
            continue
        rows.append([cells.get(index, "") for index in range(highest_index + 1)])
        if len(rows) >= _XLSX_ROW_LIMIT:
            if row_index + 1 < len(row_elements):
                rows_truncated = True
            break
    return rows, rows_truncated, len(row_elements)


def _xlsx_cell_value(cell: ET.Element, shared_strings: list[str]) -> str:
    cell_type = str(cell.attrib.get("t") or "").strip().lower()
    if cell_type == "inlinestr":
        parts = [node.text or "" for node in cell.findall(".//main:t", _XLSX_NS)]
        return _clean_text("".join(parts))
    value_node = cell.find("main:v", _XLSX_NS)
    raw_value = value_node.text or "" if value_node is not None else ""
    if cell_type == "s":
        try:
            return shared_strings[int(raw_value)]
        except (IndexError, ValueError):
            return raw_value
    if cell_type == "b":
        return "TRUE" if raw_value == "1" else "FALSE"
    return _clean_text(raw_value)


def _xlsx_column_index(cell_reference: str) -> int:
    letters = "".join(char for char in cell_reference if char.isalpha()).upper()
    if not letters:
        return 0
    result = 0
    for char in letters:
        result = result * 26 + (ord(char) - ord("A") + 1)
    return max(0, result - 1)


def _pptx_sort_key(name: str) -> int:
    match = re.search(r"(\d+)\.xml$", name)
    return int(match.group(1)) if match else 0


def _xlsx_sort_key(name: str) -> int:
    match = re.search(r"sheet(\d+)\.xml$", name)
    return int(match.group(1)) if match else 0


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _read_image_metadata(path: Path) -> dict[str, Any]:
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ModuleNotFoundError:
        return _read_image_metadata_without_pillow(path)
    with Image.open(path) as image:
        frame_count = int(getattr(image, "n_frames", 1) or 1)
        return {
            "reader": "pillow",
            "image_format": str(image.format or path.suffix.lower().lstrip(".")).lower(),
            "mime_type": Image.MIME.get(image.format or "", _image_mime_type(path)),
            "width": int(image.size[0]),
            "height": int(image.size[1]),
            "mode": str(image.mode or ""),
            "frame_count": frame_count,
        }


def _read_image_metadata_without_pillow(path: Path) -> dict[str, Any]:
    header = path.read_bytes()
    suffix = path.suffix.lower()
    if header.startswith(b"\x89PNG\r\n\x1a\n") and len(header) >= 24:
        width, height = struct.unpack(">II", header[16:24])
        return {
            "reader": "image_header",
            "image_format": "png",
            "mime_type": "image/png",
            "width": width,
            "height": height,
            "mode": "",
            "frame_count": 1,
        }
    if header.startswith((b"GIF87a", b"GIF89a")) and len(header) >= 10:
        width, height = struct.unpack("<HH", header[6:10])
        return {
            "reader": "image_header",
            "image_format": "gif",
            "mime_type": "image/gif",
            "width": width,
            "height": height,
            "mode": "",
            "frame_count": 1,
        }
    if header.startswith(b"BM") and len(header) >= 26:
        width, height = struct.unpack("<ii", header[18:26])
        return {
            "reader": "image_header",
            "image_format": "bmp",
            "mime_type": "image/bmp",
            "width": abs(width),
            "height": abs(height),
            "mode": "",
            "frame_count": 1,
        }
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        width, height = _webp_dimensions(header)
        return {
            "reader": "image_header",
            "image_format": "webp",
            "mime_type": "image/webp",
            "width": width,
            "height": height,
            "mode": "",
            "frame_count": 1,
        }
    if header.startswith(b"\xff\xd8"):
        width, height = _jpeg_dimensions(header)
        return {
            "reader": "image_header",
            "image_format": "jpeg",
            "mime_type": "image/jpeg",
            "width": width,
            "height": height,
            "mode": "",
            "frame_count": 1,
        }
    if suffix in {".tif", ".tiff"}:
        width, height = _tiff_dimensions(header)
        return {
            "reader": "image_header",
            "image_format": "tiff",
            "mime_type": "image/tiff",
            "width": width,
            "height": height,
            "mode": "",
            "frame_count": 1,
        }
    raise RuntimeError(
        f"Unsupported image format '{suffix or path.name}'. "
        "Supported image formats include PNG, JPEG, GIF, BMP, WebP, and TIFF."
    )


def _image_mime_type(path: Path) -> str:
    mapping = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".bmp": "image/bmp",
        ".webp": "image/webp",
        ".tif": "image/tiff",
        ".tiff": "image/tiff",
    }
    return mapping.get(path.suffix.lower(), "application/octet-stream")


def _jpeg_dimensions(data: bytes) -> tuple[int, int]:
    index = 2
    while index + 9 < len(data):
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        index += 2
        if marker in {0xD8, 0xD9}:
            continue
        if marker == 0xDA:
            break
        if index + 2 > len(data):
            break
        segment_length = struct.unpack(">H", data[index:index + 2])[0]
        if segment_length < 2 or index + segment_length > len(data):
            break
        if marker in {
            0xC0, 0xC1, 0xC2, 0xC3,
            0xC5, 0xC6, 0xC7,
            0xC9, 0xCA, 0xCB,
            0xCD, 0xCE, 0xCF,
        }:
            if index + 7 > len(data):
                break
            height, width = struct.unpack(">HH", data[index + 3:index + 7])
            return width, height
        index += segment_length
    raise RuntimeError("Could not determine JPEG dimensions.")


def _webp_dimensions(data: bytes) -> tuple[int, int]:
    chunk_type = data[12:16]
    if chunk_type == b"VP8X" and len(data) >= 30:
        width = 1 + int.from_bytes(data[24:27], "little")
        height = 1 + int.from_bytes(data[27:30], "little")
        return width, height
    if chunk_type == b"VP8L" and len(data) >= 25:
        value = int.from_bytes(data[21:25], "little")
        width = (value & 0x3FFF) + 1
        height = ((value >> 14) & 0x3FFF) + 1
        return width, height
    if chunk_type == b"VP8 " and len(data) >= 30:
        width, height = struct.unpack("<HH", data[26:30])
        return width & 0x3FFF, height & 0x3FFF
    raise RuntimeError("Could not determine WebP dimensions.")


def _tiff_dimensions(data: bytes) -> tuple[int, int]:
    if len(data) < 8:
        raise RuntimeError("Invalid TIFF header.")
    byte_order = data[:2]
    if byte_order == b"II":
        endian = "<"
    elif byte_order == b"MM":
        endian = ">"
    else:
        raise RuntimeError("Invalid TIFF byte order.")
    magic = struct.unpack(f"{endian}H", data[2:4])[0]
    if magic != 42:
        raise RuntimeError("Invalid TIFF header.")
    ifd_offset = struct.unpack(f"{endian}I", data[4:8])[0]
    if ifd_offset + 2 > len(data):
        raise RuntimeError("Invalid TIFF IFD offset.")
    entry_count = struct.unpack(f"{endian}H", data[ifd_offset:ifd_offset + 2])[0]
    width = 0
    height = 0
    offset = ifd_offset + 2
    for _ in range(entry_count):
        if offset + 12 > len(data):
            break
        tag, value_type, count, value_or_offset = struct.unpack(f"{endian}HHII", data[offset:offset + 12])
        if count != 1:
            offset += 12
            continue
        if value_type == 3:
            value = value_or_offset & 0xFFFF
        elif value_type == 4:
            value = value_or_offset
        else:
            offset += 12
            continue
        if tag == 256:
            width = value
        elif tag == 257:
            height = value
        offset += 12
    if width > 0 and height > 0:
        return width, height
    raise RuntimeError("Could not determine TIFF dimensions.")


def _sha256_for_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _clean_text(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)
    return normalized.strip()


def _truncate_text(text: str, *, max_chars: int = _TEXT_BLOCK_CHAR_LIMIT) -> str:
    cleaned = _clean_text(text)
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 3].rstrip() + "..."


def main(argv: list[str] | None = None) -> int:
    return DocumentExecutorApp().run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
