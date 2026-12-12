"""Read-only Linux process observations for GC.

This file is also installed, unchanged, as an optional root-owned helper. Keep it
standalone and standard-library-only: privileged execution must never import the
user-writable checkout, inspect Git/DB data, or open paths supplied in a request.
"""
from contextvars import ContextVar
import hashlib
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
from pathlib import Path

# Thread-local status for the current audit report. Never cache a deletion decision.
last_observation = ContextVar("gc_last_observation", default=None)
VERSION = 3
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
    GC root maps to that mount cannot be cleared; references on the same device
    with an opaque root cannot be cleared. Invalid escapes, traversal,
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


def _mounts(proc, *, raw=None, by_id=None):
    """Kernel mountinfo identifies each mounted subtree by filesystem and root."""
    lines = (raw if raw is not None else _read(proc / "mountinfo")).splitlines()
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
        if by_id is not None:
            if not fields[0].isdigit() or fields[0] in by_id:
                raise ValueError("invalid_mountinfo")
            by_id[fields[0]] = result[-1]
    return result


def _inside(path, parent):
    return path == parent or path.startswith(parent.rstrip("/") + "/")


def _covering_mount(path, mounts, missing):
    matches = [entry for entry in mounts if _inside(path, entry[2])]
    if not matches:
        raise ValueError(missing)
    longest = max(len(entry[2]) for entry in matches)
    top = {entry for entry in matches if len(entry[2]) == longest}
    if len(top) != 1:
        raise ValueError("ambiguous_process_mount")
    return top.pop()


def _host_mount_roots(roots, mounts):
    """Index filesystem-relative roots without opening any caller-supplied path."""
    mapped = {}
    for index, root in enumerate(roots):
        path = str(root)
        _covering_mount(path, mounts, "unmapped_gc_root")
        # An older child mount can be hidden by a later overmount of
        # its parent. Include every possible translation of the host
        # name, including for references whose leaf does not yet exist.
        for device, source, mountpoint in mounts:
            if not _inside(path, mountpoint):
                continue
            if source is None:
                raise ValueError("unmapped_gc_root")
            suffix = path[len(mountpoint):].lstrip("/")
            key = os.path.normpath(os.path.join(source, suffix))
            mapped.setdefault(device, {}).setdefault(key, []).append(index)
    return mapped



def _fd_mount_id(path):
    ids = re.findall(rb"^mnt_id:\s*([0-9]+)$", _read(path), re.MULTILINE)
    if len(ids) != 1:
        raise ValueError("unmapped_process_reference")
    return ids[0]


def _magic_mount_id(link):
    """Pin the kernel object behind a procfs magic link, without opening it for I/O."""
    fd = os.open(link, os.O_PATH | os.O_CLOEXEC)
    try:
        return _fd_mount_id(Path("/proc/self/fdinfo") / str(fd))
    finally:
        os.close(fd)


