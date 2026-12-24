"""Offline, source-preserving parser for DOCX engineering documents.

The parser never modifies its input. It emits stable block locators that can be
bound to the SHA-256 of the original file by Ingest and DeepQuery.
"""

from __future__ import annotations

import hashlib
import zipfile
from io import BytesIO
from pathlib import Path
from typing import Any

PARSER_NAME = "engineer-wiki-document"
PARSER_VERSION = "1.0.0"
SUPPORTED_EXTENSIONS = frozenset({".docx"})
DEFAULT_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_BLOCKS = 100_000
MAX_DOCX_ENTRIES = 10_000
MAX_DOCX_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
MAX_DOCX_ENTRY_BYTES = 128 * 1024 * 1024
MAX_DOCX_COMPRESSION_RATIO = 500


class DocumentParserError(RuntimeError):
    """A document could not be parsed safely or completely."""


def _format_byte_limit(limit: int) -> str:
    if limit >= 1024 * 1024 and limit % (1024 * 1024) == 0:
        return f"{limit // (1024 * 1024)} MiB"
    if limit >= 1024:
        return f"{limit / 1024:.1f} KiB"
    return f"{limit} B"


def _check_input(data: bytes, filename: str, max_bytes: int, max_blocks: int = DEFAULT_MAX_BLOCKS) -> None:
    if max_bytes <= 0:
        raise DocumentParserError("max_bytes 必须为正整数")
    if max_blocks <= 0:
        raise DocumentParserError("max_blocks 必须为正整数")
    if not isinstance(data, bytes):
        raise DocumentParserError("文档输入必须是原始 bytes")
    if len(data) > max_bytes:
        raise DocumentParserError(
            f"文档超过解析上限 {_format_byte_limit(max_bytes)}"
        )
    suffix = Path(filename).suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        raise DocumentParserError(f"暂不支持该文档格式：{suffix or '(无扩展名)'}")
    if not data:
        raise DocumentParserError("文档为空")


_ALLOWED_ZIP_COMPRESSIONS = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})
_ZIP_STREAM_CHUNK_BYTES = 65_536


def _check_docx_container(data: bytes) -> None:
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_DOCX_ENTRIES:
                raise DocumentParserError("DOCX 内部条目数量超过安全上限")
            total_uncompressed = 0
            for entry in entries:
                if entry.is_dir():
                    continue
                if entry.compress_type not in _ALLOWED_ZIP_COMPRESSIONS:
                    raise DocumentParserError("DOCX 包含不受支持的 ZIP 压缩算法")
                if entry.file_size > MAX_DOCX_ENTRY_BYTES:
                    raise DocumentParserError("DOCX 内部单个资源超过安全上限")
                if entry.file_size and entry.compress_size == 0:
                    raise DocumentParserError("DOCX 包含异常压缩条目")
                if entry.compress_size and (
                    entry.file_size / entry.compress_size > MAX_DOCX_COMPRESSION_RATIO
                ):
                    raise DocumentParserError("DOCX 压缩比超过安全上限")

                # Stream-verify actual decompressed bytes so spoofed ZIP headers cannot
                # trigger unbounded decompression inside python-docx / zipfile.read().
                actual_entry_size = 0
                try:
                    with archive.open(entry, "r") as member:
                        while True:
                            chunk = member.read(_ZIP_STREAM_CHUNK_BYTES)
                            if not chunk:
                                break
                            actual_entry_size += len(chunk)
                            total_uncompressed += len(chunk)
                            if actual_entry_size > MAX_DOCX_ENTRY_BYTES:
                                raise DocumentParserError("DOCX 内部单个资源超过安全上限")
                            if total_uncompressed > MAX_DOCX_UNCOMPRESSED_BYTES:
                                raise DocumentParserError("DOCX 解压后总大小超过安全上限")
                            if entry.compress_size and (
                                actual_entry_size / entry.compress_size > MAX_DOCX_COMPRESSION_RATIO
                            ):
                                raise DocumentParserError("DOCX 压缩比超过安全上限")
                            if actual_entry_size > entry.file_size:
                                raise DocumentParserError("DOCX ZIP 条目声明大小与实际解压大小不一致")
                except (zipfile.BadZipFile, RuntimeError, ValueError, OSError) as error:
                    if isinstance(error, DocumentParserError):
                        raise
                    raise DocumentParserError("DOCX 压缩条目损坏或无法安全解压") from error

                if actual_entry_size != entry.file_size:
                    raise DocumentParserError("DOCX ZIP 条目声明大小与实际解压大小不一致")

            names = {entry.filename for entry in entries}
            if "[Content_Types].xml" not in names or "word/document.xml" not in names:
                raise DocumentParserError("DOCX 缺少必要的 Office Open XML 文件")
    except zipfile.BadZipFile as error:
        raise DocumentParserError("DOCX 文件不是有效的 ZIP/Office Open XML 容器") from error


