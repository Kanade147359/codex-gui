"""Conservative build-cache collection. The standalone command is read-only, including its DB connection.

python -m app.artifact_gc --home /path/to/codex-gui --output /tmp/gc-report.json
"""
import argparse
import fcntl
import json
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import contextmanager, nullcontext
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from .gc_processes import _mounts, last_observation, process_usage

DAY = 86400
TERMINAL = {"completed", "failed", "stopped", "blocked"}
TASK_SNAPSHOT_SQL = """SELECT t.*, EXISTS (
    SELECT 1 FROM scheduled_instructions s WHERE s.task_id = t.id
    AND s.status IN ('waiting_dependencies', 'waiting_thread', 'ready', 'running', 'blocked')
) AS gc_pending_work, (
    SELECT json_group_array(r.relative_path) FROM artifact_requests r
    WHERE r.source_task_id = t.id AND r.attachment_id IS NULL
) AS gc_pending_inputs FROM tasks t"""


SOURCE_SUFFIXES = {
    ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".m", ".mm", ".s", ".asm",
    ".rs", ".go", ".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".kt", ".swift", ".rb",
    ".sh", ".bash", ".zsh", ".sql", ".lua", ".php", ".zig", ".cs", ".scala", ".vue",
}
DATABASE_SUFFIXES = tuple(ext + suffix for ext in (".db", ".sqlite", ".sqlite3")
                          for suffix in ("", "-wal", "-shm", "-journal"))


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def stamp(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).timestamp()
    except (ValueError, TypeError):
        return None


def task_times(task):
    times = []
    for key in ("finished_at", "started_at", "last_turn_at"):
        value = task.get(key)
        if value is None and key != "finished_at":
            continue
        parsed = stamp(value) if isinstance(value, str) else None
        if parsed is None:
            raise ValueError("unknown_task_last_use" if key != "finished_at" else "unknown_finish_time")
        times.append(parsed)
    return times


def overlaps(a, b):
    a, b = str(a), str(b)
    return a == b or a.startswith(b.rstrip("/") + "/") or b.startswith(a.rstrip("/") + "/")


def check_mounts(path, root):
    """is_mount() misses Linux bind mounts backed by the same device."""
    if sys.platform.startswith("linux"):
        for _, _, mountpoint in _mounts(Path("/proc/self")):
            if Path(mountpoint).is_relative_to(root) and overlaps(path, mountpoint):
                raise ValueError("mount_or_shared_directory")


def plain_path(path):
    """No symlink component, mount crossing, or lexical escape, including the managed root."""
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        return False
    try:
        for part in (path, *path.parents):
            if part.is_symlink():
                return False
        return path.resolve() == path
    except (OSError, RuntimeError):
        return False


def git(root, *args):
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
         "-C", str(root), *args], capture_output=True, timeout=30,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"})
    if result.returncode:
        raise ValueError("git_check_failed")
    return result.stdout.decode(errors="surrogateescape").strip()


def metadata_text(path, *, first_line=False):
    """Read build evidence without making the collector itself refresh retention."""
    if not hasattr(os, "O_NOATIME"):
        raise ValueError("metadata_inspection_unavailable")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NOATIME | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("invalid_build_metadata")
        text = source.readline(1024 * 1024 + 1) if first_line else source.read(1024 * 1024 + 1)
    if len(text) > 1024 * 1024:
        raise ValueError("build_metadata_too_large")
    return text


KBUILD_MARKERS = ("Makefile", ".config", "include/config/auto.conf", "include/generated/autoconf.h")


