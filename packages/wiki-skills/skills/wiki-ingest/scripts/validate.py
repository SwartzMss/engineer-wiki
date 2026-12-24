#!/usr/bin/env python3
"""Deterministic, dependency-free structural validation for an Engineer Wiki."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import unicodedata
from pathlib import Path
from urllib.parse import unquote_to_bytes, urlsplit, quote_from_bytes

VERSION = "1.0"
ALLOWED_EVIDENCE_FIELDS = {"source", "revision", "locator", "kind", "file_sha256", "parser_version"}
GIT_REVISION_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
FILESYSTEM_REVISION_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class InventoryError(Exception):
    pass


class Validator:
    def __init__(self, wiki_root: Path, base_root: Path | None = None):
        self.root = wiki_root
        self.base_root = base_root
        self.findings: list[dict[str, str]] = []
        self.inventory: dict[str, tuple[Path, str]] = {}
        self.directories: set[str] = {"."}
        self.headings: dict[str, set[str]] = {}
        self.source_registry: dict[str, dict[str, str]] = {}
        self.report: dict[str, object] = {
            "validator_version": VERSION,
            "deterministic_status": "BLOCKED",
            "base_snapshot": None,
            "candidate_snapshot": None,
            "snapshot_stability": "not_checked",
            "base_snapshot_stability": "not_provided",
            "files_checked": 0,
            "markdown_files_checked": 0,
            "evidence_checked": 0,
            "evidence_content_status": "NOT_CHECKED",
            "findings": self.findings,
            "limitations": [
                "This tool validates Markdown structure, inline local links, local link reference definitions, Evidence syntax, source registry shape, and content snapshots.",
                "Link checks recognize common Markdown syntax; HTML href attributes and complex Markdown constructs are not parsed.",
                "It does not prove that a cited statement is semantically supported by its source.",
                "It does not reopen historical Raw revisions or validate DOCX block locators; those remain source-verification / AI Review tasks.",
                "A digest does not itself freeze a directory across separate review stages. Use an immutable candidate copy as required by docs/quality.md.",
            ],
        }

    def add(self, severity: str, code: str, path: str, message: str) -> None:
        self.findings.append({"severity": severity, "code": code, "path": path, "message": message})

    @staticmethod
    def _is_reparse_point(info: os.stat_result) -> bool:
        attrs = getattr(info, "st_file_attributes", 0)
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        return bool(attrs & reparse_flag)

    @classmethod
    def _is_link_or_reparse(cls, path: Path, info: os.stat_result | None = None) -> bool:
        try:
            info = info or path.lstat()
        except OSError as exc:
            raise InventoryError(f"无法检查路径 {path}: {exc}") from exc
        is_junction = getattr(os.path, "isjunction", None)
        return stat.S_ISLNK(info.st_mode) or cls._is_reparse_point(info) or bool(is_junction and is_junction(path))

    @staticmethod
    def _encode_relative_path(relative_path: str) -> str:
        if not relative_path or relative_path.startswith("/"):
            raise InventoryError(f"非法相对路径: {relative_path!r}")
        parts = relative_path.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            raise InventoryError(f"路径包含非法段: {relative_path!r}")
        try:
            raw = relative_path.encode("utf-8", errors="strict")
        except UnicodeEncodeError as exc:
            raise InventoryError(f"路径无法使用 UTF-8 表示: {relative_path!r}") from exc
        return quote_from_bytes(raw, safe="/-._~")

    @staticmethod
    def _file_sha256(path: Path) -> str:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(path), flags)
        except OSError as exc:
            raise InventoryError(f"无法打开文件 {path}: {exc}") from exc
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                raise InventoryError(f"不是普通文件: {path}")
            digest = hashlib.sha256()
            total = 0
            with os.fdopen(fd, "rb", closefd=False) as stream:
                while True:
                    chunk = stream.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                    total += len(chunk)
            after = os.fstat(fd)
            identity_before = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            identity_after = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
            if identity_before != identity_after or total != after.st_size:
                raise InventoryError(f"文件在读取期间发生变化: {path}")
            try:
                path_info = path.lstat()
            except OSError as exc:
                raise InventoryError(f"读取后无法检查文件 {path}: {exc}") from exc
            if stat.S_ISLNK(path_info.st_mode) or Validator._is_reparse_point(path_info):
                raise InventoryError(f"文件在检查期间变成符号链接或重解析点: {path}")
            identity_path = (path_info.st_dev, path_info.st_ino, path_info.st_size, path_info.st_mtime_ns)
            if identity_path != identity_after:
                raise InventoryError(f"文件路径在读取期间被替换: {path}")
            return digest.hexdigest()
        finally:
            os.close(fd)

    @classmethod
    def inventory_directory(cls, root: Path) -> tuple[dict[str, tuple[Path, str]], str, set[str]]:
        try:
            root_info = root.lstat()
        except OSError as exc:
            raise InventoryError(f"目录不存在或不可访问: {root}: {exc}") from exc
        if cls._is_link_or_reparse(root, root_info) or not stat.S_ISDIR(root_info.st_mode):
            raise InventoryError(f"Wiki 根目录必须是普通目录，不能是链接或重解析点: {root}")

        inventory: dict[str, tuple[Path, str]] = {}
        directories: set[str] = {"."}

        def visit(directory: Path, relative_parts: tuple[str, ...]) -> None:
            if relative_parts:
                try:
                    directory_info = directory.lstat()
                except OSError as exc:
                    raise InventoryError(f"无法检查目录 {directory}: {exc}") from exc
                if cls._is_link_or_reparse(directory, directory_info) or not stat.S_ISDIR(directory_info.st_mode):
                    raise InventoryError(f"目录在枚举期间变成链接、重解析点或非目录: {'/'.join(relative_parts)}")
            try:
                with os.scandir(directory) as iterator:
                    entries = sorted(list(iterator), key=lambda item: item.name)
            except OSError as exc:
                raise InventoryError(f"无法完整枚举目录 {directory}: {exc}") from exc
            for entry in entries:
                path = Path(entry.path)
                relative = "/".join((*relative_parts, entry.name))
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise InventoryError(f"无法检查文件系统条目 {relative}: {exc}") from exc
                if cls._is_link_or_reparse(path, info):
                    raise InventoryError(f"不允许符号链接、junction 或重解析点: {relative}")
                # Exclude real Git metadata only; a symlink or special entry named .git is rejected above.
                if entry.name == ".git":
                    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                        raise InventoryError(f".git 元数据必须是普通文件或目录: {relative}")
                    continue
                if stat.S_ISDIR(info.st_mode):
                    directories.add(relative)
                    visit(path, (*relative_parts, entry.name))
                elif stat.S_ISREG(info.st_mode):
                    cls._encode_relative_path(relative)
                    digest = cls._file_sha256(path)
                    if relative in inventory:
                        raise InventoryError(f"重复的相对路径: {relative}")
                    inventory[relative] = (path, digest)
                else:
                    raise InventoryError(f"不支持的特殊文件: {relative}")

        visit(root, ())
        records = []
        for relative, (_, digest) in inventory.items():
            encoded = cls._encode_relative_path(relative)
            records.append((encoded.encode("utf-8"), f"{encoded}\t{digest}\n".encode("utf-8")))
        records.sort(key=lambda item: item[0])
        payload = b"".join(record for _, record in records)
        snapshot = "sha256:" + hashlib.sha256(payload).hexdigest()
        return inventory, snapshot, directories

    @staticmethod
    def _strip_yaml_comment(value: str) -> str:
        quote = None
        for index, char in enumerate(value):
            if quote:
                if char == quote and (index == 0 or value[index - 1] != "\\"):
                    quote = None
            elif char in {"'", '"'}:
                quote = char
            elif char == "#" and (index == 0 or value[index - 1].isspace()):
                return value[:index].rstrip()
        return value.rstrip()

    @classmethod
    def _yaml_scalar(cls, raw: str, line_number: int) -> str:
        value = cls._strip_yaml_comment(raw.strip())
        if not value:
            return ""
        if value.startswith('"'):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError(f"sources.yaml 第 {line_number} 行双引号字符串无效") from exc
            if not isinstance(parsed, str):
                raise ValueError(f"sources.yaml 第 {line_number} 行必须是字符串")
            return parsed
        if value.startswith("'"):
            if len(value) < 2 or not value.endswith("'"):
                raise ValueError(f"sources.yaml 第 {line_number} 行单引号字符串未闭合")
            return value[1:-1].replace("''", "'")
        if value.startswith(("&", "*", "!", "{", "[", "|", ">")):
            raise ValueError(f"sources.yaml 第 {line_number} 行使用了不支持的 YAML 高级语法；请使用简单标量")
        return value

    @classmethod
    def parse_sources_yaml(cls, content: str) -> dict[str, dict[str, str]]:
        schema_seen = False
        sources_seen = False
        sources: list[dict[str, str]] = []
        current: dict[str, str] | None = None
        allowed = {"id", "adapter", "location", "revision"}
        for number, original in enumerate(content.splitlines(), 1):
            if "\t" in original:
                raise ValueError(f"sources.yaml 第 {number} 行不允许使用 TAB 缩进")
            stripped = cls._strip_yaml_comment(original.strip())
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(original) - len(original.lstrip(" "))
            if indent == 0:
                if stripped in {"sources:", "sources: []"}:
                    if sources_seen:
                        raise ValueError("sources.yaml 重复定义 sources")
                    sources_seen = True
                    continue
                match = re.fullmatch(r"schema_version\s*:\s*(\d+)\s*", stripped)
                if match:
                    if schema_seen or match.group(1) != "1":
                        raise ValueError(f"sources.yaml 第 {number} 行 schema_version 重复或不支持")
                    schema_seen = True
                    continue
                raise ValueError(f"sources.yaml 第 {number} 行包含不支持的顶层字段")
            if indent == 2 and stripped.startswith("- "):
                if not sources_seen:
                    raise ValueError(f"sources.yaml 第 {number} 行在 sources: 之前出现条目")
                current = {}
                sources.append(current)
                field_text = stripped[2:]
                match = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*)", field_text)
                if not match:
                    raise ValueError(f"sources.yaml 第 {number} 行列表项必须以 key: value 开始")
                key, raw = match.groups()
                if key not in allowed:
                    raise ValueError(f"sources.yaml 第 {number} 行存在未知字段 {key}")
                current[key] = cls._yaml_scalar(raw, number)
                continue
            if indent == 4 and current is not None:
                match = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*)", stripped)
                if not match:
                    raise ValueError(f"sources.yaml 第 {number} 行不是有效的来源字段")
                key, raw = match.groups()
                if key not in allowed:
                    raise ValueError(f"sources.yaml 第 {number} 行存在未知字段 {key}")
                if key in current:
                    raise ValueError(f"sources.yaml 第 {number} 行字段 {key} 重复")
                current[key] = cls._yaml_scalar(raw, number)
                continue
            raise ValueError(f"sources.yaml 第 {number} 行缩进或结构不符合最小格式")
        if not schema_seen or not sources_seen:
            raise ValueError("sources.yaml 必须包含 schema_version: 1 和 sources:")
        result: dict[str, dict[str, str]] = {}
        for index, source in enumerate(sources, 1):
            missing = allowed - source.keys()
            if missing:
                raise ValueError(f"sources.yaml 第 {index} 个来源缺少字段: {', '.join(sorted(missing))}")
            source_id = source["id"]
            if not SOURCE_ID_RE.fullmatch(source_id):
                raise ValueError(f"sources.yaml 来源 ID 格式无效: {source_id!r}")
            if source_id in result:
                raise ValueError(f"sources.yaml 来源 ID 重复: {source_id}")
            adapter = source["adapter"]
            if adapter not in {"git", "filesystem"}:
                raise ValueError(f"来源 {source_id} 使用不支持的 Adapter: {adapter}")
            if not source["location"]:
                raise ValueError(f"来源 {source_id} 的 location 不能为空")
            revision = source["revision"]
            if adapter == "git" and not GIT_REVISION_RE.fullmatch(revision):
                raise ValueError(f"Git 来源 {source_id} 的 revision 必须是完整 40/64 位小写 Commit SHA")
            if adapter == "filesystem" and not FILESYSTEM_REVISION_RE.fullmatch(revision):
                raise ValueError(f"Filesystem 来源 {source_id} 的 revision 必须是 sha256:<64 位小写 SHA-256>")
            result[source_id] = source
        return result

    @staticmethod
    def _mask_fenced_code(text: str) -> str:
        output = []
        fence_char = None
        fence_size = 0
        for line in text.splitlines(keepends=True):
            match = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
            if fence_char is None and match:
                fence_char = match.group(1)[0]
                fence_size = len(match.group(1))
                output.append("\n" if line.endswith("\n") else "")
                continue
            if fence_char is not None:
                if match and match.group(1)[0] == fence_char and len(match.group(1)) >= fence_size:
                    fence_char = None
                    fence_size = 0
                output.append("\n" if line.endswith("\n") else "")
                continue
            output.append(line)
        if fence_char is not None:
            raise ValueError("Markdown fenced code block 未闭合")
        return "".join(output)

    @staticmethod
    def _remove_inline_code(text: str) -> str:
        return re.sub(r"(?<!`)`+[^`\n]*?`+(?!`)", "", text)

    @staticmethod
    def _slugify(heading: str) -> str:
        heading = re.sub(r"!??\[([^\]]+)\]\([^)]*\)", r"\1", heading)
        heading = re.sub(r"<[^>]+>", "", heading)
        heading = re.sub(r"[`*_~]", "", heading).strip().lower()
        heading = re.sub(r"\s+", "-", heading)
        return "".join(char for char in heading if char in "-_" or not unicodedata.category(char).startswith(("P", "S")))

    @classmethod
    def _anchors_for_markdown(cls, text: str) -> set[str]:
        anchors: set[str] = set()
        duplicate_counts: dict[str, int] = {}
        for line in text.splitlines():
            heading = re.match(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", line)
            if heading:
                slug = cls._slugify(heading.group(1))
                count = duplicate_counts.get(slug, 0)
                duplicate_counts[slug] = count + 1
                anchors.add(slug if count == 0 else f"{slug}-{count}")
            for attr in re.finditer(r"\b(?:id|name)\s*=\s*(['\"])(.*?)\1", line, re.IGNORECASE):
                anchors.add(attr.group(2))
        return anchors

    @staticmethod
    def _decode_url_component(value: str) -> str:
        try:
            return unquote_to_bytes(value).decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise ValueError("链接路径或锚点不是有效 UTF-8") from exc

    def _check_markdown_links(self, relative: str, text: str, all_files: set[str], directories: set[str]) -> None:
        try:
            clean = self._remove_inline_code(self._mask_fenced_code(text))
        except ValueError:
            return
        inline_link = re.compile(r"!?\[[^\]]*\]\((?:<([^>]+)>|([^\s)]+))(?:\s+(?:\"[^\"]*\"|'[^']*'))?\)")
        reference_definition = re.compile(
            r"^ {0,3}\[(?!\^)[^\[\]\r\n]+\]:[ \t]*(?:\r?\n[ \t]*)?"
            r"(?:<([^<>\r\n]*)>|([^\s<>]+))"
            r"(?:[ \t]+(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|\([^()\r\n]*\)))?[ \t]*\r?$",
            re.MULTILINE,
        )
        destinations = [angle or bare for angle, bare in inline_link.findall(clean)]
        destinations.extend(angle or bare for angle, bare in reference_definition.findall(clean))
        for destination in destinations:
            if not destination:
                continue
            try:
                parsed = urlsplit(destination)
                if parsed.scheme and re.fullmatch(r"[A-Za-z]", parsed.scheme) and destination[1:3] in {":/", ":\\"}:
                    raise ValueError("内部链接不能使用 Windows 绝对路径")
                if parsed.scheme or parsed.netloc or destination.startswith("//"):
                    continue
                decoded_path = self._decode_url_component(parsed.path)
                fragment = self._decode_url_component(parsed.fragment) if parsed.fragment else ""
                if decoded_path.startswith("/") or "\\" in decoded_path:
                    raise ValueError("内部链接不能使用绝对路径或反斜杠路径")
                if not decoded_path:
                    normalized = relative
                else:
                    parent = relative.rsplit("/", 1)[0] if "/" in relative else ""
                    combined = "/".join(part for part in (parent, decoded_path) if part)
                    normalized = os.path.normpath(combined).replace(os.sep, "/") if combined else relative
                if normalized == ".":
                    normalized = relative
                if normalized == ".." or normalized.startswith("../"):
                    raise ValueError("内部链接越出了 Wiki 根目录")
                normalized = normalized.removeprefix("./")
                if normalized not in all_files and normalized not in directories:
                    self.add("error", "BROKEN_LINK", relative, f"内部链接目标不存在: {destination}")
                    continue
                if fragment and normalized in all_files and normalized.lower().endswith(".md"):
                    anchors = self.headings.get(normalized)
                    if anchors is None:
                        target_text = self._read_markdown(normalized, all_files)
                        anchors = self._anchors_for_markdown(self._remove_inline_code(self._mask_fenced_code(target_text)))
                        self.headings[normalized] = anchors
                    if fragment not in anchors:
                        self.add("error", "BROKEN_ANCHOR", relative, f"Markdown 锚点不存在: {destination}")
            except ValueError as exc:
                self.add("error", "INVALID_LINK", relative, f"无效内部链接 {destination}: {exc}")

    def _read_markdown(self, relative: str, all_files: set[str]) -> str:
        path, expected_digest = self.inventory[relative]
        try:
            raw = path.read_bytes()
            text = raw.decode("utf-8", errors="strict")
        except (OSError, UnicodeDecodeError) as exc:
            self.add("error", "MARKDOWN_UNREADABLE", relative, f"Markdown 无法按 UTF-8 读取: {exc}")
            return ""
        if hashlib.sha256(raw).hexdigest() != expected_digest:
            self.add("error", "FILE_CHANGED_DURING_VALIDATION", relative, "Markdown 在清单计算后发生变化")
        return text

    def _check_footnotes_and_evidence(self, relative: str, text: str) -> None:
        try:
            clean = self._remove_inline_code(self._mask_fenced_code(text))
        except ValueError:
            return
        lines = clean.splitlines()
        definitions: dict[str, tuple[int, str]] = {}
        references: list[tuple[int, str]] = []
        current_id: str | None = None
        for number, line in enumerate(lines, 1):
            definition = re.match(r"^\s{0,3}\[\^([^\]]+)\]:\s*(.*)$", line)
            if definition:
                footnote_id, body = definition.groups()
                if footnote_id in definitions:
                    self.add("error", "DUPLICATE_FOOTNOTE", relative, f"脚注 ID 重复: {footnote_id}（第 {number} 行）")
                else:
                    definitions[footnote_id] = (number, body)
                current_id = footnote_id
                continue
            if current_id and (line.startswith("    ") or line.startswith("\t")):
                old_line, old_body = definitions[current_id]
                definitions[current_id] = (old_line, old_body + " " + line.strip())
                continue
            current_id = None
            for reference in re.finditer(r"\[\^([^\]]+)\]", line):
                references.append((number, reference.group(1)))
        for number, footnote_id in references:
            if footnote_id not in definitions:
                self.add("error", "MISSING_FOOTNOTE", relative, f"第 {number} 行引用了未定义脚注: {footnote_id}")
        for footnote_id, (number, body) in definitions.items():
            if not re.search(r"\b(?:source|revision|locator)\s*=", body):
                continue
            self.report["evidence_checked"] = int(self.report["evidence_checked"]) + 1
            self._validate_evidence(relative, number, body)

    def _validate_evidence(self, relative: str, line_number: int, body: str) -> None:
        fields: dict[str, str] = {}
        for part in body.split(";"):
            if not part.strip():
                continue
            match = re.fullmatch(r"\s*([a-z_][a-z_0-9]*)\s*=\s*(.*?)\s*", part)
            if not match:
                self.add("error", "INVALID_EVIDENCE_FIELD", relative, f"第 {line_number} 行 Evidence 字段格式无效: {part.strip()!r}")
                return
            key, value = match.groups()
            if key not in ALLOWED_EVIDENCE_FIELDS:
                self.add("error", "UNKNOWN_EVIDENCE_FIELD", relative, f"第 {line_number} 行 Evidence 存在未知字段: {key}")
                return
            if key in fields:
                self.add("error", "DUPLICATE_EVIDENCE_FIELD", relative, f"第 {line_number} 行 Evidence 字段重复: {key}")
                return
            if not value:
                self.add("error", "EMPTY_EVIDENCE_FIELD", relative, f"第 {line_number} 行 Evidence 字段不能为空: {key}")
                return
            fields[key] = value
        missing = {"source", "revision", "locator"} - fields.keys()
        if missing:
            self.add("error", "MISSING_EVIDENCE_FIELD", relative, f"第 {line_number} 行 Evidence 缺少字段: {', '.join(sorted(missing))}")
            return
        source = fields["source"]
        revision = fields["revision"]
        locator = fields["locator"]
        source_info = self.source_registry.get(source)
        if self.source_registry and not source_info and SOURCE_ID_RE.fullmatch(source) and "/" not in source:
            self.add("warning", "SOURCE_NOT_REGISTERED", relative, f"第 {line_number} 行 Evidence Source 未在 sources.yaml 登记；若它是单文件稳定路径，请确认其身份: {source}")
        if fields.get("kind") and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", fields["kind"]):
            self.add("error", "INVALID_EVIDENCE_KIND", relative, f"第 {line_number} 行 Evidence kind 必须是单个短 token")
            return
        if "file_sha256" in fields and not HEX_SHA256_RE.fullmatch(fields["file_sha256"]):
            self.add("error", "INVALID_DOCX_FILE_SHA256", relative, f"第 {line_number} 行 file_sha256 必须是 64 位小写 SHA-256")
            return
        if source_info:
            adapter = source_info["adapter"]
            if adapter == "git" and not GIT_REVISION_RE.fullmatch(revision):
                self.add("error", "INVALID_REVISION", relative, f"第 {line_number} 行 Git Evidence 必须使用完整 40/64 位小写 Commit SHA")
                return
            if adapter == "filesystem" and not FILESYSTEM_REVISION_RE.fullmatch(revision):
                self.add("error", "INVALID_REVISION", relative, f"第 {line_number} 行 Filesystem Evidence 必须使用 sha256:<64 位小写 SHA-256>")
                return
        elif not (GIT_REVISION_RE.fullmatch(revision) or FILESYSTEM_REVISION_RE.fullmatch(revision)):
            self.add("error", "INVALID_REVISION", relative, f"第 {line_number} 行 Evidence Revision 格式无效")
            return
        if locator.startswith("git.line_range("):
            expected_adapter = "git"
            match = re.fullmatch(r"git\.line_range\((.+)#L([1-9][0-9]*)(?:-L([1-9][0-9]*))?\)", locator)
        elif locator.startswith("filesystem.line_range("):
            expected_adapter = "filesystem"
            match = re.fullmatch(r"filesystem\.line_range\((.+)#L([1-9][0-9]*)(?:-L([1-9][0-9]*))?\)", locator)
        elif locator.startswith("document.block("):
            expected_adapter = None
            match = re.fullmatch(r"document\.block\((.+)#(paragraph:[1-9][0-9]*|table:[1-9][0-9]*/row:[1-9][0-9]*/cell:[1-9][0-9]*|section:[1-9][0-9]*/(?:header|footer)/(?:paragraph:[1-9][0-9]*|table:[1-9][0-9]*/row:[1-9][0-9]*/cell:[1-9][0-9]*))\)", locator)
            if "file_sha256" not in fields or "parser_version" not in fields:
                self.add("error", "DOCX_EVIDENCE_METADATA_MISSING", relative, f"第 {line_number} 行 DOCX Evidence 必须包含 file_sha256 和 parser_version")
                return
        else:
            self.add("error", "INVALID_LOCATOR", relative, f"第 {line_number} 行 Locator 类型不受支持: {locator}")
            return
        if not match:
            self.add("error", "INVALID_LOCATOR", relative, f"第 {line_number} 行 Locator 格式无效: {locator}")
            return
        if expected_adapter and source_info and source_info["adapter"] != expected_adapter:
            self.add("error", "LOCATOR_ADAPTER_MISMATCH", relative, f"第 {line_number} 行 Locator 类型与 Source Adapter 不一致")
            return
        encoded_path = match.group(1)
        try:
            decoded = self._decode_url_component(encoded_path)
            if not decoded or decoded.startswith("/") or "\\" in decoded or "\x00" in decoded:
                raise ValueError("Locator 路径必须是非空 POSIX 相对路径")
            if any(part in {"", ".", ".."} for part in decoded.split("/")):
                raise ValueError("Locator 路径不能包含空段、. 或 ..")
            canonical = quote_from_bytes(decoded.encode("utf-8"), safe="/-._~")
            if canonical != encoded_path:
                raise ValueError("Locator 路径必须使用规范百分号编码（大写 %HH）")
        except (ValueError, UnicodeEncodeError) as exc:
            self.add("error", "INVALID_LOCATOR_PATH", relative, f"第 {line_number} 行 Locator 路径无效: {exc}")
            return
        if expected_adapter in {"git", "filesystem"} and len(match.groups()) >= 3:
            start = int(match.group(2))
            end = int(match.group(3)) if match.group(3) is not None else start
            if start > end:
                self.add("error", "INVALID_LOCATOR_RANGE", relative, f"第 {line_number} 行 Locator 起始行大于结束行")
                return
        # Syntax is deterministic; opening historical Raw content is deliberately a separate check.
        self.report["evidence_content_unverified"] = int(self.report.get("evidence_content_unverified", 0)) + 1

    def _load_source_registry(self) -> None:
        entry = self.inventory.get("sources.yaml")
        if not entry:
            return
        path, expected_digest = entry
        try:
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != expected_digest:
                raise InventoryError("sources.yaml 在清单计算后发生变化")
            content = raw.decode("utf-8", errors="strict")
            self.source_registry = self.parse_sources_yaml(content)
        except (OSError, UnicodeDecodeError, ValueError, InventoryError) as exc:
            self.add("error", "INVALID_SOURCES_YAML", "sources.yaml", str(exc))

    def run(self) -> dict[str, object]:
        try:
            self.inventory, candidate_snapshot, self.directories = self.inventory_directory(self.root)
            self.report["candidate_snapshot"] = candidate_snapshot
            self.report["files_checked"] = len(self.inventory)
            if self.base_root is not None:
                _, base_snapshot, _ = self.inventory_directory(self.base_root)
                self.report["base_snapshot"] = base_snapshot
                self.report["base_snapshot_stability"] = "not_checked"
        except InventoryError as exc:
            self.add("error", "SNAPSHOT_BLOCKED", ".", str(exc))
            self.report["snapshot_stability"] = "not_verified"
            if self.base_root is not None:
                self.report["base_snapshot_stability"] = "not_verified"
            self.report["deterministic_status"] = "BLOCKED"
            return self.report

        self._load_source_registry()
        all_files = set(self.inventory)
        markdown_files = sorted(path for path in all_files if path.lower().endswith(".md"))
        self.report["markdown_files_checked"] = len(markdown_files)
        markdown_texts: dict[str, str] = {}
        for relative in markdown_files:
            text = self._read_markdown(relative, all_files)
            markdown_texts[relative] = text
            if not text.strip():
                self.add("warning", "EMPTY_MARKDOWN", relative, "Markdown 文件为空或只有空白字符")
            try:
                clean = self._remove_inline_code(self._mask_fenced_code(text))
                self.headings[relative] = self._anchors_for_markdown(clean)
            except ValueError as exc:
                self.add("error", "INVALID_MARKDOWN_FENCE", relative, str(exc))
                self.headings[relative] = set()

        for relative, text in markdown_texts.items():
            self._check_markdown_links(relative, text, all_files, self.directories)
            self._check_footnotes_and_evidence(relative, text)

        try:
            _, final_snapshot, _ = self.inventory_directory(self.root)
            if final_snapshot != candidate_snapshot:
                self.add("error", "CANDIDATE_CHANGED_DURING_CHECK", ".", "候选 Wiki 在检查期间发生变化；本次检查结果无效")
                self.report["snapshot_stability"] = "changed_during_check"
            else:
                self.report["snapshot_stability"] = "unchanged_during_check"
        except InventoryError as exc:
            self.add("error", "CANDIDATE_CHANGED_DURING_CHECK", ".", f"检查结束时无法重新计算候选摘要: {exc}")
            self.report["snapshot_stability"] = "not_verified"

        if self.base_root is not None:
            try:
                _, final_base_snapshot, _ = self.inventory_directory(self.base_root)
                if final_base_snapshot != self.report["base_snapshot"]:
                    self.add("error", "BASE_CHANGED_DURING_CHECK", ".", "基线 Wiki 在检查期间发生变化；本次检查结果无效")
                    self.report["base_snapshot_stability"] = "changed_during_check"
                else:
                    self.report["base_snapshot_stability"] = "unchanged_during_check"
            except InventoryError as exc:
                self.add("error", "BASE_CHANGED_DURING_CHECK", ".", f"检查结束时无法重新计算基线摘要: {exc}")
                self.report["base_snapshot_stability"] = "not_verified"

        errors = sum(1 for item in self.findings if item["severity"] == "error")
        blocked = any(item["code"] in {"SNAPSHOT_BLOCKED", "CANDIDATE_CHANGED_DURING_CHECK", "BASE_CHANGED_DURING_CHECK"} for item in self.findings)
        self.report["deterministic_status"] = "BLOCKED" if blocked else ("ISSUES" if errors else "PASS")
        self.report["summary"] = {
            "errors": errors,
            "warnings": sum(1 for item in self.findings if item["severity"] == "warning"),
            "evidence_checked": self.report["evidence_checked"],
            "evidence_content_unverified": self.report.get("evidence_content_unverified", 0),
        }
        return self.report


def main(argv: list[str] | None = None) -> int:
    # Keep Chinese diagnostics and JSON output portable on Windows redirected consoles.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Validate an Engineer Wiki deterministically (no third-party dependencies).")
    parser.add_argument("wiki_root", type=Path, help="候选 Wiki 根目录")
    parser.add_argument("--base", type=Path, help="可选：变更前基线 Wiki 根目录，用于计算 base_snapshot")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = parser.parse_args(argv)
    validator = Validator(args.wiki_root, args.base)
    report = validator.run()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"Deterministic validation: {report['deterministic_status']}")
        print(f"Candidate snapshot: {report['candidate_snapshot'] or 'UNVERIFIED'}")
        print(f"Base snapshot: {report['base_snapshot'] or 'NOT_PROVIDED'}")
        print(f"Snapshot stability: {report['snapshot_stability']}")
        print(f"Files: {report['files_checked']}  Markdown: {report['markdown_files_checked']}  Evidence: {report['evidence_checked']}")
        for finding in report["findings"]:
            print(f"[{finding['severity'].upper()}] {finding['code']} {finding['path']}: {finding['message']}")
        for limitation in report["limitations"]:
            print(f"[LIMITATION] {limitation}")
    if report["deterministic_status"] == "BLOCKED":
        return 2
    if report["deterministic_status"] == "ISSUES":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
