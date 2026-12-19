"""Capacity admission, recovery, and bounded ownership of disposable task scratch."""
import asyncio
from contextlib import nullcontext
import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import notification_store, storage
from app.artifact_gc import launch_guard
from app.build_environment import BuildEnvironment
from app.config import Settings
from app.main import create_app
from app.notification_delivery import Policy
from app.storage import GIB, StorageGuard, TemporaryCollector, WAIT_PREFIX
from conftest import FakeRunner, wait_for


def measured(path, free=50 * GIB, error=None, inodes=1000):
    return dict(path=str(path), free_bytes=free, total_bytes=100 * GIB,
                used_bytes=100 * GIB - free, device=1, free_inodes=inodes, error=error)


def test_capacity_budget_counts_active_and_new_tasks_once_per_volume(tmp_path, monkeypatch):
    settings = Settings(home=tmp_path, storage_min_free_gib=10, storage_task_reserve_gib=2)
    monkeypatch.setattr(storage, "disk_state", lambda path: measured(path, 16 * GIB))
    guard = StorageGuard(settings)
    assert guard.check(active_count=2)["can_start"]
    denied = guard.check(active_count=3)
    assert not denied["can_start"]
    assert all(row["required_bytes"] == 18 * GIB for row in denied["volumes"])
    assert denied["reason"].count("GiB free") == 1


@pytest.mark.parametrize("result", [{"free": 0}, {"inodes": 0}, {"inodes": -1}, {"error": "permission denied"}])
def test_unknown_or_exhausted_volume_prevents_dispatch(tmp_path, monkeypatch, result):
    monkeypatch.setattr(storage, "disk_state", lambda path: measured(path, **result))
    assert not StorageGuard(Settings(home=tmp_path)).check()["can_start"]
    with pytest.raises(RuntimeError, match="data directory"):
        storage.ensure_startup_space(tmp_path)


def test_disk_probe_handles_nonexistent_and_unreadable_paths(tmp_path, monkeypatch):
    assert storage.disk_state(tmp_path / "not-created" / "yet")["free_bytes"] > 0
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda path: (_ for _ in ()).throw(PermissionError("denied")))
    assert "denied" in storage.disk_state(tmp_path)["error"]


@pytest.mark.parametrize("value", ["nan", "inf", "-1", "1025"])
def test_invalid_admission_configuration_is_rejected(monkeypatch, value):
    monkeypatch.setenv("CODEX_GUI_MIN_FREE_GIB", value)
    with pytest.raises(ValueError):
        Settings.from_env()


def test_full_system_tmp_does_not_block_managed_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "disk_state", lambda path: measured(path, 0 if str(path) == "/tmp" else 50 * GIB))
    status = StorageGuard(Settings(home=tmp_path)).status()
    assert status["can_start"]
    assert next(row for row in status["system_temporary"] if row["path"] == "/tmp")["free_bytes"] == 0


@pytest.mark.parametrize("backend", ["exec", "app-server"])
def test_capacity_wait_defers_checkout_then_runs_once(git_repo, make_manager, monkeypatch, backend):
    free = [GIB]
    monkeypatch.setattr(storage, "disk_state", lambda path: measured(path, free[0]))
    m = make_manager(backend=backend, storage_min_free_gib=10, storage_task_reserve_gib=2)

    async def scenario():
        try:
            task = await m.create_task(repository=str(git_repo), prompt="ok")
            tid = task["id"]
            m._tick_queue()
            m._tick_queue()
            row = m.get(tid)
            assert row["status"] == "queued" and row["claimed_by"] is None
            assert row["status_detail"].startswith(WAIT_PREFIX)
            assert row["retry_count"] == 0 and not m.db.list_attempts(tid)
            alerts = notification_store.listing(m.db, 2**63-1, False, 25, Policy().in_app)["items"]
            assert [n["kind"] for n in alerts].count("storage") == 1
            assert row["worktree_pending"] and not Path(row["worktree"]).exists()
            free[0] = 50 * GIB
            m._tick_queue()
            m._tick_queue()
            done = await wait_for(lambda: m.get(tid)["status"] == "completed" and m.get(tid))
            assert len(m.db.list_attempts(tid)) == 1
            assert done["worktree"] == task["worktree"] and Path(done["worktree"]).is_dir()
            assert not done["worktree_pending"] and not done["status_detail"].startswith(WAIT_PREFIX)
            alerts = notification_store.listing(m.db, 2**63-1, False, 25, Policy().in_app)["items"]
            assert [n["kind"] for n in alerts].count("storage_recovered") == 1
            assert next(n for n in alerts if n["kind"] == "storage")["resolved"] is not None
        finally:
            await m.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("backend", ["exec", "app-server"])
def test_storage_wait_resume_preserves_thread_and_uncommitted_work(git_repo, make_manager, monkeypatch, backend):
    free = [50 * GIB]
    monkeypatch.setattr(storage, "disk_state", lambda path: measured(path, free[0]))
    m = make_manager(backend=backend, storage_min_free_gib=10, storage_task_reserve_gib=2)

    async def scenario():
        try:
            task = await m.create_task(repository=str(git_repo), prompt="ok first")
            done = await wait_for(lambda: m.get(task["id"])["status"] == "completed" and m.get(task["id"]))
            thread = done["codex_thread_id"]
            source = Path(done["worktree"]) / "uncommitted.txt"
            source.write_text("keep my work")
            free[0] = GIB
            await m.send_instruction(task["id"], "ok next")
            assert m.get(task["id"])["status"] == "queued"
            assert len(m.db.list_attempts(task["id"])) == 1
            free[0] = 50 * GIB
            m._tick_queue()
            resumed = await wait_for(lambda: m.get(task["id"])["status"] == "completed" and m.get(task["id"]))
            assert resumed["codex_thread_id"] == thread
            assert source.read_text() == "keep my work"
            assert len(m.db.list_attempts(task["id"])) == 2
        finally:
            await m.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("backend", ["exec", "app-server"])
def test_invalid_build_directory_does_not_consume_retries(git_repo, make_manager, backend):
    m = make_manager(backend=backend, build_cache_enabled=False, default_auto_retry=True,
                     default_max_retries=3, retry_backoff_seconds=(60,))

    async def scenario():
        try:
            owner = m.build_environment.owner_root
            owner.parent.mkdir(exist_ok=True, parents=True)
            owner.write_bytes(b"existing file")
            task = await m.create_task(repository=str(git_repo), prompt="ok")
            done = await wait_for(lambda: m.get(task["id"])["status"] not in
                                  {"queued", "starting", "running"} and m.get(task["id"]))
            assert done["status"] == "failed" and done["last_failure_kind"] == "build_environment"
            assert done["retry_count"] == 0 and done["next_retry_at"] is None
            assert not done["codex_thread_id"] and owner.read_bytes() == b"existing file"
        finally:
            await m.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("backend", ["exec", "app-server"])
