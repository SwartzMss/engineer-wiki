from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

import pytest

from engineer_wiki_web.authorization import AuthorizationStore
from engineer_wiki_web.acp_process import HostStopUnconfirmed
from engineer_wiki_web.production_store import ProductionJobStore
from engineer_wiki_web.production_worker import ProductionWorker
from engineer_wiki_web.run_store import RunStore
from engineer_wiki_web.settings import Settings


FINGERPRINT = "b" * 64
UNAVAILABLE_REVISION = "sha256:" + "0" * 64


class _FakeProductionHost:
    def __init__(self):
        self.execute_calls = []
        self.review_calls = []

    def execute(
        self, workspace, prompt, checkpoint, expected_session=None,
        on_process_started=None, on_process_stopped=None,
    ):
        checkpoint()
        self.execute_calls.append({
            "workspace": Path(workspace),
            "prompt": prompt,
            "expected_session": expected_session,
        })
        (Path(workspace) / "index.md").write_text(
            "# Test Wiki\n\n"
            "The boot manager initializes the startup sequence.[^boot]\n\n"
            f"[^boot]: source=source-a; revision={UNAVAILABLE_REVISION}; "
            "locator=filesystem.line_range(README.md#L1-L1)\n",
            encoding="utf-8",
        )
        return {
            "status": "complete",
            "summary": "已更新启动流程页面，并保留来源定位。",
            "limitations": [],
        }, "fake-production-session"

    def review(
        self, workspace, prompt, checkpoint,
        on_process_started=None, on_process_stopped=None,
    ):
        checkpoint()
        root = Path(workspace)
        assert (root / "base").is_dir()
        assert (root / "candidate" / "index.md").is_file()
        self.review_calls.append({
            "workspace": root,
            "prompt": prompt,
        })
        return {
            "status": "complete",
            "outcome": "PASS",
            "summary": "结构与内容差异检查通过；来源语义仍以 Source Verification 为准。",
            "findings": [],
        }


def _configure_workspace(tmp_path, monkeypatch):
    import engineer_wiki_web.settings as settings_module

    monkeypatch.setattr(settings_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(settings_module, "DEFAULT_WORKSPACE_ROOT", Path("."))

    raw_root = tmp_path / "raw" / "source-a"
    raw_root.mkdir(parents=True)
    (raw_root / "README.md").write_text(
        "# Raw Source\nCurrent startup description.\n",
        encoding="utf-8",
    )
    config = {
        "schema_version": 1,
        "workspace_root": ".",
        "knowledge_bases": [{
            "knowledge_base_id": "demo",
            "display_name": "Demo Wiki",
            "path": "knowledge/wiki",
            "raw_sources": [{
                "id": "source-a",
                "adapter": "filesystem",
                "location": "raw/source-a",
            }],
        }],
    }
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(config, sort_keys=False),
        encoding="utf-8",
    )


def _available_skill(name):
    return {
        "name": name,
        "status": "available",
        "installed": True,
        "scopes": ["trae-cn-global"],
        "fingerprint": FINGERPRINT,
        "description": "Test production skill",
        "message": "available",
    }


def _create_job(tmp_path, monkeypatch):
    from test_auth_helpers import authenticated_client
    import engineer_wiki_web.main as main_module
    import engineer_wiki_web.production_worker as worker_module

    monkeypatch.setattr(main_module, "discover_skill", _available_skill)
    monkeypatch.setattr(worker_module, "discover_skill", _available_skill)

    client = authenticated_client(
        tmp_path,
        username="wiki.production.integration",
        role="producer",
        raw_access=True,
    )
    response = client.post(
        "/api/v1/production-jobs",
        json={
            "contract_version": "1",
            "idempotency_key": "worker-recovery-integration-001",
            "knowledge_base_id": "demo",
            "operation": "ingest",
            "request": {
                "goal": "梳理启动流程并保留可追溯 Evidence",
                "selected_paths": ["index.md"],
            },
        },
    )
    assert response.status_code == 202, response.text
    return client, response.json()


