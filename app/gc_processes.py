"""Read-only Linux process observations for GC.

This file is also installed, unchanged, as an optional root-owned helper. Keep it
standalone and standard-library-only: privileged execution must never import the
user-writable checkout, inspect Git/DB data, or open paths supplied in a request.
"""
import json
import os
import secrets
import signal
import stat
import subprocess
import sys
from pathlib import Path

VERSION = 1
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


def observe(roots, uid, proc_root=Path("/proc")):
    """Return only matching root indexes and bounded reasons, never process data."""
    busy, errors = set(), []
    unknown = False
    permission_only = True

    def error(pid, reason):
        nonlocal unknown, permission_only
        unknown = True
        permission_only = permission_only and reason == "permission_denied"
        if len(errors) < MAX_ERRORS:
            errors.append({"pid": int(pid), "reason": reason})

    try:
        if _read(proc_root / "1" / "comm", 4096).strip() not in {b"systemd", b"init", b"tini", b"dumb-init"}:
            error(1, "visibility_unknown")
        mount_namespace = os.readlink(proc_root / "self" / "ns" / "mnt")
        processes = list(proc_root.iterdir())
    except (OSError, ValueError):
        return {"uid": uid, "busy": [], "unknown": True, "permission_only": False,
                "errors": [{"pid": 0, "reason": "visibility_unknown"}]}
    prefixes = [(str(root), str(root).rstrip("/") + "/") for root in roots]
    for proc in processes:
        if not proc.name.isdigit():
            continue
        refs = []
        before = None
        try:
            before = _identity(proc)
            # Non-dumpable processes can have root-owned /proc directories even
            # though their real/effective/saved/filesystem UID is the caller's.
            if uid not in before[1] or _dead(before):
                continue
            if before[2] in {b"Z", b"X"}:
                error(proc.name, "inspection_failed")
            if os.readlink(proc / "ns" / "mnt") != mount_namespace:
                error(proc.name, "mount_namespace_mismatch")
            cwd = os.readlink(proc / "cwd").removesuffix(" (deleted)")
            refs.extend((cwd, os.readlink(proc / "exe").removesuffix(" (deleted)")))
            for fd in (proc / "fd").iterdir():
                try:
                    refs.append(os.readlink(fd).removesuffix(" (deleted)"))
                except FileNotFoundError:
                    pass  # A descriptor closed between enumeration and readlink.
            for line in _read(proc / "maps").splitlines():
                fields = line.split(None, 5)
                if len(fields) == 6 and fields[5].startswith(b"/"):
                    refs.append(os.fsdecode(fields[5]).removesuffix(" (deleted)"))
            for value in _read(proc / "environ").split(b"\0"):
                if value.startswith(ENV_PATHS):
                    reference = os.fsdecode(value.split(b"=", 1)[1])
                    if reference:
                        refs.append(os.path.normpath(os.path.join(cwd, reference)))
            after = _identity(proc)
            if before[:2] != after[:2]:
                error(proc.name, "process_changed")
            elif after[2] in {b"Z", b"X"} and not _dead(after):
                error(proc.name, "inspection_failed")
        except (FileNotFoundError, ProcessLookupError):
            # Missing cwd/exe/maps on a *live* process is not proof of exit.
            try:
                after = _identity(proc)
                if before is not None and before[:2] != after[:2]:
                    error(proc.name, "process_changed")
                elif uid in after[1] and not _dead(after):
                    error(proc.name, "inspection_failed")
            except (FileNotFoundError, ProcessLookupError):
                if proc.exists():
                    error(proc.name, "inspection_failed")
            except (OSError, ValueError, KeyError):
                error(proc.name, "inspection_failed")
        except PermissionError:
            error(proc.name, "permission_denied")
        except (OSError, ValueError, KeyError):
            error(proc.name, "inspection_failed")
        for ref in set(refs):
            if ref.startswith("/"):
                for index, (exact, prefix) in enumerate(prefixes):
                    if ref == exact or ref.startswith(prefix):
                        busy.add(index)
    return {"uid": uid, "busy": sorted(busy), "unknown": unknown,
            "permission_only": permission_only, "errors": errors}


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
                or type(reply.get("unknown")) is not bool or not isinstance(reply.get("busy"), list)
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
            or local.get("permission_only") is not True):
        return local
    try:
        remote = _helper_snapshot(roots)
    except (OSError, ValueError, subprocess.SubprocessError):
        local["errors"].append({"pid": 0, "reason": "helper_unavailable"})
        return local
    # The helper re-enumerates all caller-owned processes. It can replace only
    # permission-related uncertainty; keep every locally observed busy root.
    remote["busy"] = sorted(set(local["busy"]) | set(remote["busy"]))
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
        status = inspect_usage([])
        print(json.dumps(status, indent=2))
        sys.exit(1 if status["unknown"] else 0)
    sys.exit(helper_main())