def test_build_environment_ownership_rejection_is_not_retried(git_repo, make_manager, backend):
    m = make_manager(backend=backend, build_cache_enabled=False, default_auto_retry=True,
                     default_max_retries=3, retry_backoff_seconds=(0.01,))

    async def scenario():
        try:
            # Prevent dispatch until the isolated ownership record has been prepared.
            task = await m.create_task(repository=str(git_repo), prompt="ok", _defer_dispatch=True)
            assert not task["claimed_by"] and not task["worktree_pending"]
            prepared = m.build_environment.prepare(task)
            payload = Path(prepared["build_env"]["TMPDIR"]) / "valuable.txt"
            payload.write_text("keep temporary data")
            source = Path(task["worktree"]) / "uncommitted.txt"
            source.write_text("keep source")
            marker = m.build_environment.owner_root / f"{task['id']}.json"
            record = json.loads(marker.read_text())
            record["inode"] += 1
            marker.write_text(json.dumps(record))
            before = marker.read_bytes()
            m._tick_queue()
            done = await wait_for(lambda: m.get(task["id"])["status"] not in
                                 {"queued", "starting", "running"} and m.get(task["id"]))
            assert done["status"] == "failed" and done["auto_retry_enabled"]
            assert done["last_failure_kind"] == "build_environment"
            assert done["retry_count"] == 0 and done["next_retry_at"] is None
            for _ in range(3):
                m.tick()
                await asyncio.sleep(0.02)
            assert m.get(task["id"])["status"] == "failed"
            assert len(m.db.list_attempts(task["id"])) == 1
            assert not m.get(task["id"])["codex_thread_id"]
            assert marker.read_bytes() == before
            assert payload.read_text() == "keep temporary data" and source.read_text() == "keep source"
        finally:
            await m.shutdown()

    asyncio.run(scenario())


def test_storage_api_remains_available_while_tasks_wait(settings, monkeypatch):
    monkeypatch.setattr(storage, "disk_state", lambda path: measured(path, GIB))
    settings.storage_min_free_gib = 10
    app = create_app(settings, FakeRunner())
    with TestClient(app) as client:
        response = client.get("/api/storage")
        assert response.status_code == 200
        data = response.json()
        assert not data["can_start"] and data["volumes"]
        assert data["build_cache"]["max_gib"] == 20
        assert client.get("/storage").status_code == 200


def test_dispatch_capacity_claim_requires_exclusive_gate(git_repo, make_manager, settings):
    m = make_manager()

    async def scenario():
        try:
            with launch_guard(settings.home) as acquired:
                assert acquired
                task = await m.create_task(repository=str(git_repo), prompt="ok")
                assert m.get(task["id"])["claimed_by"] is None
                assert task["worktree_pending"] and not Path(task["worktree"]).exists()
                assert not m._dispatch(task["id"])
            m._tick_queue()
            await wait_for(lambda: m.get(task["id"])["status"] == "completed")
            assert len(m.db.list_attempts(task["id"])) == 1
        finally:
            await m.shutdown()

    asyncio.run(scenario())


class TemporaryDB:
    gc_delete_guard = nullcontext

    def __init__(self, task):
        self.task = task
        self.settings = {"artifact_gc.auto_delete": "true", "artifact_gc.retention_days": "5"}

    def gc_tasks(self):
        return [dict(self.task)]

    def get_settings(self, prefix):
        return self.settings


@pytest.fixture
def scratch(tmp_path, monkeypatch, git_repo):
    now = time.time() + 10 * storage.DAY
    monkeypatch.setattr(storage.time, "time", lambda: now)
    wt = tmp_path / "worktrees" / "repo" / "task-1"
    wt.parent.mkdir(parents=True)
    subprocess.run(["git", "-C", git_repo, "worktree", "add", "-qb", "owned", wt], check=True)
    build = BuildEnvironment(Settings(home=tmp_path))
    payload = build._task_tmp(dict(id="task-1", worktree=str(wt)))
    marker = build.owner_root / "task-1.json"
    (payload / "temporary.bin").write_bytes(b"x" * 8192)
    task = dict(id="task-1", worktree=str(wt), repository=str(git_repo), branch="owned",
                status="completed", task_outcome="success",
                finished_at=storage.iso(now - 6 * storage.DAY), completion_contract="{}")
    db = TemporaryDB(task)
    collector = TemporaryCollector(tmp_path, db, probe=lambda roots: (set(), False))
    return collector, db, payload, marker


def test_owned_temp_dry_run_and_collection_preserve_source_and_record(scratch):
    collector, db, payload, marker = scratch
    source = Path(db.task["worktree"]) / "source.py"
    source.write_text("keep")
    preview = collector.collect(True, 5)
    assert preview["candidate_count"] == 1 and payload.exists()
    result = collector.collect(False, 5)
    assert result["released_bytes"] >= 8192 and result["items"][0]["deleted"]
    assert not payload.exists() and marker.exists() and source.read_text() == "keep"


def test_generationless_scratch_requires_manual_review(scratch):
    collector, db, payload, marker = scratch
    record = json.loads(marker.read_text())
    (payload / (".codex-gui-owner-" + record.pop("generation"))).unlink()
    marker.write_text(json.dumps(dict(record, version=1)))
    assert collector.collect(False, 5)["candidate_count"] == 0
    build = BuildEnvironment(Settings(home=collector.home))
    with pytest.raises(ValueError, match="ownership"):
        build._task_tmp(db.task)
    archive = payload.parent.parent / "saved"
    payload.rename(archive)
    assert build._task_tmp(db.task) == payload
    assert json.loads(marker.read_text())["version"] == 2
    assert (archive / "temporary.bin").read_bytes() == b"x" * 8192


@pytest.mark.parametrize("consumer", ["gc", "launch"])
def test_external_replacement_cannot_reuse_scratch_authority(scratch, consumer):
    collector, db, payload, marker = scratch
    payload.rename(payload.parent.parent / "archived")
    payload.mkdir()
    foreign = payload / "foreign"
    foreign.write_bytes(b"preserve")
    record = json.loads(marker.read_text())
    record.update(device=payload.stat().st_dev, inode=payload.stat().st_ino)
    marker.write_text(json.dumps(record))
    if consumer == "launch":
        with pytest.raises(ValueError, match="ownership"):
            BuildEnvironment(Settings(home=collector.home))._task_tmp(db.task)
    else:
        assert collector.collect(False, 5)["candidate_count"] == 0
    assert foreign.read_bytes() == b"preserve"


