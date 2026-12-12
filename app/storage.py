"""Disk admission and collection of explicitly owned task temporary directories.

Admission checks are deliberately cheap: no recursive scans in the scheduler or
task-list API. Collection runs under ArtifactGC's existing launch/collection gate.
"""
import json
import os
import shutil
import sqlite3
import stat
import time
from collections import Counter
from pathlib import Path

from .artifact_gc import (DATABASE_SUFFIXES, DAY, SOURCE_SUFFIXES, TERMINAL, check_mounts,
                          RemovalPlan, iso, overlaps, plain_path, process_usage, remove_verified, task_times)

GIB = 1024 ** 3
WAIT_PREFIX = "Waiting for storage: "


def disk_state(path):
    """Inspect the filesystem of a path that may not have been created yet."""
    requested = Path(path).absolute()
    current = requested
    try:
        while True:
            try:
                current.stat()
                break
            except FileNotFoundError:
                if current == current.parent or current.is_symlink():
                    raise
                current = current.parent
        usage = shutil.disk_usage(current)
        fs = os.statvfs(current)
        return {"path": str(requested), "free_bytes": usage.free, "total_bytes": usage.total,
                "used_bytes": usage.used, "device": current.stat().st_dev,
                "free_inodes": fs.f_favail if fs.f_files else None, "error": None}
    except (OSError, RuntimeError) as error:
        return {"path": str(requested), "free_bytes": None, "total_bytes": None,
                "used_bytes": None, "device": None, "free_inodes": None, "error": str(error)}


def ensure_startup_space(home):
    """A useful diagnostic before SQLite creates WAL/SHM files; keep the task budget separate."""
    state = disk_state(home)
    if (state["error"] or state["free_bytes"] < 32 * 1024 * 1024
            or (state["free_inodes"] is not None and state["free_inodes"] <= 0)):
        raise RuntimeError(f"Codex-GUI data directory cannot be written: {state['path']}. "
                           "Free at least 32 MiB and check free inodes/permissions before restarting. "
                           f"Available bytes: {state['free_bytes']}; {state['error'] or 'storage exhausted'}")


class StorageGuard:
    def __init__(self, settings):
        self.settings = settings

    def check(self, worktree=None, active_count=0):
        minimum = int(self.settings.storage_min_free_gib * GIB)
        reserve = int(self.settings.storage_task_reserve_gib * GIB)
        required = minimum + reserve * (max(0, active_count) + 1)
        paths = [("Data", self.settings.home),
                 ("Worktree", Path(worktree) if worktree else self.settings.worktrees_dir),
                 ("Task temporary files", self.settings.home / "tmp" / "tasks")]
        if self.settings.build_cache_enabled:
            cache = self.settings.home / "build-cache"
            paths.extend((("Compiler cache", cache), ("sccache", cache / "sccache"), ("ccache", cache / "ccache")))
        rows, reasons = [], []
        for label, path in paths:
            row = disk_state(path)
            row.update(label=label, required_bytes=required)
            exhausted = row["free_inodes"] is not None and row["free_inodes"] <= 0
            row["available"] = not row["error"] and row["free_bytes"] >= required and not exhausted
            rows.append(row)
            if not row["available"]:
                detail = row["error"] or ("no free inodes" if exhausted else
                                          f"{row['free_bytes'] / GIB:.2f} GiB free; {required / GIB:.2f} GiB needed")
                reason = f"{path}: {detail}"
                if not any(r["device"] == row["device"] and not r["available"] for r in rows[:-1]):
                    reasons.append(reason)
        return {"can_start": not reasons, "reason": "; ".join(reasons), "volumes": rows,
                "minimum_free_gib": self.settings.storage_min_free_gib,
                "reserve_per_task_gib": self.settings.storage_task_reserve_gib,
                "active_count": max(0, active_count)}

    def status(self, active_count=0):
        result = self.check(active_count=active_count)
        # Diagnostic only: task TMPDIR is redirected, so a full unrelated tmpfs
        # must not prevent cleanup or an otherwise safe task from being started.
        result["system_temporary"] = [disk_state(path) for path in ("/tmp", "/run/shm") if Path(path).exists()]
        return result