def test_worker_recovers_frozen_candidate_and_delivers_once_with_blocked_source_report(
    tmp_path, monkeypatch,
):
    _configure_workspace(tmp_path, monkeypatch)
    client, queued = _create_job(tmp_path, monkeypatch)
    store = RunStore.for_workspace(tmp_path)
    host = _FakeProductionHost()
    settings = Settings.from_project()

    class _InterruptAfterFreezeWorker(ProductionWorker):
        def _finalize_intent(self, intent, *, checkpoint=None, process_callbacks=None):
            raise RuntimeError("simulated process interruption after Candidate freeze")

    interrupted_worker = _InterruptAfterFreezeWorker(
        tmp_path, store, host, "worker-before-restart", settings=settings,
    )
    interrupted = interrupted_worker.run_once()
    interrupted_worker.close()

    assert interrupted["job_id"] == queued["job_id"]
    assert interrupted["status"] == "freezing"
    assert len(host.execute_calls) == 1
    assert host.review_calls == []

    with store._connection() as connection:
        frozen = connection.execute(
            "SELECT intent_id,attempt_id,candidate_id,state FROM freeze_intents WHERE job_id=?",
            (queued["job_id"],),
        ).fetchall()
        assert len(frozen) == 1
        assert frozen[0]["state"] == "FROZEN"
        candidate_id = frozen[0]["candidate_id"]
        assert connection.execute(
            "SELECT COUNT(*) FROM candidates WHERE job_id=?",
            (queued["job_id"],),
        ).fetchone()[0] == 0

    jobs = ProductionJobStore(store)
    assert jobs.interrupt_expired_leases(
        now=datetime.now(timezone.utc) + timedelta(seconds=400),
    ) == 1
    assert jobs.get_job(
        queued["job_id"], owner_id=client._test_principal.principal_id,
    )["status"] == "interrupted"

    unmanaged_host = _FakeProductionHost()
    unmanaged_worker = ProductionWorker(
        tmp_path, store, unmanaged_host, "worker-without-supervisor", settings=settings,
    )
    assert unmanaged_worker.run_once() is None
    unmanaged_worker.close()
    assert unmanaged_host.review_calls == []
    assert jobs.get_job(
        queued["job_id"], owner_id=client._test_principal.principal_id,
    )["status"] == "interrupted"

    import engineer_wiki_web.production_worker as worker_module

    supervisors = []

    class _ConfirmedSupervisor:
        def __init__(self, run_store):
            self.calls = []
            supervisors.append(self)

        @staticmethod
        def capture_current_process():
            return {
                "pid": 987654,
                "process_group_id": 987654,
                "process_start_time": 123.0,
            }

        def stop_attempt(self, job_id, attempt_id, *, preserve_reconciler=False):
            self.calls.append((job_id, attempt_id, preserve_reconciler))
            return True

    monkeypatch.setattr(
        worker_module, "ProductionProcessSupervisor", _ConfirmedSupervisor,
    )
    restarted_host = _FakeProductionHost()
    restarted_worker = ProductionWorker(
        tmp_path,
        store,
        restarted_host,
        "worker-after-restart",
        settings=settings,
        supervisor_managed=True,
    )
    assert restarted_worker.run_once() is None
    restarted_worker.close()
    assert supervisors[0].calls == [(queued["job_id"], frozen[0]["attempt_id"], True)]

    jobs = ProductionJobStore(store)
    delivered = jobs.get_job(queued["job_id"], owner_id=client._test_principal.principal_id)
    assert delivered["status"] == "delivered"
    assert delivered["active_attempt"]["status"] == "succeeded"
    assert len(restarted_host.execute_calls) == 0
    assert len(restarted_host.review_calls) == 1

    candidate = jobs.get_candidate(
        candidate_id, owner_id=client._test_principal.principal_id,
    )
    assert candidate["status"] == "pending_review"
    assert len(candidate["reports"]) == 4
    report_by_type = {item["report_type"]: item for item in candidate["reports"]}
    assert report_by_type["lint"]["status"] == "PASS"
    assert report_by_type["source_verification"]["status"] == "BLOCKED"
    assert report_by_type["ai_review"]["status"] == "PARTIAL"
    assert report_by_type["agent_runtime"]["status"] == "UNKNOWN"
    assert report_by_type["agent_runtime"]["agent_load_state"] == "unknown"

    binding_keys = (
        "base_snapshot_id",
        "candidate_snapshot_id",
        "job_input_revision_set_id",
        "candidate_evidence_revision_set_id",
        "dependency_manifest_id",
        "visibility_manifest_id",
    )
    report_payloads = {}
    for report in candidate["reports"]:
        payload = json.loads((tmp_path / report["report_path"]).read_text(encoding="utf-8"))
        report_payloads[report["report_type"]] = payload
        assert all(payload.get(key) for key in binding_keys)
    expected_bindings = tuple(
        report_payloads["lint"][key] for key in binding_keys
    )
    for payload in report_payloads.values():
        assert tuple(payload[key] for key in binding_keys) == expected_bindings

    source_report = report_payloads["source_verification"]
    assert source_report["approval_blocked"] is True
    assert source_report["findings"][0]["failure_code"] == "REVISION_UNAVAILABLE"
    assert source_report["findings"][0]["status"] == "unverified"
    assert source_report["findings"][0]["locator"] == (
        "filesystem.line_range(README.md#L1-L1)"
    )

    with store._connection() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM candidates WHERE job_id=?",
            (queued["job_id"],),
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM freeze_intents WHERE job_id=? AND state='COMMITTED'",
            (queued["job_id"],),
        ).fetchone()[0] == 1
        event_types = [
            row["event_type"]
            for row in connection.execute(
                "SELECT event_type FROM job_events WHERE job_id=? ORDER BY cursor",
                (queued["job_id"],),
            ).fetchall()
        ]
    assert "candidate.delivered" in event_types

    # A subsequent Worker restart must not re-run the Agent or create another Candidate.
    final_worker = ProductionWorker(
        tmp_path, store, _FakeProductionHost(), "worker-final-check", settings=settings,
    )
    assert final_worker.run_once() is None
    final_worker.close()
    with store._connection() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM candidates WHERE job_id=?",
            (queued["job_id"],),
        ).fetchone()[0] == 1