def kbuild_source(output, owner):
    """Recognize only a local out-of-tree Linux build, without evaluating any Makefile."""
    try:
        if not plain_path(output):
            return None
        if any(not plain_path(output / name) or not (output / name).is_file() for name in KBUILD_MARKERS):
            return None
        lines = metadata_text(output / "Makefile").splitlines()
        if len(lines) not in (2, 3) or not lines[-1].startswith("include /") or not lines[-1].endswith("/Makefile"):
            return None
        source = Path(lines[-1][len("include "):-len("/Makefile")])
        if (not source.is_relative_to(owner) or source.is_relative_to(output) or not plain_path(source)
                or lines[0] != f"# Automatically generated by {source}/Makefile: don't edit"
                or (len(lines) == 3 and lines[1] != f"export KBUILD_OUTPUT = {output}")):
            return None
        if any(not plain_path(source / name) or not (source / name).is_file()
               for name in ("Makefile", "Kbuild", "scripts/Kbuild.include")):
            return None
        makefile = metadata_text(source / "Makefile")
        if (not all(re.search(rf"(?m)^{name}\s*=\s*\d+\s*$", makefile)
                    for name in ("VERSION", "PATCHLEVEL", "SUBLEVEL"))
                or "include $(srctree)/scripts/Kbuild.include" not in makefile):
            return None
        if (not re.search(r"(?m)^CONFIG_\w+=", metadata_text(output / ".config"))
                or not re.search(r"(?m)^CONFIG_\w+=", metadata_text(output / "include/config/auto.conf"))
                or not re.search(r"(?m)^#define CONFIG_\w+\s", metadata_text(output / "include/generated/autoconf.h"))):
            return None
        link = output / "source"
        if (link.exists() or link.is_symlink()) and (not link.is_symlink() or link.resolve() != source):
            return None
        if git(source, "rev-parse", "--show-toplevel") != git(output, "rev-parse", "--show-toplevel"):
            return None
        return source
    except (OSError, UnicodeError, ValueError, subprocess.SubprocessError):
        return None


def kbuild_file(path, output):
    """Only objects/standard archives with their own matching Kbuild command record."""
    def target(name):
        return name.endswith(".o") or name in {"built-in.a", "lib.a"}
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return False
        if target(path.name):
            record = path.with_name(f".{path.name}.cmd")
            if not stat.S_ISREG(record.lstat().st_mode):
                return False
            key, assignment, command = metadata_text(record, first_line=True).partition(":=")
            relative = path.relative_to(output).as_posix()
            return bool(assignment and command.strip() and key.strip() in {f"cmd_{relative}", f"savedcmd_{relative}"})
        if path.name.startswith(".") and path.name.endswith(".cmd"):
            counterpart = path.with_name(path.name[1:-len(".cmd")])
            return target(counterpart.name) and stat.S_ISREG(counterpart.lstat().st_mode)
        return False
    except (OSError, UnicodeError, ValueError):
        return False


def kbuild_directories(output):
    """Maximal object-only subtrees. The output root and every unknown file stay intact."""
    complete, nonempty, walked = {}, {}, []
    device = output.stat().st_dev
    def onerror(error):
        raise error
    for current, dirs, files in os.walk(output, followlinks=False, onerror=onerror):
        current = Path(current)
        children = [current / name for name in dirs]
        for name in list(dirs):
            child = current / name
            if child.is_symlink() or child.is_mount() or child.lstat().st_dev != device or name == ".git":
                dirs.remove(name)
        walked.append((current, children, files))
    for current, children, files in reversed(walked):
        nonempty[current] = bool(files) or any(nonempty.get(child, False) for child in children)
        complete[current] = (current != output and all(complete.get(child, False) for child in children)
                             and all(kbuild_file(current / name, output) for name in files))
    return [current for current, _, _ in walked
            if complete[current] and nonempty[current] and not complete.get(current.parent, False)]


