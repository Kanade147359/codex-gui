"""Read-only Linux process observations for GC.

This file is also installed, unchanged, as an optional root-owned helper. Keep it
standalone and standard-library-only: privileged execution must never import the
user-writable checkout, inspect Git/DB data, or open paths supplied in a request.
"""
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
from pathlib import Path

VERSION = 2
HELPER_PATH = Path("/usr/local/libexec/codex-gui/proc_observer.py")
MAX_REQUEST = 1024 * 1024
MAX_ROOTS = 4096
MAX_PROC_FILE = 16 * 1024 * 1024
MAX_ERRORS = 64
TIMEOUT = 30
ENV_PATHS = (b"CARGO_TARGET_DIR=", b"CARGO_BUILD_TARGET_DIR=", b"CARGO_BUILD_BUILD_DIR=",
             b"KBUILD_OUTPUT=", b"TMPDIR=", b"TMP=", b"TEMP=")


class ObservationTimeout(Exception):
    """Do not swallow the helper deadline as an ordinary per-process OSError."""


def _read(path, limit=MAX_PROC_FILE):
    with path.open("rb") as source:
        value = source.read(limit + 1)
    if len(value) > limit:
        raise ValueError("process_file_too_large")
    return value


def _identity(proc):
    fields = _read(proc / "stat", 65536).rsplit(b") ", 1)[-1].split()
    if len(fields) < 20 or not fields[19].isdigit():
        raise ValueError("invalid_process_identity")
    status = dict(line.split(b":", 1) for line in _read(proc / "status", 65536).splitlines() if b":" in line)
    uids = tuple(int(value) for value in status[b"Uid"].split())
    threads = int(status[b"Threads"])
    if len(uids) != 4 or any(uid < 0 for uid in uids) or threads < 1:
        raise ValueError("invalid_process_identity")
    return fields[19], uids, fields[0], threads


def _dead(identity):
    # A dead thread-group leader may still have live sibling threads.
    return identity[2] in {b"Z", b"X"} and identity[3] == 1


def _namespaces(proc_root=Path("/proc")):
    return {name: os.readlink(proc_root / "self" / "ns" / name) for name in ("pid", "mnt", "user")}



def _mount_path(raw, *, allow_opaque_root=False):
    """Decode Linux mountinfo paths without dropping unresolvable mount roots.

    WSL may expose a mount root that is not a Linux absolute path. Preserve
    that record with a None root, but only for the root field: a caller whose
    GC root maps to that mount cannot be cleared; foreign mounts with the
    same filesystem device are treated as busy. Invalid escapes, traversal,
    NULs and relative mountpoints remain errors.
    """
    if re.search(rb"\\(?![0-7]{3})", raw):
        raise ValueError("invalid_mountinfo_escape")
    decoded = re.sub(rb"\\([0-7]{3})",
                     lambda match: bytes((int(match[1], 8),)), raw)
    path = os.fsdecode(decoded)
    if "\x00" in path or ".." in path.split("/"):
        raise ValueError("invalid_mountinfo_path")
    if not path.startswith("/"):
        if allow_opaque_root:
            return None
        raise ValueError("invalid_mountinfo_path")
    # POSIX normpath deliberately retains precisely two leading slashes;
    # Linux treats them identically to one. Normalize before overlap tests.
    return os.path.normpath("/" + path.lstrip("/"))


def _mounts(proc):
    """Kernel mountinfo identifies each mounted subtree by filesystem and root."""
    lines = _read(proc / "mountinfo").splitlines()
    if not lines:
        raise ValueError("missing_mountinfo")
    result = []
    for line in lines:
        before, sep, _ = line.partition(b" - ")
        fields = before.split()
        if not sep or len(fields) < 6:
            raise ValueError("invalid_mountinfo")
        major_minor = fields[2].split(b":")
        if len(major_minor) != 2 or any(not part.isdigit() for part in major_minor):
            raise ValueError("invalid_mountinfo_device")
        result.append(((int(major_minor[0]), int(major_minor[1])),
                       _mount_path(fields[3], allow_opaque_root=True),
                       _mount_path(fields[4])))
    return result


def _inside(path, parent):
    return path == parent or path.startswith(parent.rstrip("/") + "/")