def test_reconciler_does_not_take_over_a_frozen_job_with_a_live_lease(
    tmp_path, monkeypatch,
):
    _configure_workspace(tmp_path, monkeypatch)
    client, queued = _create_job(tmp_path, monkeypatch)
    store = RunStore.for_workspace(tmp_path)
    settings = Settings.from_project()
    host = _FakeProductionHost()

    class _FreezeOnlyWorker(ProductionWorker):
        def _finalize_intent(self, intent, *, checkpoint=None, process_callbacks=None):
            raise RuntimeError("simulated stop after durable freeze")

    first = _FreezeOnlyWorker(
        tmp_path, store, host, "worker-freeze-owner", settings=settings,
    )
    first.run_once()
    first.close()

    class _MustNotReconcileWorker(ProductionWorker):
        def _finalize_intent(self, intent, *, checkpoint=None, process_callbacks=None):
            raise AssertionError("Reconciler must not preempt a live Lease")

    second = _MustNotReconcileWorker(
        tmp_path, store, host, "worker-concurrent-reconciler", settings=settings,
    )
    assert second.run_once() is None
    second.close()

    jobs = ProductionJobStore(store)
    current = jobs.get_job(
        queued["job_id"], owner_id=client._test_principal.principal_id,
    )
    assert current["status"] == "freezing"
    assert host.review_calls == []


def test_cancel_requested_after_candidate_freeze_is_acknowledged_and_aborts_intent(
    tmp_path, monkeypatch,
):
    _configure_workspace(tmp_path, monkeypatch)
    _, queued = _create_job(tmp_path, monkeypatch)
    store = RunStore.for_workspace(tmp_path)
    host = _FakeProductionHost()
    settings = Settings.from_project()

    class _CancelBeforeFinalizeWorker(ProductionWorker):
        def _finalize_intent(self, intent, *, checkpoint=None, process_callbacks=None):
            requested = self.jobs.request_cancel(
                intent["job_id"],
                owner_id=intent["owner_id"],
            )
            assert requested["status"] == "cancel_requested"
            return super()._finalize_intent(
                intent, checkpoint=checkpoint, process_callbacks=process_callbacks,
            )

    worker = _CancelBeforeFinalizeWorker(
        tmp_path, store, host, "worker-cancel-after-freeze", settings=settings,
    )
    result = worker.run_once()
    worker.close()

    assert result["job_id"] == queued["job_id"]
    assert result["status"] == "cancelled"
    assert host.review_calls == []

    with store._connection() as connection:
        intent = connection.execute(
            "SELECT state FROM freeze_intents WHERE job_id=?",
            (queued["job_id"],),
        ).fetchone()
        assert intent["state"] == "ABORTED"
        assert connection.execute(
            "SELECT COUNT(*) FROM candidates WHERE job_id=?",
            (queued["job_id"],),
        ).fetchone()[0] == 0
        event_types = [
            row["event_type"]
            for row in connection.execute(
                "SELECT event_type FROM job_events WHERE job_id=? ORDER BY cursor",
                (queued["job_id"],),
            ).fetchall()
        ]
    assert "job.cancel_requested" in event_types
    assert "job.cancelled" in event_types