@contextmanager
def launch_guard(home, *, exclusive=False, filename="artifact-gc.lock"):
    """Same interprocess gate for task dispatch and deletion. Never hold a DB lock while acquiring it."""
    fd = os.open(Path(home) / filename, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    acquired = False
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            pass
        yield acquired
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


class Scanner:
    def __init__(self, home, tasks, retention_days=5, now=None, probe=None, progress=None):
        self.home = Path(home).absolute()
        self.root = self.home / "worktrees"
        self.tasks = tasks
        self.retention_days = retention_days
        self.now = time.time() if now is None else now
        self.probe = probe or process_usage
        self._allocated = {}
        self._references = set()
        self._kbuild_sources = {}
        self._kbuild_artifacts = {}
        self.progress = progress or (lambda event: None)

    def discover(self):
        """Prune cache candidates independently of the reverse-reference inventory."""
        found = {}
        errors = []
        self._references.clear()
        self._kbuild_sources.clear()
        self._kbuild_artifacts.clear()
        roots = sorted({Path(t["worktree"]) for t in self.tasks}, key=str)
        visited = set()
        for root in roots:
            if not root.is_relative_to(self.root) or not plain_path(root) or root == self.root:
                errors.append({"path": str(root), "reason": "unmanaged_or_symlink_worktree"})
                continue
            try:
                if not stat.S_ISDIR(root.lstat().st_mode):
                    raise ValueError("invalid_worktree")
            except FileNotFoundError:
                if any(not (t.get("worktree_removed") or t.get("worktree_pending"))
                       for t in self.tasks if Path(t["worktree"]) == root):
                    errors.append({"path": str(root), "reason": "missing_worktree"})
                continue
            except (OSError, ValueError):
                errors.append({"path": str(root), "reason": "worktree_unavailable"})
                continue
            try:
                check_mounts(root, self.root)
            except (OSError, ValueError):
                errors.append({"path": str(root), "reason": "worktree_mount_unknown"})
            reference_only = set()
            def onerror(error):
                errors.append({"path": error.filename, "reason": "discovery_unreadable"})
            for current, dirs, files in os.walk(root, followlinks=False, onerror=onerror):
                current = Path(current)
                if current in visited:
                    dirs[:] = []
                    continue
                visited.add(current)
                references_only = current in reference_only
                if not references_only and "Makefile" in files and ".config" in files:
                    source = kbuild_source(current, root)
                    if source is not None:
                        self._kbuild_sources[current] = source
                        try:
                            for artifact in kbuild_directories(current):
                                self._kbuild_artifacts[artifact] = current
                                found[str(artifact)] = artifact
                        except OSError as error:
                            onerror(error)
                for name in dirs + files:
                    link = current / name
                    try:
                        is_link = stat.S_ISLNK(link.lstat().st_mode)
                    except OSError as error:
                        onerror(error)
                        continue
                    if is_link:
                        try:
                            # Kbuild's proven local source link does not share the output cache.
                            if name == "source" and link.resolve() == self._kbuild_sources.get(current):
                                continue
                            self._references.add(link.resolve(strict=True))
                        except (OSError, RuntimeError):
                            errors.append({"path": str(link), "reason": "unresolved_link"})
                if current.name == ".cargo":
                    for name in ("config", "config.toml"):
                        cfg = current / name
                        if cfg.is_file() and not cfg.is_symlink():
                            try:
                                for match in re.finditer(r'''(?m)^\s*(?:target-dir|build-dir)\s*=\s*['"]([^'"\n]+)['"]''', cfg.read_text()):
                                    self._references.add((current.parent / match[1]).resolve())
                            except (OSError, UnicodeError):
                                errors.append({"path": str(cfg), "reason": "shared_configuration_unreadable"})
                for name in list(dirs):
                    path = current / name
                    if not references_only and name in {"target", "build"}:
                        found[str(path)] = path
                    if name == ".git" or path.is_symlink():
                        dirs.remove(name)
                    elif path.is_mount():
                        errors.append({"path": str(path), "reason": "uninspected_mount"})
                        dirs.remove(name)
                    elif references_only or name == "target" or path in self._kbuild_artifacts:
                        reference_only.add(path)
        return list(found.values()), errors

    def _worktrees(self, artifact, owner):
        roots = [owner]
        for parent in reversed(artifact.parent.relative_to(owner).parents):
            candidate = owner / parent
            if candidate != owner and (candidate / ".git").exists():
                roots.append(candidate)
        if artifact.parent != owner and (artifact.parent / ".git").exists():
            roots.append(artifact.parent)
        roots = list(dict.fromkeys(roots))
        states = []
        for root in roots:
            if Path(git(root, "rev-parse", "--show-toplevel")) != root:
                raise ValueError("unregistered_worktree")
            registered = git(root, "worktree", "list", "--porcelain", "-z").split("\0")
            if f"worktree {root}" not in registered:
                raise ValueError("unregistered_worktree")
            # A separate nested repository is not an agent-created Git worktree.
            if root != owner and not (root / ".git").is_file():
                raise ValueError("unknown_nested_repository")
            states.append({"path": str(root), "dirty": bool(git(root, "status", "--porcelain", "-uno"))})
        return states

    def inspect(self, path, busy=(), process_unknown=False, *, plan=None):
        row = {"path": str(path), "bytes": 0, "size_complete": False, "last_used_at": None, "reasons": [],
               "candidate": False, "worktrees": [], "task_ids": []}
        reasons = row["reasons"]
        try:
            if not path.is_relative_to(self.root) or not plain_path(path) or not path.is_dir() or path.is_mount():
                raise ValueError("unmanaged_or_symlink_path")
            check_mounts(path, self.root)
            owners = [t for t in self.tasks if overlaps(path, Path(t["worktree"]))]
            ancestors = [t for t in owners if Path(t["worktree"]) in path.parents]
            if not ancestors:
                raise ValueError("no_managed_owner")
            owner = max((Path(t["worktree"]) for t in ancestors), key=lambda p: len(p.parts))
            row["task_ids"] = [t["id"] for t in owners]
            if len(owners) != 1:
                reasons.append("shared_between_tasks")
            if any(overlaps(path, reference) for reference in self._references):
                reasons.append("referenced_or_shared_directory")
            last = []
            for task in owners:
                # Finished rows retain historical pid/claim metadata. Actual liveness is checked in /proc.
                if task.get("status") not in TERMINAL or task.get("gc_pending_work"):
                    reasons.append("task_active_or_waiting")
                if task.get("task_outcome") == "needs_review" or task.get("completion_pending"):
                    reasons.append("needs_review")
                if task.get("worktree_removed"):
                    reasons.append("removed_worktree")
                try:
                    last.extend(task_times(task))
                except ValueError:
                    reasons.append("unknown_task_last_use")
                for rel in json.loads(task.get("gc_pending_inputs", "[]")):
                    if overlaps(path, (Path(task["worktree"]) / rel).resolve()):
                        reasons.append("pending_artifact_input")
                contract = json.loads(task.get("completion_contract") or "{}")
                for rel in contract.get("required_paths", []) + contract.get("required_changed_paths", []):
                    if overlaps(path, (Path(task["worktree"]) / rel).resolve()):
                        reasons.append("explicit_artifact")
            if any((p / ".codex-gui-keep").exists() for p in (path, *path.parents) if p.is_relative_to(owner)):
                reasons.append("explicit_keep")
            row["worktrees"] = self._worktrees(path, owner)
            repository = Path(row["worktrees"][-1]["path"])
            # Ignore rules are necessary, never sufficient, evidence. Never delete tracked/modified source.
            relative = str(path.relative_to(repository))
            if git(repository, "ls-files", "-z", "--", relative):
                reasons.append("git_tracked_artifact")
            if git(repository, "ls-files", "--others", "--exclude-standard", "-z", "--", relative):
                reasons.append("uncommitted_artifact_content")
            ignored = subprocess.run(["git", "--no-optional-locks", "-C", str(repository), "check-ignore", "-q", "--", relative],
                                     capture_output=True, timeout=30)
            if ignored.returncode != 0:
                reasons.append("not_git_ignored")
            kbuild_root = self._kbuild_artifacts.get(path)
            if kbuild_root is not None:
                row.update(build_system="kbuild", kbuild_root=str(kbuild_root))
                if kbuild_source(kbuild_root, owner) != self._kbuild_sources[kbuild_root]:
                    reasons.append("unconfirmed_kbuild_artifact")
                for name in KBUILD_MARKERS:
                    info = (kbuild_root / name).stat()
                    last.extend((info.st_atime, info.st_mtime, info.st_ctime))
            elif path in self._kbuild_sources:
                reasons.append("protected_kbuild_output")
            elif path.name == "target":
                profiles = [path, *(p for p in path.iterdir() if p.is_dir() and not p.is_symlink())]
                if not ((path.parent / "Cargo.toml").is_file() and (path / ".rustc_info.json").is_file()
                        and any((base / profile / "deps").is_dir() for base in profiles for profile in ("debug", "release"))):
                    reasons.append("unconfirmed_rust_target")
                # Any custom target-dir can share caches with other workspaces. P0 excludes it.
                config_roots = {path.parent, *path.parent.parents, Path.home()}
                configs = {base / ".cargo" / name for base in config_roots for name in ("config", "config.toml")}
                configs.update(Path(os.environ.get("CARGO_HOME", str(Path.home() / ".cargo"))) / name for name in ("config", "config.toml"))
                for cfg in configs:
                    if cfg.is_file() and (cfg.is_symlink() or "target-dir" in cfg.read_text() or "build-dir" in cfg.read_text()):
                        reasons.append("custom_or_shared_build_directory")
                if os.environ.get("CARGO_TARGET_DIR") or os.environ.get("CARGO_BUILD_TARGET_DIR"):
                    reasons.append("custom_or_shared_build_directory")
            else:
                cache = path / "CMakeCache.txt"
                if not cache.is_file() or cache.is_symlink() or not (path / "CMakeFiles").is_dir():
                    reasons.append("unconfirmed_build_directory")
                else:
                    lines = metadata_text(cache).splitlines()
                    if (f"CMAKE_HOME_DIRECTORY:INTERNAL={path.parent}" not in lines or
                            f"CMAKE_CACHEFILE_DIR:INTERNAL={path}" not in lines):
                        reasons.append("custom_or_shared_build_directory")
            device = path.stat().st_dev
            identity = path.stat()
            row["identity"] = [identity.st_dev, identity.st_ino]
            if identity.st_uid != os.getuid():
                reasons.append("unknown_file_owner")
            if plan is not None:
                plan.record(path, identity)
            files = 0
            seen = set()
            links = {}
            def onerror(error):
                raise error
            for current, dirs, names in os.walk(path, followlinks=False, onerror=onerror):
                for name in dirs + names:
                    child = Path(current) / name
                    info = child.lstat()
                    if info.st_uid != os.getuid():
                        reasons.append("unknown_file_owner")
                    if plan is not None:
                        plan.record(child, info)
                    if info.st_dev != device or (stat.S_ISDIR(info.st_mode) and child.is_mount()):
                        reasons.append("mount_or_shared_directory")
                        if name in dirs:
                            dirs.remove(name)
                        continue
                    if stat.S_ISLNK(info.st_mode):
                        reasons.append("symlink_in_artifact")
                        continue
                    if (name in {".git", ".codex-gui-keep", "logs"} or
                            child.suffix.lower() in {".log", ".jsonl", ".ndjson"} or name.lower().endswith(DATABASE_SUFFIXES)):
                        reasons.append("protected_content")
                    if child.suffix.lower() in SOURCE_SUFFIXES:
                        reasons.append("source_in_artifact")
                    if name in {"Cargo.toml", "CMakeLists.txt", "package.json", "pyproject.toml"}:
                        reasons.append("source_manifest_in_build")
                    if stat.S_ISREG(info.st_mode):
                        if kbuild_root is not None and not kbuild_file(child, kbuild_root):
                            reasons.append("unconfirmed_kbuild_artifact")
                        files += 1
                        key = (info.st_dev, info.st_ino)
                        count, _ = links.get(key, (0, info.st_nlink))
                        links[key] = (count + 1, info.st_nlink)
                        if key not in seen:
                            row["bytes"] += info.st_blocks * 512
                            seen.add(key)
                        self._allocated[key] = info.st_blocks * 512
                        # Regular FILE access, write and metadata times; directory age is never evidence.
                        last[:] = [max(*last, info.st_atime, info.st_mtime, info.st_ctime)]
                    elif not stat.S_ISDIR(info.st_mode):
                        reasons.append("special_file")
            row["size_complete"] = "mount_or_shared_directory" not in reasons
            if any(count != nlink for count, nlink in links.values()):
                reasons.append("shared_hardlink")
            if not files:
                reasons.append("unknown_last_use")
            elif last:
                latest = max(last)
                row["last_used_at"] = iso(latest)
                if latest > self.now - self.retention_days * DAY:
                    reasons.append("within_retention")
            if any(Path(w["path"]) in busy for w in row["worktrees"]):
                reasons.append("worktree_process_active")
            if process_unknown:
                reasons.append("process_inspection_unavailable")
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            reasons.append(str(error) if isinstance(error, ValueError) else "inspection_failed")
        row["reasons"] = sorted(set(reasons))
        row["candidate"] = not row["reasons"]
        return row

    def scan(self):
        self.progress({"phase": "discovery"})
        paths, errors = self.discover()
        self.progress({"phase": "processes", "found": len(paths)})
        # Include every nested Git worktree and project root when checking processes.
        roots = {Path(t["worktree"]) for t in self.tasks}
        roots.update(path.parent for path in paths)
        try:
            busy, unknown = self.probe(roots) if paths else (set(), False)
        except OSError:
            busy, unknown = set(), True
        rows = []
        for index, path in enumerate(paths, 1):
            self.progress({"phase": "inspect", "item": index, "of": len(paths), "path": str(path)})
            rows.append(self.inspect(path, busy, unknown))
        if errors:
            for row in rows:
                row["candidate"] = False
                row["reasons"] = sorted(set([*row["reasons"], "discovery_incomplete"]))
        reasons = {}
        for row in rows:
            for reason in row["reasons"]:
                reasons[reason] = reasons.get(reason, 0) + 1
        return {"scanned_at": iso(self.now), "retention_days": self.retention_days, "items": rows,
                "candidate_count": sum(r["candidate"] for r in rows),
                "candidate_bytes": sum(r["bytes"] for r in rows if r["candidate"]),
                "total_bytes": sum(self._allocated.values()), "size_complete": not errors and all(r["size_complete"] for r in rows),
                "excluded_reasons": reasons,
                "discovery_errors": errors, "released_bytes": 0, "dry_run": True}


class RemovalPlan:
    """In-memory allowlist. Never reconstruct it from a saved report or during removal."""
    def __init__(self, path):
        self.path = path
        self.entries = {}
        self.children = {}
        self.owner = None
        self.remaining_links = {}

    @staticmethod
    def owner_signature(info):
        # Reading the marker can itself update its access time.
        return (info.st_dev, info.st_ino, info.st_uid, info.st_mode, info.st_size, info.st_ctime_ns)

    @staticmethod
    def signature(info):
        return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
                info.st_nlink, info.st_size, info.st_mtime_ns,
                info.st_atime_ns if stat.S_ISREG(info.st_mode) else None, info.st_ctime_ns)

    def record(self, path, info):
        self.entries[path] = self.signature(info)
        if path != self.path:
            self.children.setdefault(path.parent, set()).add(path.name)

    def verify(self, path, info):
        expected = self.entries.get(path)
        if expected and stat.S_ISREG(info.st_mode):
            expected = self.remaining_links.get(expected[:2], expected)
        if info.st_uid != os.getuid() or expected != self.signature(info):
            raise ValueError("artifact_changed")