def _append_block(
    blocks: list[dict[str, Any]],
    *,
    locator: str,
    kind: str,
    text: str,
    max_blocks: int,
    max_bytes: int | None = None,
    budget: list[int] | None = None,
    **metadata: Any,
) -> None:
    normalized = text.replace("\x00", "").strip()
    if not normalized:
        return
    if len(blocks) >= max_blocks:
        raise DocumentParserError(f"文档内容块数量超过安全上限 {max_blocks}")
    if max_bytes is not None and budget is not None:
        budget[0] += len(normalized.encode("utf-8"))
        if budget[0] > max_bytes:
            raise DocumentParserError("文档提取文本超过单文件解析上限")
    block: dict[str, Any] = {
        "locator": locator,
        "kind": kind,
        "text": normalized,
    }
    block.update({key: value for key, value in metadata.items() if value is not None})
    blocks.append(block)


def _extract_cell_text(cell: Any, *, depth: int = 0) -> str:
    """Extract paragraph text and bounded nested table text from a DOCX table cell."""
    parts = [paragraph.text for paragraph in cell.paragraphs if paragraph.text.strip()]
    if depth < 4:
        seen_nested: set[int] = set()
        for nested_table in getattr(cell, "tables", ()):
            for nested_row in nested_table.rows:
                row_parts: list[str] = []
                for nested_cell in nested_row.cells:
                    tc_id = id(nested_cell._tc)
                    if tc_id in seen_nested:
                        continue
                    seen_nested.add(tc_id)
                    nested_text = _extract_cell_text(nested_cell, depth=depth + 1)
                    if nested_text:
                        row_parts.append(nested_text)
                if row_parts:
                    parts.append(" | ".join(row_parts))
    return "\n".join(parts)


def _docx_blocks(data: bytes, max_blocks: int, *, max_bytes: int = DEFAULT_MAX_BYTES) -> list[dict[str, Any]]:
    _check_docx_container(data)
    try:
        from docx import Document
        from docx.oxml.table import CT_Tbl
        from docx.oxml.text.paragraph import CT_P
        from docx.table import Table
        from docx.text.paragraph import Paragraph
    except ImportError as error:
        raise DocumentParserError(
            "DOCX 解析依赖未安装，请安装 engineer-wiki-document（会自动安装 python-docx 和 lxml）"
        ) from error

    try:
        document = Document(BytesIO(data))
    except Exception as error:
        raise DocumentParserError("DOCX 正文结构无法解析") from error

    blocks: list[dict[str, Any]] = []
    budget = [0]
    paragraph_number = 0
    table_number = 0
    body = document._body

    for child in document.element.body.iterchildren():
        if isinstance(child, CT_P):
            paragraph_number += 1
            paragraph = Paragraph(child, body)
            text = paragraph.text
            style = getattr(paragraph.style, "name", None)
            heading_level = None
            if style:
                import re

                match = re.search(r"(?:heading|标题)\s*([1-9])", style, re.IGNORECASE)
                if match:
                    heading_level = int(match.group(1))
            _append_block(
                blocks,
                locator=f"paragraph:{paragraph_number}",
                kind="paragraph",
                text=text,
                max_blocks=max_blocks,
                max_bytes=max_bytes,
                budget=budget,
                style=style,
                heading_level=heading_level,
            )
        elif isinstance(child, CT_Tbl):
            table_number += 1
            table = Table(child, body)
            seen_tcs: set[int] = set()
            for row_number, row in enumerate(table.rows, start=1):
                for cell_number, cell in enumerate(row.cells, start=1):
                    # python-docx repeats the same underlying <w:tc> for horizontally
                    # or vertically merged cells; emit each merged cell once to avoid
                    # duplicate blocks and gridSpan text amplification.
                    tc_id = id(cell._tc)
                    if tc_id in seen_tcs:
                        continue
                    seen_tcs.add(tc_id)
                    cell_text = _extract_cell_text(cell)
                    _append_block(
                        blocks,
                        locator=f"table:{table_number}/row:{row_number}/cell:{cell_number}",
                        kind="table_cell",
                        text=cell_text,
                        max_blocks=max_blocks,
                        max_bytes=max_bytes,
                        budget=budget,
                        table=table_number,
                        row=row_number,
                        cell=cell_number,
                    )

    # Headers and footers are separate source regions; keep their locators explicit.
    for section_number, section in enumerate(document.sections, start=1):
        for region_name, region in (("header", section.header), ("footer", section.footer)):
            for paragraph_number, paragraph in enumerate(region.paragraphs, start=1):
                _append_block(
                    blocks,
                    locator=f"section:{section_number}/{region_name}/paragraph:{paragraph_number}",
                    kind=region_name,
                    text=paragraph.text,
                    max_blocks=max_blocks,
                    max_bytes=max_bytes,
                    budget=budget,
                    section=section_number,
                )
            for table_number, table in enumerate(region.tables, start=1):
                seen_tcs: set[int] = set()
                for row_number, row in enumerate(table.rows, start=1):
                    for cell_number, cell in enumerate(row.cells, start=1):
                        tc_id = id(cell._tc)
                        if tc_id in seen_tcs:
                            continue
                        seen_tcs.add(tc_id)
                        cell_text = _extract_cell_text(cell)
                        _append_block(
                            blocks,
                            locator=(
                                f"section:{section_number}/{region_name}/table:{table_number}"
                                f"/row:{row_number}/cell:{cell_number}"
                            ),
                            kind=f"{region_name}_table_cell",
                            text=cell_text,
                            max_blocks=max_blocks,
                            max_bytes=max_bytes,
                            budget=budget,
                            section=section_number,
                            table=table_number,
                            row=row_number,
                            cell=cell_number,
                        )
    return blocks


