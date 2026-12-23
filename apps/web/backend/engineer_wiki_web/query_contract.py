from pathlib import PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class QueryCitation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page_id: str = Field(min_length=1, max_length=256)


class HostAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    outcome: Literal["PASS", "PARTIAL", "BLOCKED", "FAIL"]
    answer: str = Field(min_length=1, max_length=40000)
    citations: list[QueryCitation] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def check_citations(self):
        if not self.answer.strip():
            raise ValueError("答案不能为空")
        if self.outcome == "PASS" and not self.citations:
            raise ValueError("PASS 必须包含可核对的页面引用")
        if len({item.page_id for item in self.citations}) != len(self.citations):
            raise ValueError("引用不能重复")
        return self


class BoundQueryCitation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page_id: str


class QueryResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    outcome: Literal["PASS", "PARTIAL", "BLOCKED", "FAIL"]
    answer: str = Field(min_length=1, max_length=40000)
    citations: list[BoundQueryCitation] = Field(default_factory=list, max_length=100)
    snapshot_id: str = Field(pattern=r"^(?:sha256:)?[0-9a-f]{64}$")


def _normalize_page_path(identifier: str) -> str | None:
    value = identifier.strip().replace("\\", "/")
    if not value or value.startswith("/"):
        return None
    if len(value) >= 2 and value[0].isalpha() and value[1] == ":":
        return None
    while value.startswith("./"):
        value = value[2:]
    parts = value.split("/")
    if not value or any(part in {"", ".", ".."} for part in parts):
        return None
    return PurePosixPath(value).as_posix()


def _resolve_page(snapshot: dict, identifier: str) -> tuple[str | None, dict | None]:
    pages = snapshot["page_details"]
    page = pages.get(identifier)
    if page is not None:
        return identifier, page
    normalized = _normalize_page_path(identifier)
    if normalized is None:
        return None, None
    path_matches = []
    stem_matches = []
    basename_matches = []
    for page_id, candidate in pages.items():
        candidate_path = _normalize_page_path(str(candidate.get("path", "")))
        if candidate_path is None:
            continue
        if candidate_path == normalized:
            path_matches.append((page_id, candidate))
            continue
        candidate_path_obj = PurePosixPath(candidate_path)
        if candidate_path_obj.with_suffix("").as_posix() == normalized:
            stem_matches.append((page_id, candidate))
        if "/" not in normalized and (
            candidate_path_obj.name == normalized or candidate_path_obj.stem == normalized
        ):
            basename_matches.append((page_id, candidate))
    for matches in (path_matches, stem_matches, basename_matches):
        if matches:
            return matches[0] if len(matches) == 1 else (None, None)
    return None, None


def bind_answer(raw: dict, snapshot: dict) -> QueryResult:
    answer = HostAnswer.model_validate(raw)
    citations = []
    bound_page_ids = set()
    for citation in answer.citations:
        page_id, page = _resolve_page(snapshot, citation.page_id)
        if page is None or page_id is None:
            raise ValueError("引用的页面不在固定 Wiki 快照，或页面路径存在歧义")
        if page_id in bound_page_ids:
            raise ValueError("引用不能重复")
        bound_page_ids.add(page_id)
        citations.append(BoundQueryCitation(page_id=page_id))
    return QueryResult(
        outcome=answer.outcome,
        answer=answer.answer,
        citations=citations,
        snapshot_id=snapshot["snapshot_id"],
    )