@pytest.mark.parametrize("consumer", ["gc", "launch"])
def test_retired_scratch_cannot_authorize_reused_inode(scratch, consumer):
    collector, db, payload, marker = scratch
    assert collector.collect(False, 5)["items"][0]["deleted"]
    payload.mkdir()
    foreign = payload / "outside.bin"
    foreign.write_bytes(b"keep")
    # Simulate exact inode reuse even on filesystems with a delayed free list.
    record = json.loads(marker.read_text())
    record.update(device=payload.stat().st_dev, inode=payload.stat().st_ino)
    marker.write_text(json.dumps(record))
    build = BuildEnvironment(Settings(home=collector.home))
    if consumer == "launch":
        with pytest.raises(ValueError, match="ownership"):
            build._task_tmp(db.task)
    else:
        report = collector.collect(False, 5)
        assert report["candidate_count"] == 0 and report["released_bytes"] == 0
    assert foreign.read_bytes() == b"keep"
    payload.rename(payload.parent.parent / "saved")
    assert build._task_tmp(db.task) == payload
    assert not json.loads(marker.read_text()).get("retired")


@pytest.mark.parametrize("directory", ["objects", "commondir"])
def test_temporary_bare_or_linked_git_metadata_is_preserved(scratch, directory):
    collector, _, payload, _ = scratch
    repository = payload / "repository"
    repository.mkdir()
    (repository / "HEAD").write_text("ref: refs/heads/main")
    (repository / directory).mkdir()
    result = collector.collect(False, 5)
    assert not result["released_bytes"] and payload.exists()
    assert "git_metadata" in result["items"][0]["reasons"]


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "git", "database", "source", "keep", "active", "pending", "review", "owner", "unknown_process", "live_process", "disabled"])
def test_temp_collection_protects_unknown_or_in_use_data(scratch, tmp_path, kind):
    collector, db, payload, marker = scratch
    external = tmp_path / "valuable"
    external.write_text("keep")
    if kind == "symlink":
        (payload / "linked").symlink_to(external)
    elif kind == "hardlink":
        os.link(external, payload / "linked")
    elif kind == "git":
        (payload / ".git").write_text("gitdir: ../repo")
    elif kind == "database":
        (payload / "task.db").write_text("db")
    elif kind == "source":
        (payload / "Cargo.toml").write_text("[package]")
    elif kind == "keep":
        (payload / ".codex-gui-keep").touch()
    elif kind == "active":
        db.task["status"] = "running"
    elif kind == "pending":
        db.task["gc_pending_work"] = True
    elif kind == "review":
        db.task["task_outcome"] = "needs_review"
    elif kind == "owner":
        owner = json.loads(marker.read_text())
        owner["inode"] += 1
        marker.write_text(json.dumps(owner))
    elif kind == "unknown_process":
        collector.probe = lambda roots: (set(), True)
    elif kind == "live_process":
        collector.probe = lambda roots: ({payload}, False)
    elif kind == "disabled":
        db.settings["artifact_gc.auto_delete"] = "false"
    result = collector.collect(False, 5)
    assert result["candidate_count"] == 0 and not result["released_bytes"]
    assert payload.exists() and external.read_text() == "keep"


def test_temp_symlink_swap_immediately_before_delete_is_rejected(scratch, tmp_path, monkeypatch):
    collector, _, payload, _ = scratch
    outside = tmp_path / "external"
    outside.mkdir()
    (outside / "valuable").write_text("keep")
    original = storage.remove_verified

    def swap(path, root, identity, *, plan):
        path.rename(path.with_name("saved"))
        path.symlink_to(outside, target_is_directory=True)
        original(path, root, identity, plan=plan)

    monkeypatch.setattr(storage, "remove_verified", swap)
    result = collector.collect(False, 5)
    assert result["status"] == "partial" and not result["released_bytes"]
    assert (outside / "valuable").read_text() == "keep"


def test_task_reactivation_during_gc_prevents_removal(scratch, monkeypatch):
    collector, db, payload, _ = scratch
    original = db.gc_tasks
    calls = []

    def snapshot():
        calls.append(1)
        if len(calls) > 1:
            db.task["status"] = "queued"
        return original()

    monkeypatch.setattr(db, "gc_tasks", snapshot)
    assert collector.collect(False, 5)["candidate_count"] == 0
    assert payload.exists()


@pytest.mark.parametrize("reference", ["file", "directory"])
@pytest.mark.parametrize("location", ["owner", "other", "nested_worktree", "target"])
def test_temp_referenced_from_worktrees_is_preserved(scratch, monkeypatch, reference, location):
    import subprocess

    collector, db, payload, _ = scratch
    worktree = Path(db.task["worktree"])
    if location == "other":
        worktree = worktree.parent / "task-2"
        worktree.mkdir()
        other = {**db.task, "id": "task-2", "worktree": str(worktree)}
        monkeypatch.setattr(db, "gc_tasks", lambda: [dict(db.task), dict(other)])
    elif location == "nested_worktree":
        nested = worktree / "agents" / "nested"
        nested.parent.mkdir()
        subprocess.run(["git", "-C", str(worktree), "worktree", "add", "-q", "-b", "nested", str(nested)], check=True)
        worktree = nested
    elif location == "target":
        worktree = worktree / "target" / "generated"
        worktree.mkdir(parents=True)
    destination = payload if reference == "directory" else payload / "temporary.bin"
    source = worktree / "source-link"
    source.symlink_to(destination, target_is_directory=reference == "directory")
    report = collector.collect(False, 5)
    assert report["candidate_count"] == 0 and report["released_bytes"] == 0
    assert "referenced_by_worktree" in report["items"][0]["reasons"]
    assert payload.is_dir() and source.exists()


@pytest.mark.parametrize("state", ["missing_owner", "missing_other", "symlink_owner", "unreadable", "unresolved_link"])
def test_unknown_worktree_reference_state_protects_temp(scratch, tmp_path, monkeypatch, state):
    collector, db, payload, _ = scratch
    worktree = Path(db.task["worktree"])
    if state == "missing_owner":
        worktree.rename(tmp_path / "missing-owner-checkout")
    elif state == "missing_other":
        other = {**db.task, "id": "task-2", "worktree": str(worktree.parent / "missing-task")}
        monkeypatch.setattr(db, "gc_tasks", lambda: [dict(db.task), dict(other)])
    elif state == "symlink_owner":
        moved = worktree.with_name("moved")
        worktree.rename(moved)
        worktree.symlink_to(moved, target_is_directory=True)
    elif state == "unresolved_link":
        (worktree / "unknown-target").symlink_to(tmp_path / "missing")
    # Restore scandir before pytest removes temporary paths using directory FDs.
    with monkeypatch.context() as patch:
        refused = []
        if state == "unreadable":
            original = storage.os.scandir
            def denied(path):
                if Path(path) == worktree:
                    refused.append(path)
                    raise PermissionError("source inspection denied")
                return original(path)
            patch.setattr(storage.os, "scandir", denied)
        report = collector.collect(False, 5)
    if state == "unreadable":
        assert refused
    assert report["candidate_count"] == 0 and report["released_bytes"] == 0
    assert report["items"][0]["reasons"] and not report["size_complete"]
    assert payload.is_dir()


