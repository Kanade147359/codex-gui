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

from .artifact_gc import (DATABASE_SUFFIXES, DAY, SOURCE_SUFFIXES, TERMINAL, check_mounts, check_removal_path,
                          RemovalPlan, Scanner, collect_verified, has_keep, iso, overlaps, plain_path, process_usage,
                          removal_batch, remove_verified, sqlite_header, task_times)
from .build_environment import matches_scratch_generation

GIB = 1024 ** 3
WAIT_PREFIX = "Waiting for storage: "


class CheckoutDeferred(Exception):
    """The checkout or launch could not proceed at this time."""

    def __init__(self, reason, *, storage_pressure=False):
        super().__init__(reason)
        self.storage_pressure = storage_pressure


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
                 ("Task temporary files", self.settings.home / "tmp" / "tasks"),
                 ("Temporary directory ownership", self.settings.home / "tmp" / "owners")]
        if self.settings.build_cache_enabled:
            cache = self.settings.home / "build-cache"
            paths.extend((("Compiler cache", cache), ("sccache", cache / "sccache"),
                          ("ccache", cache / "ccache"), ("ccache shims", cache / "ccache-bin")))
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
        tasks = self.db.gc_tasks()
        if next((task for task in tasks if task["id"] == owner["id"]), None) != owner:
            raise ValueError("owner_changed_during_temp_inspection")
        scanner = Scanner(self.home, tasks)
        _, errors = scanner.discover()
        if errors or not Path(owner["worktree"]).is_dir():
            raise ValueError("worktree_reference_inspection_unavailable")
        return scanner.inventory.refers_to(path), scanner.inventory

    def _inspect(self, path, task, retention_days, now, snapshot, *, plan=None, preview=None):
        row = {"path": str(path), "kind": "managed_tmp", "task_ids": [path.name], "bytes": 0,
               "candidate": False, "reasons": [], "last_used_at": None, "size_complete": True}
        reasons = row["reasons"]
        try:
            if path.parent != self.root or not plain_path(path) or not path.is_dir() or path.is_mount():
                raise ValueError("unmanaged_or_symlink_temp")
            check_mounts(path, self.root)
            check_removal_path(path, self.root)
            marker = self.owners / (path.name + ".json")
            if not plain_path(marker):
                raise ValueError("invalid_temp_owner")
            fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_size > 16384 or info.st_uid != os.getuid()
                        or info.st_nlink != 1 or info.st_mode & 0o022 or info.st_mode & 0o600 != 0o600):
                    raise ValueError("invalid_temp_owner")
                owner = json.loads(os.read(fd, 16385))
            finally:
                os.close(fd)
            identity = path.stat()
            if (not isinstance(owner, dict) or "retired" in owner or not task
                    or owner.get("task_id") != task["id"] or owner.get("task_id") != path.name
                    or owner.get("worktree") != task["worktree"] or owner.get("path") != str(path)
                    or owner.get("device") != identity.st_dev or owner.get("inode") != identity.st_ino
                    or not matches_scratch_generation(path, owner)):
                raise ValueError("invalid_temp_owner")
            row["identity"] = [identity.st_dev, identity.st_ino]
            if identity.st_uid != os.getuid():
                raise ValueError("invalid_temp_owner")
            if task.get("worktree_removed"):
                reasons.append("removed_owner_manual_review")
            if task.get("worktree_pending"):
                reasons.append("unconfirmed_checkout")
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
            protected = {Path(task["worktree"]), path, self.root, self.root.parent}
            if any(has_keep(parent) for parent in protected):
                reasons.append("keep_marker")
            if plan is not None:
                plan.protected = protected
                plan.probe = self.probe
                plan.roots = {path, Path(task["worktree"])}
            busy, unknown = snapshot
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
                        if info.st_mode & 0o022 and not stat.S_ISLNK(info.st_mode):
                            reasons.append("shared_removal_path")
                        if stat.S_ISDIR(info.st_mode) and info.st_mode & 0o700 != 0o700:
                            reasons.append("nonwritable_removal_path")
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
                            elif not unknown and info.st_uid == os.getuid() and sqlite_header(entry_path, info):
                                reasons.append("database")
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
            if not reasons and not unknown and not roots.intersection(busy):
                if preview is None:
                    referenced, inventory = self._worktree_refers_to(path, task)
                else:
                    if "inventory" not in preview:
                        preview["inventory"] = None  # A failed walk excludes the entire preview.
                        _, preview["inventory"] = self._worktree_refers_to(path, task)
                    inventory = preview["inventory"]
                    if inventory is None or not Path(task["worktree"]).is_dir():
                        raise ValueError("worktree_reference_inspection_unavailable")
                    referenced = inventory.refers_to(path)
                inventory.bind_git(Path(task["worktree"]), task, preview=plan is None)
                if plan is not None:
                    plan.inventory = inventory
                if referenced:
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
        # Build the entire preview before any mutations. Destructive checks
        # below never reuse the preview inventory.
        roots = {root for path in paths if path.name in tasks
                 for root in (path, Path(tasks[path.name]["worktree"]))}
        snapshot = self.probe(roots) if roots else (set(), True)
        preview = {}
        report["items"] = [self._inspect(path, tasks.get(path.name), retention_days, now, snapshot,
                                         preview=preview) for path in paths]
        for row in ([] if dry_run else removal_batch(report)):
            path = Path(row["path"])
            config = self.db.get_settings("artifact_gc.")
            inventory = self.db.gc_tasks()
            current = {task["id"]: task for task in inventory}.get(path.name)
            days = int(config.get("artifact_gc.retention_days", "5"))
            plan = RemovalPlan(path)
            check = self._inspect(path, current, days, time.time(), snapshot, plan=plan)
            if (days != retention_days or config.get("artifact_gc.auto_delete") != "true" or not check["candidate"]
                    or check.get("identity") != row.get("identity")):
                row.update(candidate=False, reasons=check["reasons"] or ["changed_before_delete"])
                continue
            final_usage = self.probe({path, Path(current["worktree"])})
            if self.db.gc_tasks() != inventory:
                row.update(candidate=False, reasons=["changed_before_delete"])
                continue
            final_plan = RemovalPlan(path)
            final = self._inspect(path, current, days, time.time(), final_usage, plan=final_plan)
            if final != check or not plan.matches(final_plan):
                row.update(candidate=False, reasons=final["reasons"] or ["changed_before_delete"])
                continue
            try:
                if not collect_verified(self.db, inventory, days, plan, self.root, row["identity"], remove_verified):
                    row.update(candidate=False, reasons=["changed_before_delete"])
                    continue
                row["deleted"] = True
                report["released_bytes"] += check["bytes"]
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
                row.update(candidate=False, reasons=[f"delete_failed: {error}"])
                report.update(status="partial", released_bytes_incomplete=True)
        report.update(total_bytes=sum(row["bytes"] for row in report["items"]),
                      candidate_bytes=sum(row["bytes"] for row in report["items"] if row["candidate"]),
                      candidate_count=sum(row["candidate"] for row in report["items"]),
                      size_complete=all(row["size_complete"] for row in report["items"]),
                      excluded_reasons=dict(Counter(reason for row in report["items"] for reason in row["reasons"])))
        return report
