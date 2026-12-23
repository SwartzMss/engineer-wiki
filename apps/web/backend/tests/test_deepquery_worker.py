from __future__ import annotations

import hashlib
import json
from io import BytesIO

import pytest
from docx import Document
from pydantic import ValidationError

from engineer_wiki_web.deepquery_worker import (
    DeepQueryAnswer,
    DeepQueryWorker,
    make_deepquery_prompt,
    verify_deepquery_citations,
)
from engineer_wiki_web.models import KnowledgeBase
from engineer_wiki_web.authorization import AuthorizationStore, Principal
from engineer_wiki_web.local_auth import LocalAuthStore
from engineer_wiki_web.reader import load_snapshot_data
from engineer_wiki_web.deepquery_snapshot import (
    build_raw_catalog,
    materialize_raw_file,
)
from engineer_wiki_web.deepquery_view import (
    prepare_deepquery_view,
    set_tree_readonly,
    set_tree_writable,
    write_deepquery_manifest,
)
from engineer_wiki_web.run_models import DeepQueryRunCreateRequest
from engineer_wiki_web.run_store import RunNotFound, RunStateConflict, RunStore
from engineer_wiki_web.settings import Settings


def _setup(tmp_path):
    kb = KnowledgeBase(
        knowledge_base_id="demo",
        display_name="Demo",
        path="knowledge/wiki",
        raw_sources=[{
            "id": "source-code",
            "adapter": "filesystem",
            "location": "source-code",
        }],
    )
    wiki = tmp_path / kb.path
    wiki.mkdir(parents=True)
    (wiki / "index.md").write_text("# Overview\n\nStartup flow is documented.", encoding="utf-8")
    source = tmp_path / "source-code"
    source.mkdir()
    (source / "startup.c").write_text("int main(void) {\n  return 0;\n}\n", encoding="utf-8")
    config = tmp_path / "config.yaml"
    config.write_text(json.dumps({
        "schema_version": 1,
        "workspace_root": ".",
        "knowledge_bases": [kb.model_dump(mode="json")],
    }), encoding="utf-8")
    store = RunStore.for_workspace(tmp_path)
    auth = LocalAuthStore(store)
    admin_user = auth.create_initial_admin("wiki.admin", "correct horse battery staple")
    admin = Principal.from_user(admin_user)
    user = auth.create_user(
        "wiki.worker",
        "worker account password",
        actor_principal_id=admin.principal_id,
        reason="Automated worker test account",
    )
    principal = Principal.from_user(user)
    acl = AuthorizationStore(store)
    acl.grant_role(admin, user["user_id"], kb.knowledge_base_id, "reader", "DeepQuery worker test")
    acl.grant_raw_read(
        admin, user["user_id"], kb.knowledge_base_id, "source-code",
        "DeepQuery worker test Raw access",
    )
    store.test_principal_id = principal.principal_id
    store.test_admin_principal_id = admin.principal_id
    settings = Settings(
        workspace_root=tmp_path.resolve(),
        config_path=config,
        config_display_path="config.yaml",
    )
    return kb, store, settings


def _enqueue(store, kb, root, key="deepquery-001", parent_run_id=None, question="分析启动流程"):
    snapshot = load_snapshot_data(kb, root, use_cache=False)
    request = DeepQueryRunCreateRequest.model_validate({
        "contract_version": "1",
        "idempotency_key": key,
        "knowledge_base_id": kb.knowledge_base_id,
        "operation": "deepquery",
        "input": {"question": question, "snapshot_id": snapshot["snapshot_id"],
                  **({"parent_run_id": parent_run_id} if parent_run_id else {})},
    })
    config_snapshot = kb.model_dump(mode="json")
    config_snapshot["_authorization"] = {
        "principal_id": store.test_principal_id,
        "raw_source_ids": sorted(source.id for source in kb.raw_sources),
    }
    return store.create_deepquery_run(
        request, config_snapshot, owner_id=store.test_principal_id
    )[0]