def _host_mount_roots(roots, proc_root):
    """Translate host paths to filesystem-relative paths, not process pathnames."""
    mounts = _mounts(proc_root / "self")
    mapped = []
    for root in roots:
        path = str(root)
        # The observer must not open or stat a caller-supplied root, even as
        # a root-owned helper. Use kernel mountinfo alone. GC separately proves
        # the worktree's lexical path, ownership and filesystem before removal.
        matches = [entry for entry in mounts if _inside(path, entry[2])]
        if not matches:
            raise ValueError("unmapped_gc_root")
        entry = max(matches, key=lambda m: len(m[2]))
        if entry[1] is None:
            # Host path lies on a mount whose filesystem-relative root is
            # opaque. Do not invent a mapping that could authorize deletion.
            raise ValueError("unmapped_gc_root")
        suffix = path[len(entry[2]):].lstrip("/")
        mapped.append((entry[0], os.path.normpath(os.path.join(entry[1], suffix))))
    return mapped



def _process_paths(proc):
    """Snapshot only path references for one thread; no content is returned.

    Mirrors same-namespace checks: cwd, executable, file descriptors, memory
    mappings, and compiler output environment paths. The target process's
    mountpoint names are not interchangeable with the host's path strings.
    """
    cwd = os.readlink(proc / "cwd").removesuffix(" (deleted)")
    refs = {cwd, os.readlink(proc / "exe").removesuffix(" (deleted)")}
    for fd in (proc / "fd").iterdir():
        try:
            refs.add(os.readlink(fd).removesuffix(" (deleted)"))
        except FileNotFoundError:
            continue
    for line in _read(proc / "maps").splitlines():
        fields = line.split(None, 5)
        if len(fields) == 6 and fields[5].startswith(b"/"):
            refs.add(os.fsdecode(fields[5]).removesuffix(" (deleted)"))
    for value in _read(proc / "environ").split(b"\0"):
        if value.startswith(ENV_PATHS):
            ref = os.fsdecode(value.split(b"=", 1)[1])
            if ref:
                refs.add(os.path.normpath(os.path.join(cwd, ref)))
    return {path for path in refs if path.startswith("/")}


def _foreign_mount_roots(proc, identity, host_ns, mapped):
    """Observe actual references across mount namespaces, not mount access.

    A process can mount the same filesystem and still be completely idle with
    respect to the managed target directory. Translate each *observed* path
    through the owning namespace's mountinfo into a filesystem-relative path
    before comparing against host roots. If translation is ambiguous or fails,
    return an error to keep GC blocked (never assume that an unknown path is
    unused). Inspect every live sibling thread, which may have separate files,
    cwd or mount namespaces.
    """
    if identity[3] == 1:
        threads = [proc]
    else:
        taskdir = proc / "task"
        threads = [thread for thread in taskdir.iterdir() if thread.name.isdigit()]
        if len(threads) != identity[3] or proc.name not in {t.name for t in threads}:
            raise ValueError("incomplete_process_threads")

    busy = set()
    observed = {}
    mounts_by_namespace = {}
    mount_readers = {}
    for thread in threads:
        namespace = os.readlink(thread / "ns" / "mnt")
        observed[thread.name] = namespace
        if namespace not in mounts_by_namespace:
            mounts_by_namespace[namespace] = _mounts(thread)
            mount_readers[namespace] = thread
        mounts = mounts_by_namespace[namespace]
        for ref in _process_paths(thread):
            matches = [entry for entry in mounts if _inside(ref, entry[2])]
            if not matches:
                raise ValueError("unmapped_process_reference")
            longest = max(len(entry[2]) for entry in matches)
            top = [entry for entry in matches if len(entry[2]) == longest]
            # Stacked mounts with identical destinations but distinct backing
            # filesystems cannot be resolved safely using this path snapshot.
            if len({(entry[0], entry[1]) for entry in top}) != 1:
                raise ValueError("ambiguous_process_mount")
            device, source, mountpoint = top[0]
            if source is None:
                if any(device == host_device for host_device, _ in mapped):
                    raise ValueError("opaque_process_reference")
                continue
            relative = ref[len(mountpoint):].lstrip("/")
            fs_path = os.path.normpath(os.path.join(source, relative))
            for index, (host_device, host_root) in enumerate(mapped):
                if device == host_device and _inside(fs_path, host_root):
                    busy.add(index)

    if identity[3] > 1:
        current = {thread.name: os.readlink(thread / "ns" / "mnt")
                   for thread in (proc / "task").iterdir() if thread.name.isdigit()}
        if current != observed:
            raise ValueError("process_threads_changed")
    # A mount table can change even though its namespace inode stays constant.
    for namespace, thread in mount_readers.items():
        if _mounts(thread) != mounts_by_namespace[namespace]:
            raise ValueError("process_mounts_changed")
    return busy