@pytest.mark.parametrize("expected_absence", ["worktree_pending", "worktree_removed"])
def test_expected_absent_other_worktree_does_not_block_temp_reclamation(scratch, monkeypatch, expected_absence):
    collector, db, payload, _ = scratch
    other = {**db.task, "id": "task-2", "worktree": str(Path(db.task["worktree"]).parent / "missing-task"),
             expected_absence: True}
    monkeypatch.setattr(db, "gc_tasks", lambda: [dict(db.task), dict(other)])
    report = collector.collect(False, 5)
    assert report["released_bytes"] >= 8192 and not payload.exists()


def test_new_reference_after_scan_is_rechecked_before_temp_deletion(scratch):
    collector, db, payload, _ = scratch
    source = Path(db.task["worktree"]) / "new-source"
    def probe(roots):
        if not source.is_symlink():
            source.symlink_to(payload / "temporary.bin")
        return set(), False
    collector.probe = probe
    report = collector.collect(False, 5)
    assert report["released_bytes"] == 0 and payload.is_dir()
    assert source.exists() and "referenced_by_worktree" in report["items"][0]["reasons"]


def test_process_observer_lost_before_temp_deletion_preserves_scratch(scratch):
    collector, _, payload, marker = scratch
    probes = []

    def probe(roots):
        probes.append(1)
        return set(), len(probes) > 1

    collector.probe = probe
    report = collector.collect(False, 5)
    assert len(probes) == 2 and payload.is_dir() and marker.is_file()
    assert report["released_bytes"] == 0
    assert "process_inspection_unavailable" in report["items"][0]["reasons"]


def test_reactivation_during_final_reference_inventory_protects_temp(scratch, monkeypatch):
    collector, db, payload, _ = scratch
    original = collector._worktree_refers_to
    calls = []
    def reactivate(path, owner):
        result = original(path, owner)
        calls.append(1)
        if len(calls) == 2:
            db.task["status"] = "queued"
        return result
    monkeypatch.setattr(collector, "_worktree_refers_to", reactivate)
    report = collector.collect(False, 5)
    assert len(calls) == 2 and report["released_bytes"] == 0
    assert payload.is_dir() and "changed_before_delete" in report["items"][0]["reasons"]


@pytest.mark.parametrize("name", ["notes.py", "uncommitted.cpp", "STATE.DB", "store.sqlite3-journal"])
def test_temp_loose_sources_and_db_sidecars_are_preserved(scratch, name):
    collector, _, payload, _ = scratch
    protected = payload / name
    protected.write_text("keep")
    assert collector.collect(False, 5)["candidate_count"] == 0
    assert protected.read_text() == "keep"


def test_dangling_storage_link_does_not_substitute_parent_capacity(tmp_path):
    link = tmp_path / "missing-volume"
    link.symlink_to(tmp_path / "absent")
    assert storage.disk_state(link / "scratch")["error"]


def test_no_payload_read_on_unsupported_process_host(scratch, monkeypatch):
    import sys
    collector, _, payload, _ = scratch
    output = payload / "temporary.bin"
    old = output.stat().st_mtime_ns - 3600 * 10**9
    os.utime(output, ns=(old, old))
    collector.probe = lambda roots: (set(), True)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delattr(os, "O_NOATIME", raising=False)
    opened = []
    original = os.open
    def record(path, *args, **kwargs):
        if path == output:
            opened.append(path)
        return original(path, *args, **kwargs)
    monkeypatch.setattr(os, "open", record)
    for _ in range(2):
        report = collector.collect(True, 5)
        assert report["candidate_count"] == 0 and report["excluded_reasons"]["process_inspection_unavailable"]
    assert not opened and output.stat().st_atime_ns == old


def test_missing_proc_keeps_owned_scratch(scratch, tmp_path, monkeypatch):
    from app import gc_processes

    collector, _, payload, _ = scratch
    if os.path.isdir("/proc/self"):
        observe = gc_processes.observe
        monkeypatch.setattr(gc_processes, "observe", lambda roots, uid: observe(roots, uid, tmp_path / "no-proc"))
    collector.probe = gc_processes.process_usage
    result = collector.collect(True, 5)
    assert not result["candidate_count"] and payload.is_dir()
    assert "process_inspection_unavailable" in result["items"][0]["reasons"]


def test_late_protected_marker_survives_final_probe(scratch):
    collector, _, payload, _ = scratch
    marker = payload / ".codex-gui-keep"
    calls = []
    def probe(roots):
        calls.append(1)
        if len(calls) == 2:
            marker.touch()
        return set(), False

    collector.probe = probe
    report = collector.collect(False, 5)
    assert len(calls) >= 2 and marker.is_file() and (payload / "temporary.bin").is_file()
    assert report["released_bytes"] == 0


@pytest.mark.parametrize("field", ["last_turn_at", "started_at"])
def test_invalid_scratch_time_blocks_collection(scratch, field):
    collector, db, payload, _ = scratch
    db.task[field] = "invalid"
    report = collector.collect(False, 5)
    assert report["released_bytes"] == 0 and payload.is_dir()
    assert report["excluded_reasons"]["unknown_task_last_use"] == 1


def test_removed_owner_keeps_scratch_for_manual_review(scratch):
    collector, db, payload, _ = scratch
    subprocess.run(["git", "-C", db.task["repository"], "worktree", "remove", db.task["worktree"]], check=True)
    db.task["worktree_removed"] = 1
    report = collector.collect(False, 5)
    assert report["released_bytes"] == 0 and payload.is_dir()
    assert report["excluded_reasons"]["removed_owner_manual_review"] == 1


@pytest.mark.parametrize("failure", [{"free": 0}, {"inodes": 0}])
def test_owners_volume_holds_checkout_until_available(git_repo, settings, make_manager, monkeypatch, failure):
    owners = settings.home / "tmp/owners"
    blocked = True
    def disk(path):
        if path == owners and blocked:
            return {**measured(path, **failure), "device": 2}
        return measured(path)
    monkeypatch.setattr(storage, "disk_state", disk)
    m = make_manager(storage_min_free_gib=1, build_cache_enabled=False)
    async def scenario():
        nonlocal blocked
        try:
            task = await m.create_task(repository=str(git_repo), prompt="ok")
            tid = task["id"]
            m._tick_queue()
            assert task["worktree_pending"] and not Path(task["worktree"]).exists()
            assert not m.db.list_attempts(tid) and str(owners) in m.get(tid)["status_detail"]
            blocked = False
            m._tick_queue()
            await wait_for(lambda: m.get(tid)["status"] == "completed")
            assert len(m.db.list_attempts(tid)) == 1 and m.get(tid)["retry_count"] == 0
        finally:
            await m.shutdown()
    asyncio.run(scenario())


@pytest.mark.parametrize("tool", ["sccache", "ccache", "ccache-bin"])
@pytest.mark.parametrize("failure", [{"free": 0}, {"inodes": 0}])
def test_nested_cache_filesystem_has_its_own_admission_check(tmp_path, monkeypatch, tool, failure):
    child = tmp_path / "build-cache" / tool
    def disk(path):
        if path == child:
            return {**measured(path, **failure), "device": 2}
        return measured(path)
    monkeypatch.setattr(storage, "disk_state", disk)
    result = StorageGuard(Settings(home=tmp_path)).check()
    assert not result["can_start"] and str(child) in result["reason"]