class Host:
    def __init__(self, action=None):
        self.action = action
        self.workspace = None
        self.prompt = None
        self.initial_prompt = None
        self.manifest = None
        self.calls = 0
        self.session_id = "deepquery-test-session"

    def execute(self, workspace, prompt, checkpoint, expected_session=None):
        self.workspace = workspace
        self.prompt = prompt
        self.calls += 1
        if self.calls == 1:
            self.initial_prompt = prompt
        assert (workspace / "wiki/index.md").read_text(encoding="utf-8").endswith(
            "Startup flow is documented."
        )
        manifest_path = workspace / "raw/deepquery-manifest.json"
        current_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        source = current_manifest["sources"][0]
        assert "location" not in source
        assert (workspace / "raw" / source["catalog_path"]).is_file()
        if self.calls == 1:
            assert "wiki-deepquery" in prompt
            assert "完整路径索引" in prompt
        elif self.calls == 2:
            assert "只读文本搜索" in prompt
        assert not (workspace / "raw-snapshot").exists()
        assert not (workspace / "raw-catalog").exists()
        assert str(workspace).find("source-code") == -1

        if self.calls == 1:
            assert not (workspace / "raw/sources/source-code/startup.c").exists()
            if self.action:
                self.action()
            checkpoint()
            return {
                "status": "search",
                "searches": [{
                    "source_id": "source-code", "query": "main",
                    "path_prefix": "startup.c", "max_results": 10,
                }],
            }, self.session_id

        assert expected_session == self.session_id
        if self.calls == 2:
            assert not (workspace / "raw/sources/source-code/startup.c").exists()
            assert "startup.c" in prompt
            assert '"line":1' in prompt
            checkpoint()
            return {
                "status": "need_files",
                "files": [{"source_id": "source-code", "path": "startup.c"}],
                "reason": "读取启动入口",
            }, self.session_id

        assert self.calls == 3
        assert (workspace / "raw/sources/source-code/startup.c").is_file()
        assert "按需物化以下文件" in prompt
        self.manifest = current_manifest
        if self.action:
            self.action()
        checkpoint()
        source = self.manifest["sources"][0]
        return {
            "outcome": "PASS",
            "answer": "启动入口位于 startup.c。",
            "citations": [{
                "source_id": source["id"],
                "revision": source["revision"],
                "path": "startup.c",
                "line_start": 1,
                "line_end": 3,
            }],
        }, self.session_id


def _worker(tmp_path, store, settings, host):
    return DeepQueryWorker(
        tmp_path, store, host, "deepquery-test-worker", settings=settings,
    )


def test_deepquery_worker_stops_when_kb_read_is_revoked(tmp_path):
    kb, store, settings = _setup(tmp_path)
    run = _enqueue(store, kb, tmp_path)
    acl = AuthorizationStore(store)
    principal = acl.resolve_active_principal(store.test_principal_id)
    admin = acl.resolve_active_principal(store.test_admin_principal_id)
    assert principal is not None and admin is not None
    assert acl.revoke_role(
        admin, principal.user_id, kb.knowledge_base_id, "reader",
        "KB read revoked before DeepQuery Worker starts",
    )
    host = Host()

    result = _worker(tmp_path, store, settings, host).run_once()

    assert result["run_id"] == run["run_id"]
    assert result["execution_status"] == "failed"
    assert host.calls == 0


def test_deepquery_worker_stops_when_raw_grant_is_revoked(tmp_path):
    kb, store, settings = _setup(tmp_path)
    run = _enqueue(store, kb, tmp_path)
    acl = AuthorizationStore(store)
    principal = acl.resolve_active_principal(store.test_principal_id)
    admin = acl.resolve_active_principal(store.test_admin_principal_id)
    assert principal is not None and admin is not None
    assert acl.revoke_raw_read(
        admin, principal.user_id, kb.knowledge_base_id, "source-code",
        "Revoked before Worker starts",
    )
    host = Host()

    result = _worker(tmp_path, store, settings, host).run_once()

    assert result["run_id"] == run["run_id"]
    assert result["execution_status"] == "failed"
    assert host.calls == 0


