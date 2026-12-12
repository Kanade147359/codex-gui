"""Run a disposable GC acceptance check with real Git, SQLite and process observation.

Run from the checkout with python -m tools.check_storage_gc. Never enable deletion.
"""
import argparse
import hashlib
import json
import os
import subprocess
import tempfile
import time
from collections import Counter
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from app.artifact_gc import ArtifactGC, DAY, iso
from app.build_environment import BuildEnvironment
from app.config import Settings
from app.database import Database
from app.gc_processes import inspect_usage
from app.storage import TemporaryCollector


def snapshot(settings):
    return {path: (path.stat().st_ino, path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).digest())
            for root in (settings.worktrees_dir, settings.home / "tmp")
            for path in root.rglob("*") if path.is_file()}


def check(settings, db, *, expect_incomplete=False):
    repo = settings.home / "repo"

    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()

    repo.mkdir()
    git("init", "-q", "-b", "main")
    (repo / "README.md").write_text("original")
    (repo / ".gitignore").write_text("target/\n")
    (repo / "Cargo.toml").write_text('[package]\nname="demo"\nversion="0.1.0"\n')
    git("add", ".")
    git("commit", "-qm", "fixture")
    sha = git("rev-parse", "HEAD")
    build = BuildEnvironment(settings)
    expected = {}
    output = "target/debug/deps/libdemo.rlib"
    for name, reason in {
        "idle": None, "running": "task_active_or_waiting", "open": "worktree_process_active",
        "required": "explicit_artifact", "source": "source_in_artifact",
        "database": "protected_content", "keep": "explicit_keep",
    }.items():
        wt = settings.worktrees_dir / name
        git("worktree", "add", "-qb", name, str(wt), sha)
        (wt / "README.md").write_text("uncommitted")
        target = wt / "target"
        (target / "debug/deps").mkdir(parents=True)
        (target / ".rustc_info.json").write_text("{}")
        (wt / output).write_bytes(b"x" * 8192)
        if name in {"source", "database", "keep"}:
            (target / {"source": "saved.rs", "database": "state.db", "keep": ".codex-gui-keep"}[name]).touch()
        active = name == "running"
        db.create_task(id=name, name=name, repository=str(repo), worktree=str(wt), branch=name,
                       base_ref="main", base_sha=sha, prompt="fixture", created_at=iso(time.time()),
                       finished_at=None if active else iso(time.time()), status="running" if active else "completed",
                       task_outcome="incomplete" if active else "success",
                       completion_contract=json.dumps({"required_paths": [output] if name == "required" else []}))
        expected[str(target)] = reason
        if name in {"idle", "running"}:
            task = build.prepare(dict(id=name, worktree=str(wt), sandbox="workspace-write"))
            scratch = Path(task["build_env"]["TMPDIR"])
            (scratch / "scratch.bin").write_bytes(b"keep")
            expected[str(scratch)] = "active_or_pending_owner" if active else None
    orphan = build.tmp_root / "unowned"
    orphan.mkdir()
    (build.owner_root / "unowned.json").write_text(json.dumps({"version": 1, "task_id": "idle"}))
    expected[str(orphan)] = "invalid_temp_owner"

    gc = ArtifactGC(settings.home, db, TemporaryCollector(settings.home, db).collect)
    before = snapshot(settings)
    tasks = db.list_tasks()
    protections = db.gc_tasks()
    roots = [settings.worktrees_dir / key for key in ("idle", "open")]
    # Advance only this test process's clock to exercise retention with real inode ctimes.
    with (roots[1] / output).open("rb"), patch("time.time", return_value=time.time() + 10 * DAY):
        observation = inspect_usage(roots)
        report = gc.run(dry_run=True)
    rows = {row["path"]: row for row in report["items"]}
    actual = {key for key, row in rows.items() if row["candidate"]}
    wanted = {key for key, reason in expected.items() if reason is None}
    print("Probe [idle, open]", observation["source"], "busy", observation["busy"],
          "unknown", observation["unknown"], dict(Counter(e["reason"] for e in observation["errors"])))
    print("Rows", len(rows), "candidates", len(actual), "released bytes", report["released_bytes"],
          "exclusions", report["excluded_reasons"])
    if (gc.settings()["auto_delete"] or not report["dry_run"] or report["released_bytes"]
            or len(db.gc_history_metadata()) != 1
            or snapshot(settings) != before or db.list_tasks() != tasks or db.gc_tasks() != protections
            or db._conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok"):
        raise RuntimeError("Dry Run preservation failed")
    print("Unchanged files", len(before), "unchanged tasks", len(tasks), "SQLite integrity ok")
    if (report["status"] != "completed" or report["discovery_errors"] or rows.keys() != expected.keys()
            or len(report["items"]) != len(expected)
            or actual - wanted or any(row["candidate"] and row["reasons"] for row in rows.values())):
        raise RuntimeError("Unexpected GC inventory or unsafe candidate")
    if expect_incomplete:
        if (not observation["unknown"] or observation["busy"] != [1] or actual
                or not report["excluded_reasons"].get("process_inspection_unavailable")):
            raise RuntimeError("Expected an incomplete observation, a detected FD and no candidates")
        print("Incomplete visibility prevented collection. Host acceptance remains unverified.")
        return
    if observation["unknown"] or report["excluded_reasons"].get("process_inspection_unavailable"):
        raise SystemExit("INCONCLUSIVE: process visibility incomplete. Keep deletion disabled.")
    if (observation["busy"] != [1] or actual != wanted or report["candidate_count"] != len(wanted)
            or any(reason and reason not in rows[key]["reasons"] for key, reason in expected.items())):
        raise RuntimeError("Candidate set or protection reason mismatch")
    print("Matched both idle candidates and all eight protected entries")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expect-incomplete", action="store_true",
                        help="Negative control for isolated PID namespaces only")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="storage-check-") as directory:
        settings = Settings(home=Path(directory).resolve(), build_cache_enabled=False)
        settings.ensure_dirs()
        # Ignore inherited repository selectors, global hooks and signing settings.
        for key in list(os.environ):
            if key.startswith("GIT_"):
                del os.environ[key]
        os.environ.update(HOME=str(settings.home), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                          GIT_AUTHOR_NAME="fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
                          GIT_COMMITTER_NAME="fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid")
        with closing(Database(settings.db_path)) as database:
            check(settings, database, expect_incomplete=args.expect_incomplete)