@pytest.mark.parametrize("dependent", [False, True, "removed"])
def test_deferred_checkout_uses_validated_base_and_cwd(git_repo, make_manager, settings, dependent):
    import subprocess

    def git(*args):
        return subprocess.check_output(["git", "-C", str(git_repo), *args], text=True).strip()

    (git_repo / "nested").mkdir()
    (git_repo / "nested/file").touch()
    git("add", "nested/file")
    git("commit", "-qm", "include cwd")
    validated = git("rev-parse", "HEAD")
    m = make_manager()

    async def scenario():
        try:
            with launch_guard(settings.home, exclusive=True) as acquired:
                assert acquired
                deps = []
                if dependent:
                    parent = await m.create_task(repository=str(git_repo), prompt="ok")
                    deps.append(parent["id"])
                task = await m.create_task(repository=str(git_repo), prompt="ok", cwd_subdir="nested", depends_on=deps)
                assert task["worktree_pending"] and task["base_sha"] == validated
                git("rm", "-q", "nested/file")
                git("commit", "-qm", "remove cwd")
                if dependent == "removed":
                    await m.set_dependencies(task["id"], [])
            m._tick_queue()
            await wait_for(lambda: m.get(task["id"])["status"] in ("completed", "failed"))
            done = m.get(task["id"])
            if dependent:
                assert done["status"] == "failed" and not Path(done["worktree"]).exists()
                assert "working directory" in done["last_failure_message"]
            else:
                assert done["status"] == "completed" and done["base_sha"] == validated
                assert (Path(done["worktree"]) / "nested/file").is_file()
        finally:
            await m.shutdown()
    asyncio.run(scenario())


def test_scratch_owner_replaced_during_probe_is_not_authority(scratch):
    collector, _, payload, owner = scratch
    calls = []
    def probe(roots):
        calls.append(1)
        if len(calls) == 2:
            new = owner.with_suffix(".new")
            new.write_bytes(owner.read_bytes())
            new.replace(owner)
        return set(), False
    collector.probe = probe
    assert collector.collect(False, 5)["released_bytes"] == 0
    assert payload.is_dir()


def test_pressure_gc_accepts_saved_utc_suffix_on_python310(make_manager, monkeypatch):
    from app import task_manager
    from datetime import datetime

    class LegacyDatetime(datetime):
        @classmethod
        def fromisoformat(cls, value):
            if value.endswith("Z"):
                raise ValueError("unsupported UTC suffix")
            return super().fromisoformat(value)

    m = make_manager()
    m.artifact_gc.configure(5, True)
    run = m.db.gc_start(True, "daily")
    m.db.gc_finish(run, {"status": "completed"})
    saved = m.db.gc_history_metadata(1)[0]["started_at"]
    assert saved.endswith("Z")
    monkeypatch.setattr(task_manager, "datetime", LegacyDatetime)
    monkeypatch.setattr(m, "_storage_check", lambda: {"can_start": False})
    calls = []
    monkeypatch.setattr(m, "start_artifact_gc", lambda **kwargs: calls.append(kwargs))

    async def scenario():
        initial = time.time()
        for elapsed in (60, 7200, 90000):
            monkeypatch.setattr(time, "time", lambda: initial + elapsed)
            m._tick_artifact_gc()
        assert calls == [{"dry_run": False, "trigger": "storage_pressure"},
                         {"dry_run": False, "trigger": "daily"}]
    asyncio.run(scenario())


def test_scratch_preview_shares_a_single_reverse_inventory(scratch, monkeypatch):
    from app import artifact_gc
    collector, db, payload, _ = scratch
    build = BuildEnvironment(Settings(home=collector.home))
    tasks = [db.task]
    for name in ("two", "three"):
        wt = Path(db.task["worktree"]).parent / name
        subprocess.run(["git", "-C", db.task["repository"], "worktree", "add", "-qb", name, wt], check=True)
        tasks.append(dict(db.task, worktree=str(wt), branch=name, id=name))
        other = build._task_tmp(tasks[-1])
        (other / "payload").write_bytes(b"abc")
    (Path(tasks[0]["worktree"]) / "consumer").symlink_to(other / "payload")
    monkeypatch.setattr(db, "gc_tasks", lambda: tasks)
    calls = []
    original = artifact_gc.Scanner.discover
    monkeypatch.setattr(artifact_gc.Scanner, "discover", lambda scanner: calls.append(1) or original(scanner))
    report = collector.collect(True, 5)
    assert report["candidate_count"] == 2
    assert report["excluded_reasons"]["referenced_by_worktree"] == 1
    assert len(calls) == 1


@pytest.mark.parametrize("backend", ["app-server", "exec"])
def test_build_preparation_does_not_block_stop(git_repo, make_manager, monkeypatch, backend):
    import threading
    m = make_manager(backend=backend)
    waiting, release = threading.Event(), threading.Event()
    loop_thread = threading.get_ident()
    threads = []
    original = m.build_environment.prepare

    def prepare(task):
        threads.append(threading.get_ident())
        waiting.set()
        if threads[-1] != loop_thread:
            assert release.wait(timeout=5)
        return original(task)

    monkeypatch.setattr(m.build_environment, "prepare", prepare)

    async def scenario():
        try:
            task = await m.create_task(repository=str(git_repo), prompt="ok")
            await wait_for(waiting.is_set)
            assert threads and loop_thread not in threads
            assert m.get(task["id"])["status"] == "starting"
            await m.stop(task["id"])
            release.set()
            await wait_for(lambda: m.get(task["id"])["status"] == "stopped")
            assert not m.get(task["id"])["codex_thread_id"]
            assert len(m.db.list_attempts(task["id"])) == 1
        finally:
            release.set()
            await m.shutdown()
    asyncio.run(scenario())


@pytest.mark.parametrize("entry", ["root", "child", "record"])
def test_nonwritable_scratch_stays_active(scratch, entry):
    collector, _, payload, record = scratch
    child = payload / "zzz"
    child.mkdir()
    saved = child / "saved"
    saved.write_text("keep")
    path = {"root": payload, "child": child, "record": record}[entry]
    mode = path.stat().st_mode
    before = record.read_bytes()
    path.chmod(mode & ~0o200)
    try:
        preview, report = collector.collect(True, 5), collector.collect(False, 5)
        assert record.read_bytes() == before and saved.read_text() == "keep"
        assert (payload / "temporary.bin").stat().st_size == 8192
        for result in (preview, report):
            assert result["candidate_count"] == result["released_bytes"] == 0
            assert result["status"] == "completed"
    finally:
        if path.exists():
            path.chmod(mode)
    assert collector.collect(False, 5)["released_bytes"] >= 8192


