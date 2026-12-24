from __future__ import annotations

import hashlib
import json
from io import BytesIO

import pytest
from docx import Document

import engineer_wiki_document as parser
from engineer_wiki_document.cli import main


def _docx_bytes() -> bytes:
    document = Document()
    document.add_heading("Startup Design", level=1)
    document.add_paragraph("The startup sequence waits for service readiness.")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Parameter"
    table.cell(0, 1).text = "Timeout is 500 ms"
    document.sections[0].header.paragraphs[0].text = "Engineering Specification"
    output = BytesIO()
    document.save(output)
    return output.getvalue()


def test_docx_extracts_paragraphs_tables_headers_and_stable_locators():
    raw = _docx_bytes()
    parsed = parser.parse_document_bytes(raw, "startup.docx")

    assert parsed["source"]["format"] == "docx"
    assert parsed["source"]["sha256"] == hashlib.sha256(raw).hexdigest()
    blocks = {item["locator"]: item for item in parsed["blocks"]}
    assert blocks["paragraph:1"]["text"] == "Startup Design"
    assert blocks["paragraph:1"]["heading_level"] == 1
    assert blocks["paragraph:2"]["text"].startswith("The startup sequence")
    assert blocks["table:1/row:1/cell:2"]["text"] == "Timeout is 500 ms"
    assert blocks["section:1/header/paragraph:1"]["text"] == "Engineering Specification"


def test_document_search_returns_original_block_locator():
    parsed = parser.parse_document_bytes(_docx_bytes(), "startup.docx")
    matches = parser.search_document(parsed, "500 ms")

    assert matches == [
        {
            "locator": "table:1/row:1/cell:2",
            "kind": "table_cell",
            "snippet": "Timeout is 500 ms",
        }
    ]


@pytest.mark.parametrize(
    "filename", ["legacy.doc", "startup.pdf", "legacy.DOC", "startup.PDF"]
)
def test_unsupported_document_extensions_are_rejected(filename):
    with pytest.raises(parser.DocumentParserError, match="暂不支持该文档格式"):
        parser.parse_document_bytes(b"sample", filename)


def test_docx_rejects_invalid_container():
    with pytest.raises(parser.DocumentParserError, match="DOCX"):
        parser.parse_document_bytes(b"not-a-docx", "bad.docx")


def test_parser_rejects_unsupported_formats_and_oversized_input():
    with pytest.raises(parser.DocumentParserError, match="不支持"):
        parser.parse_document_bytes(b"data", "readme.txt")
    with pytest.raises(parser.DocumentParserError, match="超过解析上限"):
        parser.parse_document_bytes(b"12345", "large.docx", max_bytes=4)


def test_parse_document_path_reads_local_file(tmp_path):
    path = tmp_path / "startup.docx"
    path.write_bytes(_docx_bytes())
    parsed = parser.parse_document_path(path)

    assert parsed["source"]["filename"] == "startup.docx"
    assert parsed["source"]["size"] == path.stat().st_size


def test_cli_parse_emits_json(capsys, tmp_path):
    path = tmp_path / "startup.docx"
    path.write_bytes(_docx_bytes())

    assert main(["parse", str(path)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["parser"] == parser.PARSER_NAME
    assert payload["source"]["filename"] == "startup.docx"


def test_cli_search_emits_locator(capsys, tmp_path):
    path = tmp_path / "startup.docx"
    path.write_bytes(_docx_bytes())

    assert main(["search", str(path), "500 ms"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["matches"][0]["locator"] == "table:1/row:1/cell:2"


def test_cli_reports_parse_errors_with_nonzero_exit(capsys, tmp_path):
    path = tmp_path / "legacy.doc"
    path.write_bytes(b"not-supported")

    assert main(["parse", str(path)]) == 2
    assert "暂不支持该文档格式" in capsys.readouterr().err


def test_rejects_spoofed_zip_header_bomb_and_invalid_limits():
    import struct
    import zipfile
    from io import BytesIO
    from engineer_wiki_document import DocumentParserError, parse_document_bytes

    buf = BytesIO()
    payload = b"\x00" * (2 * 1024 * 1024)  # 2 MiB of zeros compresses to ~2 KiB (>500:1)
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", payload)
    raw = bytearray(buf.getvalue())

    # Spoof uncompressed size fields in local + central headers from 2 MiB down to 100 bytes.
    orig_le = struct.pack("<I", len(payload))
    fake_le = struct.pack("<I", 100)
    patched = bytes(raw).replace(orig_le, fake_le)
    assert patched != bytes(raw)

    with pytest.raises(DocumentParserError):
        parse_document_bytes(patched, "bomb.docx")

    with pytest.raises(DocumentParserError, match="max_bytes"):
        parse_document_bytes(b"PK", "a.docx", max_bytes=0)

    with pytest.raises(DocumentParserError, match="max_blocks"):
        parse_document_bytes(b"PK", "a.docx", max_blocks=0)