# These are internal observation failure categories, never file or process data.
# Even the root helper reports only the stage and a bounded code to callers.
SAFE_FAILURE_CODES = {
    "process_file_too_large", "invalid_process_identity",
    "invalid_mountinfo_escape", "invalid_mountinfo_path",
    "missing_mountinfo", "invalid_mountinfo", "invalid_mountinfo_device",
    "unmapped_gc_root", "incomplete_process_threads",
    "process_threads_changed", "process_mounts_changed",
    "unmapped_process_reference", "ambiguous_process_mount",
    "opaque_process_reference",
}


def _observation_failure(stage, exception):
    if isinstance(exception, ValueError):
        code = str(exception)
        return f"{stage}_{code}" if code in SAFE_FAILURE_CODES else f"{stage}_invalid"
    if isinstance(exception, OSError):
        # errno is numeric; path and exception messages are never returned.
        return f"{stage}_oserror_{exception.errno if exception.errno is not None else 'unknown'}"
    return f"{stage}_invalid"

def observe(roots, uid, proc_root=Path("/proc")):
    """Return only matching root indexes and bounded reasons, never process data."""
    busy, errors = set(), []
    unknown = False
    permission_only = True
    permission_denied = False

    def error(pid, reason):
        nonlocal unknown, permission_only, permission_denied
        unknown = True
        permission_only = permission_only and reason == "permission_denied"
        permission_denied = permission_denied or reason == "permission_denied"
        if len(errors) < MAX_ERRORS:
            errors.append({"pid": int(pid), "reason": reason})

    try:
        if _read(proc_root / "1" / "comm", 4096).strip() not in {b"systemd", b"init", b"tini", b"dumb-init"}:
            error(1, "visibility_unknown")
        mount_namespace = os.readlink(proc_root / "self" / "ns" / "mnt")
        processes = list(proc_root.iterdir())
        # Resolve host mount roots lazily: processes in our namespace need no
        # mountinfo parsing and empty-root checks never authorize deletion.
        host_roots = None
    except (OSError, ValueError):
        return {"uid": uid, "busy": [], "unknown": True, "permission_only": False,
                "permission_denied": False,
                "errors": [{"pid": 0, "reason": "visibility_unknown"}]}
    prefixes = [(str(root), str(root).rstrip("/") + "/") for root in roots]
    for proc in processes:
        if not proc.name.isdigit():
            continue
        refs = []
        before = None
        stage = "identity"
        try:
            before = _identity(proc)
            # Non-dumpable processes can have root-owned /proc directories even
            # though their real/effective/saved/filesystem UID is the caller's.
            if uid not in before[1] or _dead(before):
                continue
            if before[2] in {b"Z", b"X"}:
                error(proc.name, "leader_exited_with_live_threads")
            stage = "mount_namespace"
            process_namespace = os.readlink(proc / "ns" / "mnt")
            if process_namespace != mount_namespace and roots:
                if host_roots is None:
                    stage = "host_mountinfo"
                    host_roots = _host_mount_roots(roots, proc_root)
                stage = "foreign_mountinfo"
                busy.update(_foreign_mount_roots(proc, before, mount_namespace, host_roots))
                stage = "identity_recheck"
                after = _identity(proc)
                if (before[:2] != after[:2] or before[3] != after[3]
                        or os.readlink(proc / "ns" / "mnt") != process_namespace):
                    error(proc.name, "process_changed")
                elif after[2] in {b"Z", b"X"} and not _dead(after):
                    error(proc.name, "leader_exited_with_live_threads")
                # The foreign namespace has either been proven disjoint or
                # marked busy. Its pathname strings must not be compared here.
                continue
            stage = "cwd_exe"
            cwd = os.readlink(proc / "cwd").removesuffix(" (deleted)")
            refs.extend((cwd, os.readlink(proc / "exe").removesuffix(" (deleted)")))
            stage = "file_descriptors"
            for fd in (proc / "fd").iterdir():
                try:
                    refs.append(os.readlink(fd).removesuffix(" (deleted)"))
                except FileNotFoundError:
                    pass  # A descriptor closed between enumeration and readlink.
            stage = "memory_maps"
            for line in _read(proc / "maps").splitlines():
                fields = line.split(None, 5)
                if len(fields) == 6 and fields[5].startswith(b"/"):
                    refs.append(os.fsdecode(fields[5]).removesuffix(" (deleted)"))
            stage = "environment"
            for value in _read(proc / "environ").split(b"\0"):
                if value.startswith(ENV_PATHS):
                    reference = os.fsdecode(value.split(b"=", 1)[1])
                    if reference:
                        refs.append(os.path.normpath(os.path.join(cwd, reference)))
            stage = "identity_recheck"
            after = _identity(proc)
            if before[:2] != after[:2]:
                error(proc.name, "process_changed")
            elif after[2] in {b"Z", b"X"} and not _dead(after):
                error(proc.name, "leader_exited_with_live_threads")
        except (FileNotFoundError, ProcessLookupError):
            # Missing cwd/exe/maps on a *live* process is not proof of exit.
            try:
                after = _identity(proc)
                if before is not None and before[:2] != after[:2]:
                    error(proc.name, "process_changed")
                elif uid in after[1] and not _dead(after):
                    error(proc.name, stage + "_missing_live_process_entry")
            except (FileNotFoundError, ProcessLookupError):
                if proc.exists():
                    error(proc.name, stage + "_missing_live_process_entry")
            except (OSError, ValueError, KeyError):
                error(proc.name, "identity_recheck_failed")
        except PermissionError:
            error(proc.name, "permission_denied")
        except (OSError, ValueError, KeyError) as exception:
            error(proc.name, _observation_failure(stage, exception))
        for ref in set(refs):
            if ref.startswith("/"):
                for index, (exact, prefix) in enumerate(prefixes):
                    if ref == exact or ref.startswith(prefix):
                        busy.add(index)
    return {"uid": uid, "busy": sorted(busy), "unknown": unknown,
            "permission_only": permission_only, "permission_denied": permission_denied,
            "errors": errors}