def parse_document_bytes(
    data: bytes,
    filename: str,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_blocks: int = DEFAULT_MAX_BLOCKS,
) -> dict[str, Any]:
    """Parse a supported document and preserve source-level block locators."""
    _check_input(data, filename, max_bytes, max_blocks)
    source_sha256 = hashlib.sha256(data).hexdigest()
    blocks = _docx_blocks(data, max_blocks, max_bytes=max_bytes)

    extracted_bytes = sum(len(block["text"].encode("utf-8")) for block in blocks)
    if extracted_bytes > max_bytes:
        raise DocumentParserError("文档提取文本超过单文件解析上限")
    return {
        "schema_version": 1,
        "parser": PARSER_NAME,
        "parser_version": PARSER_VERSION,
        "parser_backend": "python-docx",
        "source": {
            "filename": Path(filename).name,
            "format": "docx",
            "size": len(data),
            "sha256": source_sha256,
        },
        "block_count": len(blocks),
        "blocks": blocks,
    }


def parse_document_path(
    path: str | Path,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_blocks: int = DEFAULT_MAX_BLOCKS,
) -> dict[str, Any]:
    source = Path(path)
    try:
        info = source.stat()
        if not source.is_file():
            raise DocumentParserError("文档路径必须指向普通文件")
        if info.st_size > max_bytes:
            raise DocumentParserError(
                f"文档超过解析上限 {max_bytes // (1024 * 1024)} MiB"
            )
        data = source.read_bytes()
    except OSError as error:
        raise DocumentParserError(f"无法读取文档：{source.name}") from error
    return parse_document_bytes(
        data, source.name, max_bytes=max_bytes, max_blocks=max_blocks
    )


def search_document(
    parsed: dict[str, Any],
    query: str,
    *,
    max_results: int = 50,
) -> list[dict[str, Any]]:
    needle = query.strip().casefold()
    if not needle or len(needle) > 256 or "\x00" in needle:
        raise DocumentParserError("文档搜索词无效或超过 256 个字符")
    if not 1 <= max_results <= 500:
        raise DocumentParserError("文档搜索结果上限必须在 1 到 500 之间")
    blocks = parsed.get("blocks")
    if not isinstance(blocks, list):
        raise DocumentParserError("文档解析结果缺少 blocks")
    matches = []
    for block in blocks:
        text = block.get("text")
        if not isinstance(text, str) or needle not in text.casefold():
            continue
        position = text.casefold().find(needle)
        start = max(0, position - 180)
        end = min(len(text), position + len(query) + 220)
        matches.append(
            {
                "locator": block["locator"],
                "kind": block["kind"],
                "snippet": text[start:end],
            }
        )
        if len(matches) >= max_results:
            break
    return matches