class TemporaryCollector:
    """Collect only GUI-created scratch directories with matching owner/inode records.

    Never adopt legacy /tmp or /run/shm files. A nested source checkout, database,
    explicit artifact or keep marker makes a directory ineligible.
    """
    def __init__(self, home, db, probe=None):
        self.home = Path(home).absolute()
        self.root = self.home / "tmp" / "tasks"
        self.owners = self.home / "tmp" / "owners"
        self.db = db
        self.probe = probe or process_usage

    def _worktree_refers_to(self, path, owner):
        """Check every managed source tree, including nested/ignored paths, without following links.

        Artifact discovery intentionally prunes compiler caches. Temporary storage
        can also be referenced from those caches, so this inventory cannot prune
        them. Unknown source state is never evidence that scratch is disposable.
        """
        tasks = self.db.gc_tasks()
        if next((task for task in tasks if task["id"] == owner["id"]), None) != owner:
            raise ValueError("owner_changed_during_temp_inspection")
        managed = self.home / "worktrees"
        roots = {}
        for task in tasks:
            worktree = Path(task["worktree"])
            if worktree == managed or not worktree.is_relative_to(managed) or not plain_path(worktree):
                raise ValueError("worktree_reference_inspection_unavailable")
            try:
                info = worktree.lstat()
            except FileNotFoundError:
                if task["id"] != owner["id"] and (task.get("worktree_removed") or task.get("worktree_pending")):
                    continue  # Explicitly removed / not-yet-created sources cannot currently refer to scratch.
                raise ValueError("worktree_reference_source_missing")
            if not stat.S_ISDIR(info.st_mode) or worktree.is_mount():
                raise ValueError("worktree_reference_inspection_unavailable")
            check_mounts(worktree, managed)
            roots[worktree] = (info.st_dev, info.st_ino)
        visited = set()
        def onerror(error):
            raise error
        for worktree in sorted(roots, key=lambda root: len(root.parts)):
            for current, dirs, files in os.walk(worktree, followlinks=False, onerror=onerror):
                current = Path(current)
                if current in visited:
                    dirs[:] = []
                    continue
                if not plain_path(current):
                    raise ValueError("worktree_reference_source_changed")
                visited.add(current)
                for name in dirs + files:
                    entry = current / name
                    info = entry.lstat()
                    if stat.S_ISLNK(info.st_mode):
                        if overlaps(entry.resolve(strict=True), path):
                            return True
                        if name in dirs:
                            dirs.remove(name)
                    elif stat.S_ISDIR(info.st_mode):
                        if entry.is_mount() or info.st_dev != roots[worktree][0]:
                            raise ValueError("worktree_reference_mount_uninspected")
                        if name == ".git":
                            dirs.remove(name)
            info = worktree.lstat()
            if roots[worktree] != (info.st_dev, info.st_ino) or not stat.S_ISDIR(info.st_mode):
                raise ValueError("worktree_reference_source_changed")
        return False

    def _inspect(self, path, task, retention_days, now, snapshot, *, plan=None):
        row = {"path": str(path), "kind": "managed_tmp", "task_ids": [path.name], "bytes": 0,
               "candidate": False, "reasons": [], "last_used_at": None, "size_complete": True}
        reasons = row["reasons"]
        try:
            if path.parent != self.root or not plain_path(path) or not path.is_dir() or path.is_mount():
                raise ValueError("unmanaged_or_symlink_temp")
            check_mounts(path, self.root)
            marker = self.owners / (path.name + ".json")
            if not plain_path(marker):
                raise ValueError("invalid_temp_owner")
            fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_size > 16384 or info.st_uid != os.getuid()
                        or info.st_nlink != 1 or info.st_mode & 0o022):
                    raise ValueError("invalid_temp_owner")
                owner = json.loads(os.read(fd, 16385))
            finally:
                os.close(fd)
            identity = path.stat()
            if (not isinstance(owner, dict) or owner.get("version") != 1 or not task
                    or owner.get("task_id") != task["id"] or owner.get("task_id") != path.name
                    or owner.get("worktree") != task["worktree"] or owner.get("path") != str(path)
                    or owner.get("device") != identity.st_dev or owner.get("inode") != identity.st_ino):
                raise ValueError("invalid_temp_owner")
            row["identity"] = [identity.st_dev, identity.st_ino]
            if identity.st_uid != os.getuid():
                raise ValueError("invalid_temp_owner")
            if task.get("worktree_removed"):
                reasons.append("removed_owner_manual_review")
            if plan is not None:
                plan.record(path, identity)
                plan.owner = (marker, plan.owner_signature(info))
            if task["status"] not in TERMINAL or task.get("completion_pending") or task.get("gc_pending_work"):
                reasons.append("active_or_pending_owner")
            if task.get("task_outcome") == "needs_review":
                reasons.append("needs_review")
            latest = max(task_times(task))
            contract = json.loads(task.get("completion_contract") or "{}")
            if not isinstance(contract, dict):
                raise ValueError("invalid_completion_contract")
            for key in ("required_paths", "required_changed_paths"):
                for value in contract.get(key, []):
                    artifact = Path(value)
                    if not artifact.is_absolute():
                        artifact = Path(task["worktree"]) / artifact
                    if overlaps(artifact.resolve(), path):
                        reasons.append("explicit_artifact")
            if (Path(task["worktree"]) / ".codex-gui-keep").exists():
                reasons.append("keep_marker")
            for parent in (path, self.root, self.root.parent):
                if (parent / ".codex-gui-keep").exists():
                    reasons.append("keep_marker")
            seen = set()
            def walk(directory):
                nonlocal latest
                with os.scandir(directory) as entries:
                    children = list(entries)
                    names = {entry.name for entry in children}
                    if "HEAD" in names and ("objects" in names or "commondir" in names):
                        reasons.append("git_metadata")
                    for entry in children:
                        entry_path = Path(entry.path)
                        info = entry.stat(follow_symlinks=False)
                        if plan is not None:
                            plan.record(entry_path, info)
                        if info.st_uid != os.getuid():
                            reasons.append("unknown_file_owner")
                        if entry.name == ".codex-gui-keep":
                            reasons.append("keep_marker")
                        if entry.name in {".git", ".hg", ".svn", "Cargo.toml", "pyproject.toml", "package.json", "CMakeLists.txt", "Kbuild", "Makefile"}:
                            reasons.append("source_or_build_project")
                        if entry_path.suffix.lower() in SOURCE_SUFFIXES:
                            reasons.append("source_or_build_project")
                        if entry.name.lower().endswith(DATABASE_SUFFIXES + ("-wal", "-shm", "-journal")):
                            reasons.append("database")
                        if stat.S_ISLNK(info.st_mode):
                            reasons.append("symlink_content")
                        elif info.st_dev != identity.st_dev or entry_path.is_mount():
                            reasons.append("mount_content")
                            row["size_complete"] = False
                        elif stat.S_ISDIR(info.st_mode):
                            walk(entry_path)
                        elif stat.S_ISREG(info.st_mode):
                            if info.st_nlink != 1:
                                reasons.append("hardlinked_content")
                            inode = (info.st_dev, info.st_ino)
                            if inode not in seen:
                                row["bytes"] += info.st_blocks * 512
                                seen.add(inode)
                            latest = max(latest, info.st_atime, info.st_mtime, info.st_ctime)
                        else:
                            reasons.append("special_file")
            walk(path)
            row["last_used_at"] = iso(latest) if latest else None
            if latest > now - retention_days * DAY:
                reasons.append("within_retention")
            # Do not inventory all worktrees per scratch directory when
            # the shared process observation already rules out collection.
            roots = {path, Path(task["worktree"])}
            busy, unknown = snapshot
            if not reasons and not unknown and not roots.intersection(busy):
                if self._worktree_refers_to(path, task):
                    reasons.append("referenced_by_worktree")
            if unknown:
                reasons.append("process_inspection_unavailable")
            if roots.intersection(busy):
                reasons.append("process_in_use")
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as error:
            reasons.append(str(error) or "temp_inspection_failed")
            row["size_complete"] = False
        row["reasons"] = sorted(set(reasons))
        row["candidate"] = not row["reasons"]
        return row

    def collect(self, dry_run, retention_days):
        now = time.time()
        report = {"items": [], "total_bytes": 0, "candidate_bytes": 0, "candidate_count": 0,
                  "released_bytes": 0, "excluded_reasons": {}, "discovery_errors": [], "status": "completed"}
        if not self.root.exists():
            return report
        if not plain_path(self.root) or self.root.is_mount():
            report["discovery_errors"].append({"path": str(self.root), "reason": "unmanaged_temp_root"})
            return report
        try:
            paths = list(self.root.iterdir())
        except OSError as error:
            report["discovery_errors"].append({"path": str(self.root), "reason": str(error)})
            return report
        tasks = {task["id"]: task for task in self.db.gc_tasks()}
        # Share only the preview observation. Each removal needs a fresh probe
        # after the final reference inventory and before the owner recheck.
        roots = {root for path in paths if path.name in tasks
                 for root in (path, Path(tasks[path.name]["worktree"]))}
        snapshot = self.probe(roots) if roots else (set(), True)
        for path in paths:
            row = self._inspect(path, tasks.get(path.name), retention_days, now, snapshot)
            report["items"].append(row)
            if dry_run or not row["candidate"]:
                continue
            config = self.db.get_settings("artifact_gc.")
            inventory = self.db.gc_tasks()
            current = {task["id"]: task for task in inventory}.get(path.name)
            days = int(config.get("artifact_gc.retention_days", "5"))
            plan = RemovalPlan(path)
            check = self._inspect(path, current, days, time.time(), snapshot, plan=plan)
            if (config.get("artifact_gc.auto_delete") != "true" or not check["candidate"]
                    or check.get("identity") != row.get("identity")):
                row.update(candidate=False, reasons=check["reasons"] or ["changed_before_delete"])
                continue
            final_usage = self.probe({path, Path(current["worktree"])})
            if self.db.gc_tasks() != inventory:
                row.update(candidate=False, reasons=["changed_before_delete"])
                continue
            final_plan = RemovalPlan(path)
            final = self._inspect(path, current, days, time.time(), final_usage, plan=final_plan)
            if final != check or plan.entries != final_plan.entries or plan.owner != final_plan.owner:
                row.update(candidate=False, reasons=final["reasons"] or ["changed_before_delete"])
                continue
            try:
                with self.db.gc_delete_guard():
                    latest_config = self.db.get_settings("artifact_gc.")
                    if (self.db.gc_tasks() != inventory or latest_config.get("artifact_gc.auto_delete") != "true"
                            or latest_config.get("artifact_gc.retention_days", "5") != str(days)):
                        row.update(candidate=False, reasons=["changed_before_delete"])
                        continue
                    remove_verified(path, self.root, row["identity"], plan=plan)
                row["deleted"] = True
                report["released_bytes"] += check["bytes"]
            except (OSError, ValueError, sqlite3.Error) as error:
                row.update(candidate=False, reasons=[f"delete_failed: {error}"])
                report.update(status="partial", released_bytes_incomplete=True)
        report.update(total_bytes=sum(row["bytes"] for row in report["items"]),
                      candidate_bytes=sum(row["bytes"] for row in report["items"] if row["candidate"]),
                      candidate_count=sum(row["candidate"] for row in report["items"]),
                      size_complete=all(row["size_complete"] for row in report["items"]),
                      excluded_reasons=dict(Counter(reason for row in report["items"] for reason in row["reasons"])))
        return report