def _roots(values):
    if not isinstance(values, list) or len(values) > MAX_ROOTS:
        raise ValueError("invalid_roots")
    roots = []
    for value in values:
        if (not isinstance(value, str) or not value.startswith("/") or len(os.fsencode(value)) > 4096
                or any(ord(char) < 32 for char in value) or os.path.normpath(value) != value
                or value.startswith("//")):
            raise ValueError("invalid_roots")
        roots.append(Path(value))
    return roots


def _trusted_helper():
    try:
        for path in (HELPER_PATH, *HELPER_PATH.parents):
            info = path.lstat()
            expected = stat.S_ISREG if path == HELPER_PATH else stat.S_ISDIR
            if info.st_uid != 0 or info.st_mode & 0o022 or not expected(info.st_mode):
                return False
        return True
    except OSError:
        return False


def _helper_snapshot(roots):
    if not _trusted_helper():
        raise ValueError("helper_not_trusted_or_installed")
    namespaces = _namespaces()
    request = {"version": VERSION, "nonce": secrets.token_hex(16), "namespaces": namespaces,
               "roots": [str(root) for root in roots]}
    encoded = json.dumps(request).encode() + b"\n"
    if len(encoded) > MAX_REQUEST:
        raise ValueError("helper_request_too_large")
    try:
        result = subprocess.run(
            ["/usr/bin/sudo", "-n", "--", "/usr/bin/python3", "-I", "-S", str(HELPER_PATH)],
            input=encoded, capture_output=True, timeout=TIMEOUT, cwd="/",
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}, check=False)
    except subprocess.TimeoutExpired as error:
        raise ValueError("helper_timeout") from error
    if result.returncode:
        raise ValueError("helper_unavailable")
    if len(result.stdout) > MAX_REQUEST:
        raise ValueError("invalid_helper_response")
    try:
        reply = json.loads(result.stdout)
        if (not isinstance(reply, dict) or type(reply.get("version")) is not int or reply["version"] != VERSION
                or reply.get("nonce") != request["nonce"] or reply.get("namespaces") != namespaces
                or type(reply.get("uid")) is not int or reply["uid"] != os.getuid()
                or type(reply.get("unknown")) is not bool or type(reply.get("permission_denied")) is not bool
                or type(reply.get("permission_only")) is not bool
                or (reply["permission_denied"] and not reply["unknown"])
                or not isinstance(reply.get("busy"), list)
                or len(reply["busy"]) > len(roots)
                or any(type(index) is not int or not 0 <= index < len(roots) for index in reply["busy"])
                or len(set(reply["busy"])) != len(reply["busy"])
                or not isinstance(reply.get("errors"), list) or len(reply["errors"]) > MAX_ERRORS
                or any(not isinstance(error, dict) or type(error.get("pid")) is not int
                       or not isinstance(error.get("reason"), str) or len(error["reason"]) > 80
                       for error in reply["errors"])
                or (reply["errors"] and not reply["unknown"])):
            raise ValueError("invalid_helper_response")
    except (ValueError, TypeError, KeyError) as error:
        raise ValueError("invalid_helper_response") from error
    return reply