_DIR_FLAGS = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY


def _remove_file(parent, path, plan, staging, recovery):
    # A name can change even between fstatat and unlinkat. Claim it first in
    # an empty, private directory outside the task, then verify what moved.
    expected = plan.entries[path]
    expected = plan.remaining_links.get(expected[:2], expected)
    os.rename(path.name, "entry", src_dir_fd=parent, dst_dir_fd=staging)
    moved = os.stat("entry", dir_fd=staging, follow_symlinks=False)
    # rename changes ctime. All other fields, including identity, must match.
    if plan.signature(moved)[:-1] != expected[:-1]:
        try:
            # Restore without overwriting a concurrent replacement.
            os.link("entry", path.name, src_dir_fd=staging, dst_dir_fd=parent, follow_symlinks=False)
        except OSError as error:
            raise ValueError(f"artifact_changed; preserved at {recovery}") from error
        os.unlink("entry", dir_fd=staging)
        raise ValueError("artifact_changed")
    if moved.st_nlink == 1:
        os.unlink("entry", dir_fd=staging)
        return
    # All links were counted inside this plan. Pin the inode to account for
    # the exact link-count and ctime change caused by our own unlink.
    fd = os.open("entry", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=staging)
    try:
        if not os.path.samestat(moved, os.fstat(fd)):
            raise ValueError("artifact_changed")
        os.unlink("entry", dir_fd=staging)
        current = plan.signature(os.fstat(fd))
        if current[:-1] != (*expected[:5], moved.st_nlink - 1, *expected[6:-1]):
            raise ValueError("artifact_changed")
        plan.remaining_links[expected[:2]] = current
    finally:
        os.close(fd)