def test_worker_does_not_ack_cancel_or_cleanup_when_acp_stop_is_unconfirmed(
    tmp_path, monkeypatch,
):
    _configure_workspace(tmp_path, monkeypatch)
    client, queued = _create_job(tmp_path, monkeypatch)
    store = RunStore.for_workspace(tmp_path)
    settings = Settings.from_project()
    jobs = ProductionJobStore(store)

    class _UnstoppableHost(_FakeProductionHost):
        def execute(
            self, workspace, prompt, checkpoint, expected_session=None,
            on_process_started=None, on_process_stopped=None,
        ):
            jobs.request_cancel(
                queued["job_id"],
                owner_id=client._test_principal.principal_id,
            )
            raise HostStopUnconfirmed("simulated ACP process-tree stop failure")

    worker = ProductionWorker(
        tmp_path, store, _UnstoppableHost(), "worker-stop-unconfirmed", settings=settings,
    )
    with pytest.raises(HostStopUnconfirmed):
        worker.run_once()

    current = jobs.get_job(
        queued["job_id"], owner_id=client._test_principal.principal_id,
    )
    assert current["status"] == "cancel_requested"
    assert current["cancel_requested_at"] is not None
    workspace = store.database_path.parent / "production" / current["active_attempt"]["workspace_relpath"]
    assert workspace.is_dir()

    with store._connection() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM job_events WHERE job_id=? AND event_type='job.cancelled'",
            (queued["job_id"],),
        ).fetchone()[0] == 0


def test_retry_api_uses_supervisor_is_idempotent_and_audits_actor(
    tmp_path, monkeypatch,
):
    _configure_workspace(tmp_path, monkeypatch)
    client, queued = _create_job(tmp_path, monkeypatch)
    import engineer_wiki_web.main as main_module

    class _ConfirmedSupervisor:
        def __init__(self, run_store):
            self.run_store = run_store
            self.calls = []

        def stop_attempt(self, job_id, attempt_id):
            self.calls.append((job_id, attempt_id))
            return True

    supervisors = []

    def _supervisor_factory(run_store):
        supervisor = _ConfirmedSupervisor(run_store)
        supervisors.append(supervisor)
        return supervisor

    monkeypatch.setattr(main_module, "ProductionProcessSupervisor", _supervisor_factory)
    store = RunStore.for_workspace(tmp_path)
    from engineer_wiki_web.local_auth import LocalAuthStore
    monkeypatch.setattr(main_module, "_load_run_store", lambda settings: store)
    monkeypatch.setattr(main_module, "_auth_store", lambda: LocalAuthStore(store))
    monkeypatch.setattr(main_module, "_authorization_store", lambda: AuthorizationStore(store))
    jobs = ProductionJobStore(store)
    claimed = jobs.claim_next_job("worker-api-retry", lease_seconds=5)
    lease = {
        "job_id": claimed["job_id"],
        "attempt_id": claimed["active_attempt"]["attempt_id"],
        "worker_id": "worker-api-retry",
        "attempt_generation": claimed["active_attempt"]["attempt_generation"],
        "lease_generation": claimed["active_attempt"]["lease_generation"],
    }
    jobs.mark_running(**lease)
    jobs.interrupt_expired_leases(
        now=datetime.now(timezone.utc) + timedelta(seconds=10),
    )

    payload = {"idempotency_key": "api-retry-key-001"}
    first = client.post(
        f"/api/v1/production-jobs/{queued['job_id']}/retry",
        json=payload,
    )
    assert first.status_code == 202, first.text
    assert first.json()["status"] == "queued"
    assert first.json()["active_attempt"]["attempt_no"] == 2

    repeated = client.post(
        f"/api/v1/production-jobs/{queued['job_id']}/retry",
        json=payload,
    )
    assert repeated.status_code == 202, repeated.text
    assert repeated.json()["active_attempt"]["attempt_id"] == (
        first.json()["active_attempt"]["attempt_id"]
    )
    assert len(supervisors) == 2
    assert supervisors[0].calls == [(queued["job_id"], lease["attempt_id"])]

    with store._connection() as connection:
        audit = connection.execute(
            """SELECT action,actor_principal_id,outcome,target_id
               FROM audit_events WHERE action='production.retry'""",
        ).fetchall()
        assert len(audit) == 1
        assert audit[0]["actor_principal_id"] == client._test_principal.principal_id
        assert audit[0]["outcome"] == "changed"
        assert audit[0]["target_id"] == queued["job_id"]
        assert connection.execute(
            "SELECT COUNT(*) FROM job_attempts WHERE job_id=?",
            (queued["job_id"],),
        ).fetchone()[0] == 2

