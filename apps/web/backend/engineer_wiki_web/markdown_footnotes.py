"""Shared Markdown footnote-definition scanning.

Every backend Evidence scanner must agree with `wiki-lint/scripts/validate.py`, which
masks fenced code blocks before reading footnotes. Illustrative footnotes inside
```` ``` ```` or ``~~~`` fences are documentation examples, never real Evidence.
"""
from __future__ import annotations

import re
from typing import Sequence

_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_DEFINITION_RE = re.compile(r"^\s{0,3}\[\^([^\]]+)\]:\s*(.*)$")


def fenced_line_mask(lines: Sequence[str]) -> list[bool]:
    """Return True for every line that belongs to a fenced code block (fences included)."""
    mask: list[bool] = []
    fence: tuple[str, int] | None = None
    for line in lines:
        match = _FENCE_RE.match(line)
        if fence is None:
            if match and not (match.group(1)[0] == "`" and "`" in line[match.end():]):
                fence = (match.group(1)[0], len(match.group(1)))
                mask.append(True)
            else:
                mask.append(False)
            continue
        mask.append(True)
        if (
            match
            and match.group(1)[0] == fence[0]
            and len(match.group(1)) >= fence[1]
            and not line[match.end():].strip()
        ):
            fence = None
    return mask


def footnote_definitions(lines: Sequence[str]) -> tuple[dict[str, str], set[int]]:
    """Collect footnote definitions (with indented continuations) outside code fences.

    Returns ``(definitions, definition_line_indexes)``.
    """
    mask = fenced_line_mask(lines)
    definitions: dict[str, str] = {}
    definition_lines: set[int] = set()
    current_id: str | None = None
    for index, line in enumerate(lines):
        if mask[index]:
            current_id = None
            continue
        definition = _DEFINITION_RE.match(line)
        if definition:
            current_id, body = definition.groups()
            definitions[current_id] = body
            definition_lines.add(index)
        elif current_id and (line.startswith("    ") or line.startswith("\t")):
            definitions[current_id] += " " + line.strip()
            definition_lines.add(index)
        else:
            current_id = None
    return definitions, definition_lines