def _walk_plan(parent, path, plan, staging=None, recovery=None):
    fd = os.open(path.name, _DIR_FLAGS, dir_fd=parent)
    try:
        directory = os.fstat(fd)
        plan.verify(path, directory)
        names = plan.children.get(path, set())
        if set(os.listdir(fd)) != names:
            raise ValueError("artifact_changed")
        for name in sorted(names):
            child = path / name
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            plan.verify(child, info)
            if stat.S_ISDIR(info.st_mode):
                _walk_plan(fd, child, plan, staging, recovery)
            elif not stat.S_ISREG(info.st_mode):
                raise ValueError("unexpected_file_type")
            elif staging is not None:
                _remove_file(fd, child, plan, staging, recovery)
        if staging is not None:
            current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if not os.path.samestat(directory, current):
                raise ValueError("artifact_changed")
            # No recursive fallback. A new entry makes rmdir fail.
            os.rmdir(path.name, dir_fd=parent)
    finally:
        os.close(fd)


def remove_verified(path, root, identity, *, plan=None):
    check_mounts(path, root)
    relative = path.relative_to(root)
    if not relative.parts or ".." in relative.parts or not root.is_absolute():
        raise ValueError("invalid_removal_path")
    fd = os.open("/", _DIR_FLAGS)
    managed = None
    try:
        for index, part in enumerate((*root.parts[1:], *relative.parts[:-1]), 1):
            next_fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
            if index == len(root.parts) - 1:
                managed = os.dup(fd)
        info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        if ([info.st_dev, info.st_ino] != identity or not stat.S_ISDIR(info.st_mode)
                or managed is None or plan is None or plan.path != path):
            raise ValueError("artifact_changed")
        _walk_plan(fd, path, plan)
        if plan.owner is not None:
            marker, signature = plan.owner
            if not plain_path(marker) or plan.owner_signature(marker.lstat()) != signature:
                raise ValueError("invalid_temp_owner")
        name = ".gc-" + secrets.token_hex(16)
        os.mkdir(name, 0o700, dir_fd=managed)
        staging = os.open(name, _DIR_FLAGS, dir_fd=managed)
        try:
            _walk_plan(fd, path, plan, staging, root / name / "entry")
        finally:
            os.close(staging)
            try:
                os.rmdir(name, dir_fd=managed)
            except OSError as error:
                raise ValueError(f"GC stopped; inspect {root / name}") from error
    finally:
        if managed is not None:
            os.close(managed)
        os.close(fd)