def test_deepquery_worker_builds_catalog_and_materializes_only_requested_files(tmp_path, monkeypatch):
    import engineer_wiki_web.deepquery as deepquery_module

    kb, store, settings = _setup(tmp_path)
    run = _enqueue(store, kb, tmp_path)
    monkeypatch.setattr(
        deepquery_module,
        "discover_skills",
        lambda: {"skills": [{"name": "wiki-deepquery", "status": "available"}]},
    )
    host = Host()

    result = _worker(tmp_path, store, settings, host).run_once()

    assert result["run_id"] == run["run_id"]
    assert result["execution_status"] == "completed"
    assert result["query_result"]["answer"] == "启动入口位于 startup.c。"
    assert result["query_result"]["wiki_snapshot_id"]
    assert result["query_result"]["raw_snapshot_id"] == host.manifest["snapshot_id"]
    assert result["query_result"]["evidence_contract_version"] == 1
    citation = result["query_result"]["citations"][0]
    assert citation["revision"] == host.manifest["sources"][0]["revision"]
    assert citation["verified"] is True
    assert citation["line_count"] == 3
    assert len(citation["file_sha256"]) == 64
    assert len(citation["evidence_id"]) == 64
    assert result["query_result"]["raw_sources"][0]["loaded_file_count"] == 1
    assert result["query_result"]["raw_sources"][0]["loaded_bytes"] == len(
        (tmp_path / "source-code/startup.c").read_bytes()
    )
    assert host.calls == 3
    assert not host.workspace.exists()
    assert not (tmp_path / "runtime/state/deepquery-views").joinpath(run["run_id"]).exists()
    assert store.deepquery_worker_available("deepquery-test-worker")

    followup = _enqueue(
        store, kb, tmp_path, key="deepquery-002",
        parent_run_id=run["run_id"], question="刚才提到的入口由谁调用？",
    )
    followup_host = Host()
    followup_result = _worker(tmp_path, store, settings, followup_host).run_once()

    assert followup_result["execution_status"] == "completed"
    assert followup_result["query_result"]["parent_run_id"] == run["run_id"]
    assert "上轮调查上下文" in followup_host.initial_prompt
    assert "启动入口位于 startup.c。" in followup_host.initial_prompt
    assert result["query_result"]["citations"][0]["evidence_id"] in followup_host.initial_prompt
    assert result["query_result"]["raw_snapshot_id"] in followup_host.initial_prompt
    assert followup_result["query_result"]["wiki_snapshot_id"] == result["query_result"]["wiki_snapshot_id"]


def test_deepquery_parent_must_be_completed_and_keep_wiki_snapshot(tmp_path):
    kb, store, _settings = _setup(tmp_path)
    parent = _enqueue(store, kb, tmp_path, key="deepquery-parent")

    with pytest.raises(RunStateConflict, match="已完成"):
        _enqueue(store, kb, tmp_path, key="deepquery-child", parent_run_id=parent["run_id"])

    snapshot_id = parent["request"]["input"]["snapshot_id"]
    with store._connection() as connection:
        connection.execute(
            "UPDATE runs SET execution_status='completed', outcome='PASS', query_result_json=? WHERE run_id=?",
            (json.dumps({
                "wiki_snapshot_id": snapshot_id,
                "answer": "parent",
                "raw_sources": [{"source_id": "source-code"}],
            }), parent["run_id"]),
        )
    with pytest.raises(RunStateConflict, match="Wiki Snapshot"):
        store.get_deepquery_parent_context(
            parent["run_id"], kb.knowledge_base_id, "f" * 64,
            owner_id=store.test_principal_id,
        )





@pytest.mark.parametrize("snapshot_mode", ["missing", "wrong-principal"])
def test_deepquery_worker_rejects_missing_or_mismatched_authorization_snapshot(
    tmp_path, snapshot_mode,
):
    kb, store, settings = _setup(tmp_path)
    run = _enqueue(store, kb, tmp_path, key=f"deepquery-auth-{snapshot_mode}")
    with store._transaction() as connection:
        row = connection.execute(
            "SELECT config_snapshot_json FROM runs WHERE run_id=?", (run["run_id"],)
        ).fetchone()
        config_snapshot = json.loads(row["config_snapshot_json"])
        if snapshot_mode == "missing":
            config_snapshot.pop("_authorization", None)
        else:
            config_snapshot["_authorization"]["principal_id"] = "principal_" + "f" * 32
        connection.execute(
            "UPDATE runs SET config_snapshot_json=? WHERE run_id=?",
            (json.dumps(config_snapshot), run["run_id"]),
        )

    host = Host()
    result = _worker(tmp_path, store, settings, host).run_once()

    assert result["execution_status"] == "failed"
    assert host.calls == 0