@pytest.mark.parametrize("entry", ["file", "directory", "ancestor"])
def test_shared_scratch_permissions_excluded_in_preview(scratch, entry):
    collector, _, payload, _ = scratch
    path = {"file": payload / "temporary.bin", "directory": payload, "ancestor": payload.parent}[entry]
    path.chmod(path.stat().st_mode | 0o020)
    for dry_run in (True, False):
        result = collector.collect(dry_run, 5)
        assert result["candidate_count"] == result["released_bytes"] == 0
        assert result["status"] == "completed" and payload.exists()


def test_storage_admission_counts_claimed_without_loading_payloads(make_manager, db, monkeypatch, tmp_path):
    m = make_manager()
    for name, status, claim in (("wait", "queued", None), ("claimed", "queued", "other"),
                                ("starting", "starting", None), ("active", "running", "other"),
                                ("done", "completed", "historical")):
        db.create_task(id=name, name=name, repository=str(tmp_path), worktree=str(tmp_path / name),
                       branch=name, base_ref="main", base_sha="abc", prompt="payload",
                       created_at=storage.iso(time.time()), status=status, claimed_by=claim)
    monkeypatch.setattr(db, "list_tasks_by_status", lambda *_: pytest.fail("loaded all task payloads"))
    assert m._storage_active_count() == 3
    assert m._storage_active_count("wait") == 3
    assert m._storage_active_count("claimed") == 2


@pytest.mark.parametrize("dependency", ["none", "revoked", "run_anyway"])
def test_deferred_checkout_retry_survives_restart(git_repo, make_manager, monkeypatch, dependency):
    from app.task_manager import git
    first = make_manager(default_auto_retry=True, default_max_retries=2, retry_backoff_seconds=(3600,))
    original = git.create_worktree
    calls = []

    async def transient(*args, **kwargs):
        calls.append(args[-1])
        if len(calls) == 1:
            raise git.GitError("fatal: Unable to create '/r/.git/index.lock': File exists.")
        return await original(*args, **kwargs)

    async def scenario():
        deps = []
        if dependency != "none":
            parent = await first.create_task(repository=str(git_repo), prompt="ok")
            await wait_for(lambda: first.get(parent["id"])["task_outcome"] == "success")
            deps = [parent["id"]]
            if dependency == "run_anyway":
                first.override_completion(parent["id"], "blocked", "requires work", False)
        monkeypatch.setattr(git, "create_worktree", transient)
        with launch_guard(first.settings.home, exclusive=True):
            task = await first.create_task(repository=str(git_repo), prompt="ok", depends_on=deps)
            if dependency == "run_anyway":
                await first.run_anyway(task["id"])
        assert task["worktree_pending"] and not Path(task["worktree"]).exists()
        first._tick_queue()
        tid = task["id"]
        await wait_for(lambda: first.get(tid)["status"] == "retry_wait")
        before = first.get(tid)
        if dependency == "revoked":
            first.override_completion(parent["id"], "blocked", "requires work", False)
        await first.shutdown()
        second = make_manager()
        try:
            assert second.recover() == []
            assert second.get(tid)["status"] == "retry_wait"
            assert second.get(tid)["next_retry_at"] == before["next_retry_at"]
            second._tick_retries()
            assert len(calls) == 1
            assert second._start_retry(tid) and not second._start_retry(tid)
            if dependency == "revoked":
                assert second.get(tid)["status"] == "waiting_dependencies"
                assert not Path(task["worktree"]).exists() and len(calls) == 1
                second.override_completion(parent["id"], "success", "reviewed", True)
                second._evaluate_one(tid)
                second._tick_queue()
            if dependency == "run_anyway":
                assert json.loads(second.get(tid)["pending_turn"])["ignore_dependencies"]
            await wait_for(lambda: second.get(tid)["status"] == "completed")
            assert calls == [task["base_sha"]] * 2
            assert len(second.db.list_attempts(tid)) == 2
        finally:
            await second.shutdown()
    asyncio.run(scenario())


def test_legacy_retry_crash_after_checkout_keeps_dependency_gate(git_repo, make_manager, monkeypatch):
    first = make_manager(default_auto_retry=True, default_max_retries=3, retry_backoff_seconds=(3600,))

    async def scenario():
        parent = await first.create_task(repository=str(git_repo), prompt="ok")
        await wait_for(lambda: first.get(parent["id"])["task_outcome"] == "success")
        with launch_guard(first.settings.home, exclusive=True):
            child = await first.create_task(repository=str(git_repo), prompt="ok", depends_on=[parent["id"]])
            tid = child["id"]
            pending = json.loads(child["pending_turn"])
            pending.pop("first_launch", None)
            pending["trigger"] = "auto_retry"
            first.db.update_task(tid, pending_turn=json.dumps(pending))

        async def crash(task):
            raise asyncio.CancelledError()

        monkeypatch.setattr(first.autopilot, "preflight_execution", crash)
        first._tick_queue()
        await wait_for(lambda: tid not in first._jobs and not first.get(tid)["worktree_pending"])
        assert first.get(tid)["status"] == "starting"
        first.override_completion(parent["id"], "blocked", "requires work", False)
        await first.shutdown()
        second = make_manager()
        try:
            second.recover()
            assert second._start_retry(tid)
            assert second.get(tid)["status"] == "waiting_dependencies"
            assert not second.get(tid)["codex_thread_id"]
            second.override_completion(parent["id"], "success", "reviewed", True)
            second._evaluate_one(tid)
            second._tick_queue()
            await wait_for(lambda: second.get(tid)["status"] == "completed")
        finally:
            await second.shutdown()

    asyncio.run(scenario())


def test_shutdown_drains_slow_unsubmitted_checkout(git_repo, make_manager, monkeypatch):
    from app import task_manager
    m = make_manager(default_auto_retry=False, stop_grace_seconds=0)
    # Force the ordinary process drain deadline to expire before Git completes.
    monkeypatch.setattr(task_manager, "READER_DRAIN_SECONDS", -5)
    entered, release = asyncio.Event(), asyncio.Event()
    original = task_manager.git.create_worktree
    async def slow(*args):
        entered.set()
        await release.wait()
        await original(*args)
    monkeypatch.setattr(task_manager.git, "create_worktree", slow)

    async def scenario():
        with launch_guard(m.settings.home, exclusive=True):
            task = await m.create_task(repository=str(git_repo), prompt="ok")
        tid = task["id"]
        m._tick_queue()
        await asyncio.wait_for(entered.wait(), 5)
        shutdown = asyncio.create_task(m.shutdown())
        try:
            await wait_for(lambda: tid in m._stop_requested)
            await asyncio.sleep(0.1)
            assert not shutdown.done()
        finally:
            release.set()
            await shutdown
            await wait_for(lambda: tid not in m._jobs)
        assert m.get(tid)["status"] == "queued" and not m.get(tid)["worktree_pending"]
        assert not m.get(tid)["claimed_by"] and m.get(tid)["retry_count"] == 0
    asyncio.run(scenario())