class ArtifactGC:
    def __init__(self, home, db, temporary_collector=None):
        self.home, self.db = Path(home), db
        self.temporary_collector = temporary_collector

    def settings(self):
        values = self.db.get_settings("artifact_gc.")
        return {"retention_days": int(values.get("artifact_gc.retention_days", "5")),
                "auto_delete": values.get("artifact_gc.auto_delete", "false") == "true"}

    def configure(self, retention_days, auto_delete):
        if not 1 <= retention_days <= 3650:
            raise ValueError("retention_days must be between 1 and 3650")
        self.db.set_setting("artifact_gc.retention_days", str(retention_days))
        self.db.set_setting("artifact_gc.auto_delete", json.dumps(bool(auto_delete)))
        return self.settings()

    def due(self):
        rows = self.db.gc_history_metadata(1)
        return not rows or time.time() - stamp(rows[0]["started_at"]) >= DAY

    def run(self, dry_run=True, trigger="manual"):
        with launch_guard(self.home, exclusive=True, filename="artifact-gc-run.lock") as acquired:
            if not acquired:
                return {"status": "busy", "dry_run": dry_run, "released_bytes": 0}
            return self._run(dry_run, trigger)

    def _run(self, dry_run, trigger):
        # The CLI intentionally does not use this write-capable service.
        with (nullcontext(True) if dry_run else launch_guard(self.home, exclusive=True)) as acquired:
            if not acquired:
                return {"status": "busy", "dry_run": dry_run, "released_bytes": 0}
            config = self.settings()
            if not dry_run and not config["auto_delete"]:
                raise ValueError("Enable automatic deletion in settings before deleting artifacts")
            if trigger == "daily" and not self.due():
                return {"status": "not_due"}
            run_id = self.db.gc_start(dry_run, trigger)
            token = last_observation.set(None)
            report = {"dry_run": dry_run, "released_bytes": 0, "items": []}
            try:
                report = Scanner(self.home, self.db.gc_tasks(), config["retention_days"]).scan()
                report.update(dry_run=dry_run, status="completed", run_id=run_id)
                if not dry_run:
                    for row in report["items"]:
                        if not row["candidate"]:
                            continue
                        # Refresh DB, processes, Git and EVERY file immediately before removing this target.
                        scanner = Scanner(self.home, self.db.gc_tasks(), self.settings()["retention_days"])
                        paths, errors = scanner.discover()
                        roots = {Path(t["worktree"]) for t in scanner.tasks}
                        roots.add(Path(row["path"]).parent)
                        busy, unknown = scanner.probe(roots)
                        path = Path(row["path"])
                        plan = RemovalPlan(path)
                        check = scanner.inspect(path, busy, unknown, plan=plan) if path in paths and not errors else None
                        if not self.settings()["auto_delete"] or not check or not check["candidate"] or check.get("identity") != row.get("identity"):
                            if check:
                                row.update(check)
                            row.update(candidate=False, reasons=(check or {}).get("reasons") or ["changed_before_delete"])
                            continue
                        # Git and file verification can take a long time. Obtain
                        # a fresh observation after that work, while still gated.
                        roots.update(Path(worktree["path"]) for worktree in check["worktrees"])
                        busy, unknown = scanner.probe(roots)
                        in_use = any(Path(worktree["path"]) in busy for worktree in check["worktrees"])
                        if unknown or in_use:
                            reasons = (["process_inspection_unavailable"] if unknown else [])
                            if in_use:
                                reasons.append("worktree_process_active")
                            row.update(candidate=False, reasons=reasons)
                            continue
                        # A probe can take seconds. Rebuild the reverse index and all
                        # eligibility evidence. Never extend the original allowlist.
                        paths, errors = scanner.discover()
                        final_plan = RemovalPlan(path)
                        final = scanner.inspect(path, busy, unknown, plan=final_plan) if path in paths and not errors else None
                        if final != check or plan.entries != final_plan.entries:
                            row.update(candidate=False, reasons=["changed_before_delete"])
                            continue
                        try:
                            with self.db.gc_delete_guard():
                                latest_config = self.settings()
                                if (self.db.gc_tasks() != scanner.tasks or not latest_config["auto_delete"]
                                        or latest_config["retention_days"] != scanner.retention_days):
                                    row.update(candidate=False, reasons=["changed_before_delete"])
                                    continue
                                remove_verified(path, scanner.root, row["identity"], plan=plan)
                            row["deleted"] = True
                            report["released_bytes"] += check["bytes"]
                        except (OSError, ValueError, sqlite3.Error) as error:
                            row.update(deleted=False, candidate=False, reasons=[f"delete_failed: {error}"])
                            report["status"] = "partial"
                            report["released_bytes_incomplete"] = True
                    report.update(candidate_count=sum(r["candidate"] for r in report["items"]),
                                  candidate_bytes=sum(r["bytes"] for r in report["items"] if r["candidate"]),
                                  excluded_reasons=dict(Counter(reason for r in report["items"] for reason in r["reasons"])))
                if self.temporary_collector is not None:
                    temporary = self.temporary_collector(dry_run or not self.settings()["auto_delete"],
                                                         self.settings()["retention_days"])
                    report["items"].extend(temporary.get("items", []))
                    for key in ("total_bytes", "candidate_bytes", "candidate_count", "released_bytes"):
                        report[key] += temporary.get(key, 0)
                    report["excluded_reasons"] = dict(Counter(report["excluded_reasons"]) +
                                                       Counter(temporary.get("excluded_reasons", {})))
                    report["discovery_errors"].extend(temporary.get("discovery_errors", []))
                    report["size_complete"] = (report["size_complete"] and temporary.get("size_complete", True)
                                               and not temporary.get("discovery_errors"))
                    if temporary.get("status", "completed") != "completed":
                        report["status"] = "partial"
                    if temporary.get("released_bytes_incomplete"):
                        report["released_bytes_incomplete"] = True
                return report
            except Exception as error:
                report.update(status="failed", error=str(error))
                raise
            finally:
                report["last_observation"] = last_observation.get()
                last_observation.reset(token)
                self.db.gc_finish(run_id, report)