def test_cancel_api_uses_supervisor_for_interrupted_attempt(
    tmp_path, monkeypatch,
):
    _configure_workspace(tmp_path, monkeypatch)
    client, queued = _create_job(tmp_path, monkeypatch)
    import engineer_wiki_web.main as main_module

    class _ConfirmedSupervisor:
        def __init__(self, run_store):
            self.calls = []

        def stop_attempt(self, job_id, attempt_id):
            self.calls.append((job_id, attempt_id))
            return True

    supervisors = []

    def _supervisor_factory(run_store):
        supervisor = _ConfirmedSupervisor(run_store)
        supervisors.append(supervisor)
        return supervisor

    monkeypatch.setattr(main_module, "ProductionProcessSupervisor", _supervisor_factory)
    store = RunStore.for_workspace(tmp_path)
    monkeypatch.setattr(main_module, "_load_run_store", lambda settings: store)
    jobs = ProductionJobStore(store)
    claimed = jobs.claim_next_job("worker-api-cancel", lease_seconds=5)
    lease = {
        "job_id": claimed["job_id"],
        "attempt_id": claimed["active_attempt"]["attempt_id"],
        "worker_id": "worker-api-cancel",
        "attempt_generation": claimed["active_attempt"]["attempt_generation"],
        "lease_generation": claimed["active_attempt"]["lease_generation"],
    }
    jobs.mark_running(**lease)
    jobs.interrupt_expired_leases(
        now=datetime.now(timezone.utc) + timedelta(seconds=10),
    )

    response = client.post(
        f"/api/v1/production-jobs/{queued['job_id']}/cancel",
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "cancelled"
    assert supervisors[0].calls == [(queued["job_id"], lease["attempt_id"])]


def test_ai_review_writes_readonly_review_manifest_covering_orphan_and_diff_files(
    tmp_path, monkeypatch,
):
    import stat as stat_module
    from engineer_wiki_web.production_worker import REVIEW_MANIFEST_FILE

    _configure_workspace(tmp_path, monkeypatch)
    client, queued = _create_job(tmp_path, monkeypatch)

    observed: dict = {}

    class _ManifestInspectingHost(_FakeProductionHost):
        def execute(
            self, workspace, prompt, checkpoint, expected_session=None,
            on_process_started=None, on_process_stopped=None,
        ):
            result, session_id = super().execute(
                workspace, prompt, checkpoint, expected_session,
                on_process_started, on_process_stopped,
            )
            orphan = Path(workspace) / "orphan" / "unlinked.md"
            orphan.parent.mkdir(parents=True, exist_ok=True)
            orphan.write_text("# Orphan Page\n\nNot linked from index.\n", encoding="utf-8")
            return result, session_id

        def review(
            self, workspace, prompt, checkpoint,
            on_process_started=None, on_process_stopped=None,
        ):
            root = Path(workspace)
            manifest_path = root / REVIEW_MANIFEST_FILE
            assert manifest_path.is_file()
            assert not (root / "base" / REVIEW_MANIFEST_FILE).exists()
            assert not (root / "candidate" / REVIEW_MANIFEST_FILE).exists()
            assert not (manifest_path.lstat().st_mode & stat_module.S_IWUSR)
            observed["manifest"] = json.loads(manifest_path.read_text(encoding="utf-8"))
            observed["prompt"] = prompt
            return super().review(
                workspace, prompt, checkpoint,
                on_process_started=on_process_started,
                on_process_stopped=on_process_stopped,
            )

    settings = Settings(
        workspace_root=tmp_path.resolve(),
        config_path=tmp_path / "config.yaml",
        config_display_path="config.yaml",
    )
    worker = ProductionWorker(
        tmp_path.resolve(),
        RunStore.for_workspace(tmp_path),
        _ManifestInspectingHost(),
        "worker-review-manifest",
        settings=settings,
    )
    delivered = worker.run_once()
    assert delivered is not None
    assert delivered["status"] == "delivered"

    manifest = observed["manifest"]
    assert manifest["manifest_version"] == 1
    assert manifest["changed_files"]["added"] == ["orphan/unlinked.md"]
    assert manifest["changed_files"]["modified"] == ["index.md"]
    assert manifest["changed_files"]["deleted"] == []
    assert manifest["diff_summary"]["added"] == 1
    assert manifest["diff_summary"]["modified"] == 1
    assert manifest["diff_summary"]["deleted"] == 0
    candidate_paths = {item["path"] for item in manifest["candidate_files"]}
    assert "orphan/unlinked.md" in candidate_paths
    assert "index.md" in candidate_paths
    assert f"./{REVIEW_MANIFEST_FILE}" in observed["prompt"]