def test_deepquery_parent_context_is_owner_scoped_and_returns_pinned_raw_sources(tmp_path):
    kb, store, _settings = _setup(tmp_path)
    parent = _enqueue(store, kb, tmp_path, key="deepquery-parent-owner")
    snapshot_id = parent["request"]["input"]["snapshot_id"]
    with store._connection() as connection:
        connection.execute(
            "UPDATE runs SET execution_status='completed', outcome='PASS', query_result_json=? WHERE run_id=?",
            (json.dumps({
                "wiki_snapshot_id": snapshot_id,
                "answer": "parent",
                "raw_sources": [{"source_id": "source-code"}],
            }), parent["run_id"]),
        )

    context = store.get_deepquery_parent_context(
        parent["run_id"], kb.knowledge_base_id, snapshot_id,
        owner_id=store.test_principal_id,
    )
    assert context["raw_source_ids"] == ["source-code"]

    with pytest.raises(RunNotFound):
        store.get_deepquery_parent_context(
            parent["run_id"], kb.knowledge_base_id, snapshot_id,
            owner_id="principal_" + "f" * 32,
        )


def test_deepquery_parent_context_rejects_missing_raw_source_metadata(tmp_path):
    kb, store, _settings = _setup(tmp_path)
    parent = _enqueue(store, kb, tmp_path, key="deepquery-parent-no-raw-metadata")
    snapshot_id = parent["request"]["input"]["snapshot_id"]
    with store._connection() as connection:
        connection.execute(
            "UPDATE runs SET execution_status='completed', outcome='PASS', query_result_json=? WHERE run_id=?",
            (json.dumps({"wiki_snapshot_id": snapshot_id, "answer": "legacy parent"}), parent["run_id"]),
        )

    with pytest.raises(RunStateConflict, match="Raw"):
        store.get_deepquery_parent_context(
            parent["run_id"], kb.knowledge_base_id, snapshot_id,
            owner_id=store.test_principal_id,
        )




def test_deepquery_parent_context_rejects_citation_outside_pinned_raw_sources(tmp_path):
    kb, store, _settings = _setup(tmp_path)
    parent = _enqueue(store, kb, tmp_path, key="deepquery-parent-invalid-citation")
    snapshot_id = parent["request"]["input"]["snapshot_id"]
    with store._connection() as connection:
        connection.execute(
            "UPDATE runs SET execution_status='completed', outcome='PASS', query_result_json=? WHERE run_id=?",
            (json.dumps({
                "wiki_snapshot_id": snapshot_id,
                "answer": "parent",
                "raw_sources": [{"source_id": "source-code"}],
                "citations": [{"source_id": "other-source", "evidence_id": "e" * 64}],
            }), parent["run_id"]),
        )

    with pytest.raises(RunStateConflict, match="授权快照之外"):
        store.get_deepquery_parent_context(
            parent["run_id"], kb.knowledge_base_id, snapshot_id,
            owner_id=store.test_principal_id,
        )