def main():
    parser = argparse.ArgumentParser(description="Read-only build artifact GC analysis; never deletes or writes the production DB")
    parser.add_argument("--home", type=Path, default=Path(os.environ.get("CODEX_GUI_HOME", "~/.local/share/codex-gui")).expanduser())
    parser.add_argument("--retention-days", type=int, default=5)
    parser.add_argument("--output", type=Path, help="Save JSON outside the production data directory")
    parser.add_argument("--progress", action="store_true", help="Print scan progress to stderr")
    args = parser.parse_args()
    if not 1 <= args.retention_days <= 3650:
        parser.error("retention must be between 1 and 3650 days")
    if args.output and (args.output.absolute().is_relative_to(args.home.resolve()) or
                        args.output.resolve().is_relative_to(args.home.resolve())):
        parser.error("output must be outside CODEX_GUI_HOME")
    with sqlite3.connect(f"file:{args.home / 'codex-gui.db'}?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        tasks = [dict(row) for row in conn.execute(TASK_SNAPSHOT_SQL)]
    progress = (lambda event: print(json.dumps(event), file=sys.stderr, flush=True)) if args.progress else None
    report = Scanner(args.home, tasks, args.retention_days, progress=progress).scan()
    report["coordination"] = "read_only_snapshot; production process is not modified; deletion requires the deployed launch gate"
    encoded = json.dumps(report, ensure_ascii=True, indent=2)
    if args.output:
        fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as output:
            output.write(encoded + "\n")
        print(json.dumps({k: v for k, v in report.items() if k != "items"}, ensure_ascii=True))
    else:
        print(encoded)


if __name__ == "__main__":
    main()