def _process_paths(proc, environment):
    """Snapshot only path references for one thread; no content is returned.

    Mirrors same-namespace checks: cwd, executable, file descriptors, memory
    mappings, and compiler output environment paths. The target process's
    mountpoint names are not interchangeable with the host's path strings.
    """
    descriptors = set()
    refs = set()
    for name in ("cwd", "exe"):
        link = proc / name
        target = os.readlink(link)
        mount = _magic_mount_id(link)
        if os.readlink(link) != target:
            raise ValueError("unmapped_process_reference")
        path = target.removesuffix(" (deleted)")
        if name == "cwd":
            cwd = path
        refs.add(path)
        descriptors.add((path, mount))
    for fd in (proc / "fd").iterdir():
        try:
            target = os.readlink(fd)
        except FileNotFoundError:
            continue
        if not target.startswith("/"):
            continue
        # A path can now be covered by another mount. The open description
        # still belongs to the mount recorded by the kernel in fdinfo.
        try:
            mount = _fd_mount_id(proc / "fdinfo" / fd.name)
            if os.readlink(fd) != target:
                mount = None
        except FileNotFoundError:
            # Flag the snapshot as incomplete without losing evidence from
            # cwd or another descriptor when this FD closes mid-read.
            mount = None
        descriptors.add((target.removesuffix(" (deleted)"), mount))
    mappings = {}
    for line in _read(proc / "maps").splitlines():
        fields = line.split(None, 5)
        if len(fields) == 6 and fields[5].startswith(b"/"):
            path = os.fsdecode(fields[5]).removesuffix(" (deleted)")
            refs.add(path)
            major, minor = fields[3].split(b":")
            if not re.fullmatch(rb"[0-9a-f]+-[0-9a-f]+", fields[0]):
                raise ValueError("unmapped_process_reference")
            # maps pads low addresses with zeros. map_files uses unpadded hex.
            region = "-".join(f"{int(address, 16):x}" for address in fields[0].split(b"-"))
            mappings[(path, (int(major, 16), int(minor, 16)), int(fields[4]))] = region
    for value in _read(proc / "environ").split(b"\0"):
        if value.startswith(ENV_PATHS):
            ref = os.fsdecode(value.split(b"=", 1)[1])
            if ref:
                absolute = os.path.join(cwd, ref)
                environment.add(absolute)
                refs.add(os.path.normpath(absolute))
    return {path for path in refs if path.startswith("/")}, descriptors, mappings


def _observe_threads(proc, identity, mapped, busy, local_namespace, root_count):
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

    observed = {}
    mounts_by_namespace = {}
    fingerprints = {}
    for thread in threads:
        # Procfs renders link names from the observer's root. Mountinfo
        # describes the target's root, including after chroot.
        if not os.path.samefile(thread / "root", "/"):
            raise ValueError("process_root_mismatch")
        namespace = os.readlink(thread / "ns" / "mnt")
        if namespace not in mounts_by_namespace:
            raw = _read(thread / "mountinfo")
            by_id = {}
            mounts_by_namespace[namespace] = _mounts(thread, raw=raw, by_id=by_id), by_id
            fingerprints[namespace] = hashlib.sha256(raw).digest()
        observed[thread] = namespace, fingerprints[namespace]
        mounts, by_id = mounts_by_namespace[namespace]
        environment = set()
        references, descriptors, mappings = _process_paths(thread, environment)
        mapping_error = None
        for (path, device, inode), region in mappings.items():
            if device not in mapped:
                continue
            # A lazy unmount can make maps report a path relative to the
            # detached mount. Confirm the kernel identity in the process view.
            # A privileged observer never resolves caller-controlled paths.
            try:
                if os.geteuid() == 0:
                    descriptors.add((path, _magic_mount_id(thread / "map_files" / region)))
                else:
                    if ".." in Path(path).parts:
                        raise ValueError("unmapped_process_reference")
                    info = (thread / "root" / path.lstrip("/")).stat()
                    if ((os.major(info.st_dev), os.minor(info.st_dev)) != device or info.st_ino != inode):
                        raise ValueError("unmapped_process_reference")
            except (OSError, ValueError) as error:
                # Report an incomplete snapshot after recording positive
                # evidence, even if access to map_files is restricted.
                mapping_error = error
                break
        unresolved = False
        for raw in environment:
            # Only the unprivileged local observer may resolve environment
            # aliases. Never open caller paths as root or guess a foreign root.
            if os.geteuid() == 0 or namespace != local_namespace:
                unresolved = True
                continue
            try:
                references.add(str(Path(raw).resolve(strict=True)))
            except (OSError, RuntimeError):
                unresolved = True
        translations = set()
        unmapped = False
        for ref, mount_id in descriptors:
            entry = by_id.get(mount_id)
            if entry is None or not _inside(ref, entry[2]):
                # A foreign inherited FD may have no visible mount. Keep
                # positive evidence from the other descriptors as well.
                unmapped = True
                continue
            translations.add((ref, entry))
        for ref in references:
            # cwd, exe and maps lack an FD number. Include the underlying
            # mount as well as any more recent overmount of the same path.
            _covering_mount(ref, mounts, "unmapped_process_reference")
            translations.update((ref, entry) for entry in mounts if _inside(ref, entry[2]))
        for ref, (device, source, mountpoint) in translations:
            if device not in mapped:
                continue
            if source is None:
                raise ValueError("opaque_process_reference")
            relative = ref[len(mountpoint):].lstrip("/")
            fs_path = os.path.normpath(os.path.join(source, relative))
            # One reference may protect both a worktree and nested projects.
            while True:
                busy.update(mapped[device].get(fs_path, ()))
                if fs_path == "/":
                    break
                fs_path = os.path.dirname(fs_path)
        if unmapped:
            raise ValueError("unmapped_process_reference")
        if mapping_error is not None:
            raise mapping_error
        if unresolved and len(busy) != root_count:
            raise ValueError("unresolved_build_reference")

    _check_threads(proc, observed)
    return observed