def inspect_usage(roots):
    local = observe(roots, os.getuid())
    local["source"] = "local"
    if (not local["unknown"] or os.environ.get("CODEX_GUI_GC_PROCESS_HELPER") != "1"
            or local.get("permission_denied") is not True):
        return local
    try:
        remote = _helper_snapshot(roots)
    except (OSError, ValueError, subprocess.SubprocessError):
        local["errors"].append({"pid": 0, "reason": "helper_unavailable"})
        return local
    # The helper re-enumerates all caller-owned processes. Preserve every root
    # observed busy locally. A *nonpermission* local failure remains unknown
    # even if the helper later returns a complete snapshot.
    remote["busy"] = sorted(set(local["busy"]) | set(remote["busy"]))
    if not local.get("permission_only", False):
        remote["unknown"] = True
        remote["permission_only"] = False
        remote["errors"] = (local["errors"] + remote["errors"])[:MAX_ERRORS]
    remote["source"] = "helper"
    return remote


def process_usage(roots):
    try:
        roots = _roots(sorted({str(root) for root in roots}))
        result = inspect_usage(roots)
        return {roots[index] for index in result["busy"]}, result["unknown"]
    except (OSError, ValueError, KeyError, TypeError):
        return set(), True


def helper_main():
    """One bounded observation per invocation; SUDO_UID is set by sudo itself."""
    def expired(signum, frame):
        raise ObservationTimeout("observation_timeout")

    signal.signal(signal.SIGALRM, expired)
    signal.alarm(TIMEOUT - 2)
    try:
        if len(sys.argv) != 1 or os.geteuid() != 0:
            raise ValueError("requires_fixed_sudo_command")
        uid = int(os.environ.get("SUDO_UID", "0"))
        if uid <= 0:
            raise ValueError("invalid_caller_uid")
        data = sys.stdin.buffer.readline(MAX_REQUEST + 1)
        if len(data) > MAX_REQUEST:
            raise ValueError("request_too_large")
        request = json.loads(data)
        if (not isinstance(request, dict) or set(request) != {"version", "nonce", "namespaces", "roots"}
                or type(request["version"]) is not int or request["version"] != VERSION
                or not isinstance(request["nonce"], str) or len(request["nonce"]) != 32
                or any(char not in "0123456789abcdef" for char in request["nonce"])
                or request["namespaces"] != _namespaces()):
            raise ValueError("invalid_request")
        roots = _roots(request["roots"])
        result = observe(roots, uid)
        result.update(version=VERSION, nonce=request["nonce"], namespaces=request["namespaces"])
        print(json.dumps(result), flush=True)
        return 0
    except (OSError, ValueError, KeyError, TypeError, ObservationTimeout):
        print(json.dumps({"version": VERSION, "unknown": True, "error": "observation_unavailable"}), flush=True)
        return 1
    finally:
        signal.alarm(0)


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"] and os.geteuid() != 0:
        # Checking a real managed root exercises cross-namespace mounts too;
        # an empty list cannot establish that GC targets are visible.
        home = Path(os.environ.get("CODEX_GUI_HOME", "~/.local/share/codex-gui")).expanduser()
        root = home / "worktrees"
        status = inspect_usage(_roots([str(root.absolute())]))
        print(json.dumps(status, indent=2))
        sys.exit(1 if status["unknown"] else 0)
    sys.exit(helper_main())