def test_deepquery_worker_rejects_changed_raw_source_allowlist(tmp_path, monkeypatch):
    import engineer_wiki_web.deepquery as deepquery_module

    kb, store, settings = _setup(tmp_path)
    run = _enqueue(store, kb, tmp_path)
    monkeypatch.setattr(
        deepquery_module,
        "discover_skills",
        lambda: {"skills": [{"name": "wiki-deepquery", "status": "available"}]},
    )
    config = json.loads((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    config["knowledge_bases"][0]["raw_sources"] = []
    (tmp_path / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
    host = Host()

    result = _worker(tmp_path, store, settings, host).run_once()

    assert result["execution_status"] == "failed"
    assert host.workspace is None
    assert store.get_run(run["run_id"])["query_result"] is None


def test_deepquery_worker_cancellation_does_not_publish_answer(tmp_path, monkeypatch):
    import engineer_wiki_web.deepquery as deepquery_module

    kb, store, settings = _setup(tmp_path)
    run = _enqueue(store, kb, tmp_path)
    monkeypatch.setattr(
        deepquery_module,
        "discover_skills",
        lambda: {"skills": [{"name": "wiki-deepquery", "status": "available"}]},
    )
    host = Host(action=lambda: store.request_cancel(run["run_id"]))

    result = _worker(tmp_path, store, settings, host).run_once()

    assert result["execution_status"] == "cancelled"
    assert result["query_result"] is None
    assert not host.workspace.exists()




def _document_bytes_for_evidence() -> bytes:
    document = Document()
    document.add_paragraph("The startup contract requires service readiness.")
    table = document.add_table(rows=1, cols=1)
    table.cell(0, 0).text = "Timeout must be 500 ms."
    output = BytesIO()
    document.save(output)
    return output.getvalue()


def test_deepquery_document_citation_is_verified_against_original_hash_and_block_locator(tmp_path):
    kb, _, _ = _setup(tmp_path)
    raw_file = tmp_path / "source-code" / "startup.docx"
    raw_bytes = _document_bytes_for_evidence()
    raw_file.write_bytes(raw_bytes)

    catalog = build_raw_catalog(kb, tmp_path, tmp_path / "catalog")
    raw_view = tmp_path / "raw-view"
    manifest = prepare_deepquery_view(catalog, raw_view)
    set_tree_writable(raw_view)
    loaded = materialize_raw_file(
        catalog, "source-code", "startup.docx", raw_view,
    )
    manifest["sources"][0]["files"].append(loaded)
    write_deepquery_manifest(raw_view, manifest)
    set_tree_readonly(raw_view)

    answer = DeepQueryAnswer.validate_answer({
        "outcome": "PASS",
        "answer": "超时约束为 500 ms。",
        "citations": [{
            "source_id": "source-code",
            "revision": manifest["sources"][0]["revision"],
            "path": "startup.docx",
            "locator": "table:1/row:1/cell:1",
            "line_start": None,
            "line_end": None,
        }],
    })
    verified = verify_deepquery_citations(answer, manifest, raw_view)

    assert verified[0]["content_type"] == "document"
    assert verified[0]["locator"] == "table:1/row:1/cell:1"
    assert verified[0]["document_kind"] == "table_cell"
    assert verified[0]["file_sha256"] == hashlib.sha256(raw_bytes).hexdigest()
    assert "500 ms" in "\n".join(verified[0]["preview_lines"])
    assert verified[0]["verified"] is True


def test_deepquery_document_citation_rejects_unknown_locator_and_line_numbers(tmp_path):
    kb, _, _ = _setup(tmp_path)
    (tmp_path / "source-code" / "startup.docx").write_bytes(_document_bytes_for_evidence())
    catalog = build_raw_catalog(kb, tmp_path, tmp_path / "catalog")
    raw_view = tmp_path / "raw-view"
    manifest = prepare_deepquery_view(catalog, raw_view)
    set_tree_writable(raw_view)
    loaded = materialize_raw_file(catalog, "source-code", "startup.docx", raw_view)
    manifest["sources"][0]["files"].append(loaded)
    write_deepquery_manifest(raw_view, manifest)
    set_tree_readonly(raw_view)

    unknown = DeepQueryAnswer.validate_answer({
        "outcome": "PARTIAL", "answer": "Unknown block.",
        "citations": [{
            "source_id": "source-code", "revision": manifest["sources"][0]["revision"],
            "path": "startup.docx", "locator": "paragraph:999",
            "line_start": None, "line_end": None,
        }],
    })
    with pytest.raises(ValueError, match="Locator"):
        verify_deepquery_citations(unknown, manifest, raw_view)

    with pytest.raises(ValueError, match="Locator"):
        DeepQueryAnswer.validate_answer({
            "outcome": "PARTIAL", "answer": "Line numbers are not document locators.",
            "citations": [{
                "source_id": "source-code", "revision": manifest["sources"][0]["revision"],
                "path": "startup.docx", "locator": "paragraph:1",
                "line_start": 1, "line_end": 2,
            }],
        })


def test_deepquery_answer_requires_citations_for_pass_and_valid_line_ranges():
    with pytest.raises(ValueError):
        DeepQueryAnswer.validate_answer({
            "outcome": "PASS", "answer": "No citations", "citations": [],
        })
    with pytest.raises(ValueError):
        DeepQueryAnswer.validate_answer({
            "outcome": "PARTIAL", "answer": "Bad line range", "citations": [{
                "source_id": "source-code", "revision": "a" * 40,
                "path": "startup.c", "line_start": 4, "line_end": 2,
            }],
        })


def test_deepquery_prompt_pins_wiki_and_raw_catalog_metadata():
    manifest = {
        "snapshot_id": "b" * 64,
        "knowledge_base_id": "demo",
        "sources": [{
            "id": "source-code", "adapter": "git", "revision": "a" * 40,
            "requested_ref": "main", "resolved_commit": "a" * 40,
            "ref_resolution": "local_branch",
            "file_count": 2, "total_bytes": 100,
            "catalog_path": "catalog/source-code/root-0001.json",
            "repositories": [
                {"path": "", "revision": "a" * 40, "object_format": "sha1"},
                {"path": "modules/child", "revision": "d" * 40, "object_format": "sha1"},
            ],
            "files": [],
        }],
    }

    prompt = make_deepquery_prompt("分析启动流程", "c" * 64, manifest)

    assert "wiki_snapshot_id" in prompt
    assert "c" * 64 in prompt
    assert "source-code" in prompt
    assert "requested_ref" in prompt
    assert "local_branch" in prompt
    assert "resolved_commit" in prompt
    assert "a" * 40 in prompt
    assert "modules/child" in prompt
    assert "d" * 40 in prompt
    assert "catalog/source-code/root-0001.json" in prompt
    assert "不得访问工作目录之外" in prompt
    assert "location" not in prompt


def _evidence_fixture(tmp_path):
    kb, _, _ = _setup(tmp_path)
    catalog = build_raw_catalog(kb, tmp_path, tmp_path / "raw-catalog-evidence")
    raw_view = tmp_path / "raw-view-evidence"
    manifest = prepare_deepquery_view(catalog, raw_view)
    set_tree_writable(raw_view)
    loaded = materialize_raw_file(catalog, "source-code", "startup.c", raw_view)
    manifest["sources"][0]["files"].append(loaded)
    write_deepquery_manifest(raw_view, manifest)
    set_tree_readonly(raw_view)
    source = manifest["sources"][0]
    citation = {
        "source_id": source["id"],
        "revision": source["revision"],
        "path": "startup.c",
        "line_start": 1,
        "line_end": 3,
    }
    answer = DeepQueryAnswer.validate_answer({
        "outcome": "PASS",
        "answer": "启动入口位于 startup.c。",
        "citations": [citation],
    })
    return answer, manifest, raw_view, citation


def test_evidence_contract_binds_citation_to_snapshot_file_hash_and_line_range(tmp_path):
    answer, manifest, raw_view, citation = _evidence_fixture(tmp_path)

    verified = verify_deepquery_citations(answer, manifest, raw_view)

    assert len(verified) == 1
    item = verified[0]
    assert item["verified"] is True
    assert item["source_id"] == citation["source_id"]
    assert item["revision"] == citation["revision"]
    assert item["path"] == citation["path"]
    assert item["line_start"] == 1
    assert item["line_end"] == 3
    assert item["line_count"] == 3
    assert item["file_sha256"] == manifest["sources"][0]["files"][0]["sha256"]
    assert len(item["evidence_id"]) == 64
    assert item["preview_start"] == 1
    assert item["preview_end"] == 3
    assert item["preview_lines"] == ["int main(void) {", "  return 0;", "}"]
    assert item["preview_truncated"] is False


@pytest.mark.parametrize("mutation,match", [
    ({"source_id": "unapproved-source"}, "未授权"),
    ({"revision": "a" * 40}, "Revision"),
    ({"path": "../outside.txt"}, "路径穿越"),
    ({"path": "not-in-manifest.txt"}, "不存在|Manifest"),
    ({"line_start": 1, "line_end": 4}, "超出文件范围"),
    ({"line_start": 1, "line_end": 201}, "超出文件范围|不能超过"),
])
def test_evidence_contract_rejects_unbound_or_invalid_locators(tmp_path, mutation, match):
    _answer, manifest, raw_view, citation = _evidence_fixture(tmp_path)
    citation.update(mutation)
    candidate = DeepQueryAnswer.validate_answer({
        "outcome": "PASS", "answer": "启动入口位于 startup.c。", "citations": [citation],
    })

    with pytest.raises(ValueError, match=match):
        verify_deepquery_citations(candidate, manifest, raw_view)


def test_evidence_contract_rejects_duplicate_citations(tmp_path):
    _answer, manifest, raw_view, citation = _evidence_fixture(tmp_path)
    duplicate = DeepQueryAnswer.validate_answer({
        "outcome": "PASS", "answer": "重复证据。", "citations": [citation, citation],
    })

    with pytest.raises(ValueError, match="重复"):
        verify_deepquery_citations(duplicate, manifest, raw_view)


def test_evidence_contract_rejects_non_utf8_file_for_line_citations(tmp_path):
    kb, _, _ = _setup(tmp_path)
    source_file = tmp_path / "source-code/startup.c"
    source_file.write_bytes(b"\xff\xfe\x00")
    catalog = build_raw_catalog(kb, tmp_path, tmp_path / "raw-catalog-binary")
    raw_view = tmp_path / "raw-view-binary"
    manifest = prepare_deepquery_view(catalog, raw_view)
    set_tree_writable(raw_view)
    loaded = materialize_raw_file(catalog, "source-code", "startup.c", raw_view)
    manifest["sources"][0]["files"].append(loaded)
    write_deepquery_manifest(raw_view, manifest)
    set_tree_readonly(raw_view)
    source = manifest["sources"][0]
    answer = DeepQueryAnswer.validate_answer({
        "outcome": "PASS",
        "answer": "无法读取文本行。",
        "citations": [{
            "source_id": source["id"], "revision": source["revision"],
            "path": "startup.c", "line_start": 1, "line_end": 1,
        }],
    })

    with pytest.raises(ValueError, match="不是 UTF-8 文本"):
        verify_deepquery_citations(answer, manifest, raw_view)


def test_evidence_contract_allows_verified_file_level_locator_without_line_numbers(tmp_path):
    _answer, manifest, raw_view, citation = _evidence_fixture(tmp_path)
    citation["line_start"] = None
    citation["line_end"] = None
    candidate = DeepQueryAnswer.validate_answer({
        "outcome": "PASS", "answer": "启动入口位于 startup.c。", "citations": [citation],
    })

    verified = verify_deepquery_citations(candidate, manifest, raw_view)

    assert verified[0]["line_start"] is None
    assert verified[0]["line_end"] is None
    assert verified[0]["line_count"] == 3
    assert verified[0]["verified"] is True


def test_evidence_contract_rejects_line_ranges_over_200_lines(tmp_path):
    kb, _, _ = _setup(tmp_path)
    source_file = tmp_path / "source-code/startup.c"
    source_file.write_text("\n".join(f"line {index}" for index in range(1, 251)), encoding="utf-8")
    catalog = build_raw_catalog(kb, tmp_path, tmp_path / "raw-catalog-long")
    raw_view = tmp_path / "raw-view-long"
    manifest = prepare_deepquery_view(catalog, raw_view)
    set_tree_writable(raw_view)
    loaded = materialize_raw_file(catalog, "source-code", "startup.c", raw_view)
    manifest["sources"][0]["files"].append(loaded)
    write_deepquery_manifest(raw_view, manifest)
    set_tree_readonly(raw_view)
    source = manifest["sources"][0]
    answer = DeepQueryAnswer.validate_answer({
        "outcome": "PASS", "answer": "Long citation.",
        "citations": [{
            "source_id": source["id"], "revision": source["revision"],
            "path": "startup.c", "line_start": 1, "line_end": 201,
        }],
    })

    with pytest.raises(ValueError, match="不能超过 200 行"):
        verify_deepquery_citations(answer, manifest, raw_view)


def test_evidence_contract_rejects_view_file_changed_after_manifest_verification(tmp_path):
    answer, manifest, raw_view, _ = _evidence_fixture(tmp_path)
    source_file = raw_view / "sources/source-code/startup.c"
    source_file.chmod(0o600)
    source_file.write_text("int fail(void) {\n  return 0;\n}\n", encoding="utf-8")

    with pytest.raises(ValueError, match="摘要与 Manifest 不一致"):
        verify_deepquery_citations(answer, manifest, raw_view)


def test_agent_cannot_supply_server_owned_evidence_verification_fields():
    with pytest.raises(ValidationError):
        DeepQueryAnswer.validate_answer({
            "outcome": "PASS",
            "answer": "Attempt to forge verification metadata.",
            "citations": [{
                "source_id": "source-code",
                "revision": "a" * 40,
                "path": "startup.c",
                "line_start": 1,
                "line_end": 3,
                "verified": True,
                "file_sha256": "b" * 64,
            }],
        })


def _available_deepquery_discovery():
    return {
        "skills": [
            {"name": "wiki-deepquery", "status": "available", "message": "已发现"},
        ],
    }


def test_trae_deepquery_host_repairs_invalid_json_once_in_same_session(tmp_path, monkeypatch):
    import engineer_wiki_web.deepquery_worker as module

    repaired_payload = {
        "status": "need_files",
        "files": [{"source_id": "source-code", "path": "src/startup.cpp"}],
        "reason": "Inspect startup timeout",
    }
    responses = [
        ("Here is my request:\n```json\n{\"status\":\"need_files\"}\n```\nExtra trailing commentary", "dq-session-1"),
        (json.dumps(repaired_payload, ensure_ascii=False), "dq-session-1"),
    ]
    calls = []

    async def fake_run_turn(command, **kwargs):
        calls.append((command, kwargs.copy()))
        return responses.pop(0)

    monkeypatch.setattr(module.shutil, "which", lambda _: "traecli")
    monkeypatch.setattr(module, "run_turn", fake_run_turn)
    monkeypatch.setattr(module, "discover_skills", _available_deepquery_discovery)

    host = module.TraeDeepQueryHost()
    result, session_id = host.execute(tmp_path, "调查启动超时", lambda: None)

    assert result == repaired_payload
    assert session_id == "dq-session-1"
    assert len(calls) == 2
    assert calls[0][1]["prompt"] == "调查启动超时"
    assert calls[1][1]["expected_session"] == "dq-session-1"
    assert "只修复 JSON 语法和格式" in calls[1][1]["prompt"]


def test_trae_deepquery_host_stops_after_one_failed_json_repair(tmp_path, monkeypatch):
    import engineer_wiki_web.deepquery_worker as module

    responses = [("not-json", "dq-session-2"), ("still-not-json", "dq-session-2")]
    calls = []

    async def fake_run_turn(command, **kwargs):
        calls.append(kwargs.copy())
        return responses.pop(0)

    monkeypatch.setattr(module.shutil, "which", lambda _: "traecli")
    monkeypatch.setattr(module, "run_turn", fake_run_turn)
    monkeypatch.setattr(module, "discover_skills", _available_deepquery_discovery)

    host = module.TraeDeepQueryHost()
    with pytest.raises(module.QueryFailure, match="一次格式修复后"):
        host.execute(tmp_path, "调查启动超时", lambda: None)

    assert len(calls) == 2
    assert calls[1]["expected_session"] == "dq-session-2"


def test_trae_deepquery_host_rejects_session_change_during_json_repair(tmp_path, monkeypatch):
    import engineer_wiki_web.deepquery_worker as module

    responses = [("not-json", "dq-session-3"), ('{"status":"complete"}', "dq-session-other")]

    async def fake_run_turn(command, **kwargs):
        return responses.pop(0)

    monkeypatch.setattr(module.shutil, "which", lambda _: "traecli")
    monkeypatch.setattr(module, "run_turn", fake_run_turn)
    monkeypatch.setattr(module, "discover_skills", _available_deepquery_discovery)

    host = module.TraeDeepQueryHost()
    with pytest.raises(module.QueryFailure, match="未能保持原 Session"):
        host.execute(tmp_path, "调查启动超时", lambda: None)