def _check_threads(proc, observed):
    if len(observed) > 1:
        current = {thread for thread in (proc / "task").iterdir() if thread.name.isdigit()}
        if current != observed.keys():
            raise ValueError("process_threads_changed")
    checked = set()
    for thread, (namespace, fingerprint) in observed.items():
        if not os.path.samefile(thread / "root", "/"):
            raise ValueError("process_root_mismatch")
        if os.readlink(thread / "ns" / "mnt") != namespace:
            raise ValueError("process_threads_changed")
        if namespace in checked:
            continue
        checked.add(namespace)
        if hashlib.sha256(_read(thread / "mountinfo")).digest() != fingerprint:
            raise ValueError("process_mounts_changed")


# These are internal observation failure categories, never file or process data.
# Even the root helper reports only the stage and a bounded code to callers.
SAFE_FAILURE_CODES = {
    "process_file_too_large", "invalid_process_identity",
    "invalid_mountinfo_escape", "invalid_mountinfo_path",
    "missing_mountinfo", "invalid_mountinfo", "invalid_mountinfo_device",
    "unmapped_gc_root", "incomplete_process_threads",
    "process_threads_changed", "process_mounts_changed", "process_root_mismatch",
    "unmapped_process_reference", "ambiguous_process_mount",
    "opaque_process_reference", "unresolved_build_reference",
}


def _observation_failure(stage, exception):
    if isinstance(exception, ValueError):
        code = str(exception)
        return f"{stage}_{code}" if code in SAFE_FAILURE_CODES else f"{stage}_invalid"
    if isinstance(exception, OSError):
        # errno is numeric; path and exception messages are never returned.
        return f"{stage}_oserror_{exception.errno if exception.errno is not None else 'unknown'}"
    return f"{stage}_invalid"

def _version(identity):
    return identity[:2], identity[3], _dead(identity)