def test_shutdown_preserves_unstarted_checkout(git_repo, make_manager):
    first = make_manager(default_auto_retry=True)

    async def scenario():
        with launch_guard(first.settings.home, exclusive=True):
            task = await first.create_task(repository=str(git_repo), prompt="ok")
        tid = task["id"]
        async with first._repo_locks[task["repository"]]:
            first._tick_queue()
            await wait_for(lambda: first.get(tid)["status"] == "starting")
            shutdown = asyncio.create_task(first.shutdown())
            await wait_for(lambda: tid in first._stop_requested)
        await shutdown
        second = make_manager()
        try:
            second.recover()
            waiting = second.get(tid)
            assert waiting["status"] == "queued" and not waiting["claimed_by"]
            assert waiting["worktree_pending"] and waiting["retry_count"] == 0
            assert waiting["pending_turn"] == task["pending_turn"]
            second._tick_queue()
            await wait_for(lambda: second.get(tid)["status"] == "completed")
            assert second.get(tid)["worktree"] == task["worktree"]
        finally:
            await second.shutdown()
    asyncio.run(scenario())


@pytest.mark.parametrize("action", ["shutdown", "stop", "redirect_on_restart", "branch", "replace", "head"])
def test_stop_during_git_add_keeps_completed_checkout(git_repo, make_manager, monkeypatch, action):
    from app.task_manager import git
    first = make_manager()
    entered, release = asyncio.Event(), asyncio.Event()
    original = git.create_worktree
    calls = []

    async def pause(repo, path, branch, sha):
        calls.append(branch)
        await original(repo, path, branch, sha)
        entered.set()
        await release.wait()

    monkeypatch.setattr(git, "create_worktree", pause)

    async def scenario():
        (git_repo / "nested").mkdir()
        (git_repo / "nested/file").touch()
        await git.run_git(git_repo, "add", "nested/file")
        await git.run_git(git_repo, "commit", "-qm", "add cwd")
        with launch_guard(first.settings.home, exclusive=True):
            task = await first.create_task(repository=str(git_repo), prompt="ok", cwd_subdir="nested")
        tid = task["id"]
        first._tick_queue()
        await asyncio.wait_for(entered.wait(), 5)
        if action == "stop":
            await first.stop(tid)
        shutdown = asyncio.create_task(first.shutdown())
        await wait_for(lambda: tid in first._stop_requested and first._shutting_down)
        release.set()
        await shutdown
        second = make_manager()
        try:
            second.recover()
            waiting = second.get(tid)
            assert not waiting["worktree_pending"] and waiting["retry_count"] == 0
            assert waiting["status"] == ("stopped" if action == "stop" else "queued")
            assert not waiting["codex_thread_id"]
            nested = Path(task["worktree"]) / "nested"
            if action == "redirect_on_restart":
                nested.rename(nested.with_name("saved"))
                nested.symlink_to(git_repo, target_is_directory=True)
            if action == "branch":
                await git.run_git(nested.parent, "switch", "-c", "user-branch")
            if action == "head":
                await git.run_git(nested.parent, "commit", "--allow-empty", "-qm", "user commit")
            if action == "replace":
                nested.parent.rename(nested.parent.with_name("saved-checkout"))
                nested.mkdir(parents=True)
            (nested.parent / "untracked.txt").write_text("keep")
            second._tick_queue()
            if action == "shutdown":
                await wait_for(lambda: second.get(tid)["status"] == "completed")
            elif action != "stop":
                await wait_for(lambda: tid not in second._jobs)
                assert second.get(tid)["status"] == "failed"
                assert not second.get(tid)["codex_thread_id"]
                if action == "redirect_on_restart":
                    assert nested.is_symlink() and (nested.with_name("saved") / "file").exists()
            else:
                assert second.get(tid)["status"] == "stopped"
            assert (nested.parent / "untracked.txt").read_text() == "keep"
            assert calls == [task["branch"]]
        finally:
            await second.shutdown()
    asyncio.run(scenario())


def test_stop_waiting_for_checkout_lock_is_terminal(git_repo, make_manager):
    m = make_manager(default_auto_retry=True)

    async def scenario():
        try:
            with launch_guard(m.settings.home, exclusive=True):
                task = await m.create_task(repository=str(git_repo), prompt="ok")
            tid = task["id"]
            async with m._repo_locks[task["repository"]]:
                m._tick_queue()
                await wait_for(lambda: m.get(tid)["status"] == "starting")
                await m.stop(tid)
            await wait_for(lambda: tid not in m._jobs)
            assert m.get(tid)["status"] == "stopped" and not Path(task["worktree"]).exists()
            assert m.get(tid)["retry_count"] == 0
        finally:
            await m.shutdown()
    asyncio.run(scenario())


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("change", ["branch", "commit", "stable"])
def test_immediate_checkout_loses_admission(git_repo, make_manager, monkeypatch, fake_codex_state, change, legacy):
    first = make_manager()
    checks = []
    def check(*args, **kwargs):
        checks.append(1)
        return {"can_start": len(checks) == 1, "reason": "full"}
    monkeypatch.setattr(first, "_storage_check", check)

    async def scenario():
        task = await first.create_task(repository=str(git_repo), prompt="ok")
        tid, wt = task["id"], Path(task["worktree"])
        assert wt.is_dir() and not task["worktree_pending"]
        assert first.get(tid)["status_detail"].startswith(WAIT_PREFIX)
        if legacy:
            pending = json.loads(first.db.get_task(tid)["pending_turn"])
            pending.pop("first_launch", None)
            first.db.update_task(tid, pending_turn=json.dumps(pending), checkout_pinned=0)
        await first.shutdown()
        if change == "branch":
            subprocess.run(["git", "-C", wt, "switch", "-qc", "unrelated"], check=True)
        elif change == "commit":
            subprocess.run(["git", "-C", wt, "commit", "--allow-empty", "-qm", "unrelated"], check=True)
        second = make_manager()
        try:
            second.recover()
            second._tick_queue()
            await wait_for(lambda: not second._jobs)
            done = second.get(tid)
            if change == "stable":
                assert done["status"] == "completed"
                # A later turn is expected to resume on top of changed HEAD.
                subprocess.run(["git", "-C", wt, "commit", "--allow-empty", "-qm", "task result"], check=True)
                await second.send_instruction(tid, "more")
                await wait_for(lambda: not second._jobs)
                assert second.get(tid)["status"] == "completed"
                assert len((fake_codex_state / "invocations.jsonl").read_text().splitlines()) == 2
            else:
                assert done["status"] == "failed" and done["last_failure_kind"] == "git_invalid"
                assert not (fake_codex_state / "invocations.jsonl").exists()
        finally:
            await second.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["branch", "commit"])