def observe(roots, uid, proc_root=Path("/proc"), *, _retry_exit=True):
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
        # Linux reserves these inodes for the initial PID and user
        # namespaces. An init name alone also matches isolated containers.
        namespaces = _namespaces(proc_root)
        host_info = _read(proc_root / "self" / "mountinfo")
        if (namespaces["pid"] != "pid:[4026531836]"
                or namespaces["user"] != "user:[4026531837]"
                or b"hidepid=" in host_info):
            error(0, "visibility_unknown")
        mount_namespace = namespaces["mnt"]
        processes = [p for p in proc_root.iterdir() if p.name.isdigit()]
        host_roots = None
    except (OSError, ValueError):
        return {"uid": uid, "busy": [], "unknown": True, "permission_only": False,
                "permission_denied": False,
                "errors": [{"pid": 0, "reason": "visibility_unknown"}]}
    observed_caller = False
    identities = {}
    observed = {}
    for proc in processes:
        try:
            identities[proc] = _identity(proc)
        except (FileNotFoundError, ProcessLookupError):
            if proc.exists():
                error(proc.name, "identity_missing_live_process_entry")
        except PermissionError:
            error(proc.name, "permission_denied")
        except (OSError, ValueError, KeyError) as exception:
            error(proc.name, _observation_failure("identity", exception))
    for proc, before in identities.items():
        if uid not in before[1] or _dead(before):
            continue
        stage = "identity"
        try:
            # Non-dumpable processes can have root-owned /proc directories even
            # though their real/effective/saved/filesystem UID is the caller's.
            if before[2] in {b"Z", b"X"}:
                error(proc.name, "leader_exited_with_live_threads")
            stage = "mount_namespace"
            process_namespace = os.readlink(proc / "ns" / "mnt")
            # Bind aliases and private thread file tables are possible even
            # when the group leader shares the observer's mount namespace.
            if host_roots is None:
                stage = "host_mountinfo"
                host_mounts = _mounts(proc_root / "self", raw=host_info)
                host_roots = _host_mount_roots(roots, host_mounts)
            stage = "foreign_mountinfo" if process_namespace != mount_namespace else "local_mountinfo"
            threads = _observe_threads(proc, before, host_roots, busy, mount_namespace, len(roots))
            observed[proc] = process_namespace, threads
            stage = "identity_recheck"
            after = _identity(proc)
            if (before[:2] != after[:2] or before[3] != after[3]
                    or os.readlink(proc / "ns" / "mnt") != process_namespace):
                error(proc.name, "process_changed")
            elif after[2] in {b"Z", b"X"} and not _dead(after):
                error(proc.name, "leader_exited_with_live_threads")
            elif not _dead(after):
                observed_caller = True
        except (FileNotFoundError, ProcessLookupError):
            # Missing cwd/exe/maps on a *live* process is not proof of exit.
            try:
                after = _identity(proc)
                if before[:2] != after[:2]:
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
    try:
        # A per-PID recheck alone misses changes while later PIDs are read.
        # Repeat the whole observation once on a clean exit. A new PID or
        # reused identity is never cleared by a partial scan.
        current = {p for p in proc_root.iterdir() if p.name.isdigit()}
        if not unknown and current < set(processes) and _retry_exit:
            result = observe(roots, uid, proc_root, _retry_exit=False)
            result["busy"] = sorted(busy.union(result["busy"]))
            return result
        if current != set(processes):
            error(0, "process_inventory_changed")
        if not unknown:
            for proc, (namespace, threads) in observed.items():
                _check_threads(proc, threads)
                if os.readlink(proc / "ns" / "mnt") != namespace:
                    error(proc.name, "process_changed")
            for proc in current:
                if proc not in identities or _version(_identity(proc)) != _version(identities[proc]):
                    error(proc.name, "process_changed")
            if {p for p in proc_root.iterdir() if p.name.isdigit()} != current:
                error(0, "process_inventory_changed")
        if _namespaces(proc_root) != namespaces:
            error(0, "visibility_unknown")
        if _read(proc_root / "self" / "mountinfo") != host_info:
            error(0, "host_mounts_changed")
    except (OSError, ValueError, KeyError) as exception:
        error(0, _observation_failure("inventory_recheck", exception))
    if not observed_caller and not unknown:
        error(0, "caller_visibility_unknown")
    if permission_denied:
        # An installed v3 helper cannot certify environment symlink targets
        # for a process which was inaccessible locally. Use it for busy hints
        # only; its successful response cannot remove that uncertainty.
        error(0, "environment_visibility_unknown")
    return {"uid": uid, "busy": sorted(busy), "unknown": unknown,
            "permission_only": permission_only, "permission_denied": permission_denied,
            "errors": errors}


def _roots(values, *, local=False):
    if not isinstance(values, list) or (not local and len(values) > MAX_ROOTS):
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
    if (not local["unknown"] or len(roots) > MAX_ROOTS or os.environ.get("CODEX_GUI_GC_PROCESS_HELPER") != "1"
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
        if not sys.platform.startswith("linux"):
            raise ValueError("unsupported_process_observer")
        roots = _roots(sorted({str(root) for root in roots}), local=True)
        result = inspect_usage(roots)
        last_observation.set({"source": result["source"], "unknown": result["unknown"],
                              "helper_failed": any(e["reason"] == "helper_unavailable" for e in result["errors"])})
        return {roots[index] for index in result["busy"]}, result["unknown"]
    except (OSError, ValueError, KeyError, TypeError):
        last_observation.set({"source": "local", "unknown": True, "helper_failed": False})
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