def test_deferred_checkout_hook_cannot_change_first_launch(git_repo, make_manager, fake_codex_state, change):
    hook = git_repo / ".git/hooks/post-checkout"
    hook.write_text("#!/bin/sh\n" + ("git branch -m unrelated\n" if change == "branch"
                                   else "git commit --allow-empty -qm unrelated\n"))
    hook.chmod(0o755)
    m = make_manager()

    async def scenario():
        try:
            with launch_guard(m.settings.home, exclusive=True):
                task = await m.create_task(repository=str(git_repo), prompt="ok")
            assert task["worktree_pending"]
            m._tick_queue()
            await wait_for(lambda: not m._jobs)
            wt = task["worktree"]
            args = ["branch", "--show-current"] if change == "branch" else ["log", "-1", "--format=%s"]
            assert subprocess.check_output(["git", "-C", wt, *args], text=True).strip() == "unrelated"
            rejected = m.get(task["id"])
            assert rejected["status"] == "failed" and rejected["last_failure_kind"] == "git_invalid"
            assert rejected["worktree_pending"] and rejected["retry_count"] == 0
            assert not (fake_codex_state / "invocations.jsonl").exists()
        finally:
            await m.shutdown()
    asyncio.run(scenario())


def test_capacity_lost_while_waiting_for_checkout_lock(git_repo, make_manager, monkeypatch, fake_codex_state):
    from app.task_manager import git
    m = make_manager(max_concurrent=2)
    original = git.create_worktree
    checkouts = []
    free = [True]
    monkeypatch.setattr(m, "_storage_check", lambda *a, **kw: {"can_start": free[0], "reason": "full"})

    async def consume(repo, wt, *args):
        checkouts.append(str(wt))
        await original(repo, wt, *args)
        free[0] = False

    monkeypatch.setattr(git, "create_worktree", consume)

    async def scenario():
        try:
            with launch_guard(m.settings.home, exclusive=True):
                tasks = [await m.create_task(repository=str(git_repo), prompt="ok") for _ in range(2)]
            m._tick_queue()
            assert len(m._jobs) == 2
            await wait_for(lambda: not m._jobs)
            assert len(checkouts) == 1
            other, = [m.get(t["id"]) for t in tasks if t["worktree"] not in checkouts]
            assert other["status"] == "queued" and not other["claimed_by"]
            assert other["worktree_pending"] and other["retry_count"] == 0
            created, = [m.get(t["id"]) for t in tasks if t["worktree"] in checkouts]
            assert created["status"] == "queued" and not created["claimed_by"]
            assert not created["worktree_pending"] and created["retry_count"] == 0
            assert created["status_detail"].startswith(WAIT_PREFIX)
            assert not (fake_codex_state / "invocations.jsonl").exists()
            free[0] = True
            m._tick_queue()
            await wait_for(lambda: not m._jobs)
            assert not free[0] and len(checkouts) == 2
            assert m.get(other["id"])["status"] == "queued"
            assert not m.get(other["id"])["worktree_pending"]
            free[0] = True
            m._tick_queue()
            await wait_for(lambda: all(m.get(t["id"])["status"] == "completed" for t in tasks))
            assert sorted(checkouts) == sorted(t["worktree"] for t in tasks)
            assert len((fake_codex_state / "invocations.jsonl").read_text().splitlines()) == 2
        finally:
            await m.shutdown()
    asyncio.run(scenario())


@pytest.mark.parametrize("mismatch", [False, True, "initializing", "no_index", "redirect"])
def test_completed_deferred_checkout_reconciles_without_recreating(git_repo, make_manager, monkeypatch, mismatch):
    from app.task_manager import git
    first = make_manager(default_auto_retry=True, default_max_retries=2, retry_backoff_seconds=(3600,))
    original = git.create_worktree
    calls = []
    if mismatch == "redirect":
        import subprocess
        (git_repo / "nested").mkdir()
        (git_repo / "nested/file").touch()
        subprocess.check_call(["git", "-C", git_repo, "add", "nested/file"])
        subprocess.check_call(["git", "-C", git_repo, "commit", "-qm", "add subdirectory"])

    async def crash(repo, path, branch, sha):
        calls.append(branch)
        await original(repo, path, "unrelated" if mismatch is True else branch, sha)
        if mismatch == "initializing":
            await git.run_git(repo, "worktree", "lock", "--reason", "initializing", str(path))
        if mismatch == "no_index":
            _, directory, _ = await git.run_git(path, "rev-parse", "--absolute-git-dir")
            (Path(directory.strip()) / "index").rename(Path(directory.strip()) / "index.lock")
        if mismatch == "redirect":
            (Path(path) / "nested").rename(Path(path) / "saved-dir")
            (Path(path) / "nested").symlink_to(git_repo, target_is_directory=True)
            await git.run_git(path, "add", "nested")
        (Path(path) / "saved.txt").write_text("preserve")
        raise asyncio.CancelledError()

    monkeypatch.setattr(git, "create_worktree", crash)

    async def scenario():
        with launch_guard(first.settings.home, exclusive=True):
            task = await first.create_task(repository=str(git_repo), prompt="ok",
                                           cwd_subdir="nested" if mismatch == "redirect" else "")
        tid = task["id"]
        first._tick_queue()
        await wait_for(lambda: tid not in first._jobs)
        assert first.get(tid)["worktree_pending"] and len(calls) == 1
        await first.shutdown()
        second = make_manager()
        try:
            second.recover()
            assert second._start_retry(tid)
            await wait_for(lambda: tid not in second._jobs)
            assert calls == [task["branch"]]
            done = second.get(tid)
            assert done["status"] == ("failed" if mismatch else "completed")
            assert bool(done["worktree_pending"]) == bool(mismatch)
            assert (Path(task["worktree"]) / "saved.txt").read_text() == "preserve"
        finally:
            await second.shutdown()
    asyncio.run(scenario())


def test_concurrent_checkout_policy_migration(tmp_path, monkeypatch):
    import sqlite3
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from app import database

    path = tmp_path / "legacy.db"
    with monkeypatch.context() as patch:
        patch.setattr(database, "TASK_MIGRATIONS", [
            m for m in database.TASK_MIGRATIONS if m[0] != "checkout_pinned"])
        db = database.Database(path)
        db.set_setting("artifact_gc.auto_delete", "true")
        db.close()
    barrier = threading.Barrier(2)
    connect = sqlite3.connect

    class Connection(sqlite3.Connection):
        def execute(self, sql, *args):
            rows = super().execute(sql, *args)
            if sql == "PRAGMA table_info(tasks)" and not self.in_transaction:
                # Hold both unreserved readers after they see the old schema.
                rows = list(rows)
                barrier.wait(timeout=5)
            return rows

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Connection, **kw))

    def migrate():
        db = database.Database(path)
        try:
            assert db.get_settings("artifact_gc.")["artifact_gc.auto_delete"] == "false"
            assert db._conn.execute("SELECT checkout_pinned FROM tasks").fetchall() == []
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as threads:
        futures = [threads.submit(migrate) for _ in range(2)]
        for future in futures:
            future.result()
