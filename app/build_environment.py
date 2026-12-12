"""Bounded compiler caches and owned temporary directories for task subprocesses.

Compiler outputs stay in their individual worktrees. Only compiler caches are
shared; their directory, the compiler shims and task ownership records are kept
separate so a task never receives write access to another task's metadata.
"""
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import threading
from pathlib import Path

from .artifact_gc import exclusive_rename
from .ctx_config import task_cwd

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib


GIB = 1024 ** 3
TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
COMPILER = re.compile(r"(?:[A-Za-z0-9_.]+-)*(?:cc|c\+\+|gcc|g\+\+|clang|clang\+\+)(?:-\d+(?:\.\d+)*)?\Z")
RUST_WRAPPERS = ("RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "CARGO_BUILD_RUSTC_WRAPPER",
                 "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER")
C_COMPILERS = ("CC", "CXX", "HOSTCC", "HOSTCXX")
# 0.17 added client-side compilation; 0.20 also serializes concurrent UDS startup.
# A conventional sccache daemon compiles outside the calling task's sandbox.
MIN_SCCACHE = (0, 20, 0)
SCCACHE_CONFIG = b"# Codex GUI managed local cache; no distributed compiler configuration.\n"
MANAGED_VARIABLES = frozenset({"TMPDIR", "TMP", "TEMP", "CARGO_INCREMENTAL", "RUSTC_WRAPPER",
                              "SCCACHE_DIR", "SCCACHE_CACHE_SIZE", "SCCACHE_SERVER_UDS",
                              "SCCACHE_CLIENT_SIDE", "SCCACHE_CONF", "CCACHE_DIR", "CCACHE_MAXSIZE", "PATH"})


def matches_scratch_generation(path, record):
    """A stale sidecar can match a recycled inode. Require the original payload's nonce too."""
    token = record.get("generation")
    if record.get("version") != 2 or not isinstance(token, str) or not re.fullmatch("[a-f0-9]{32}", token):
        return False
    try:
        proof = (path / (".codex-gui-owner-" + token)).lstat()
    except FileNotFoundError:
        return False
    return (stat.S_ISREG(proof.st_mode) and proof.st_nlink == 1 and proof.st_size == 0
            and proof.st_uid == os.getuid() and stat.S_IMODE(proof.st_mode) == 0o600)


class BuildEnvironment:
    def __init__(self, settings):
        self.settings = settings
        self.home = Path(settings.home).expanduser().absolute()
        self.root = self.home / "build-cache"
        self.tmp_root = self.home / "tmp" / "tasks"
        self.owner_root = self.home / "tmp" / "owners"
        self.shim_root = self.root / "ccache-bin"
        self._versions = {}
        self._lock = threading.RLock()

    @property
    def enabled(self):
        return bool(getattr(self.settings, "build_cache_enabled", True))

    @property
    def max_gib(self):
        value = int(getattr(self.settings, "build_cache_max_gib", 20))
        if value < 1:
            raise ValueError("build cache limit must be at least 1 GiB")
        return value

    def _directory(self, path):
        """Create only plain directories beneath this GUI home."""
        path = Path(path)
        if not path.is_relative_to(self.home):
            raise ValueError("build directory is outside the GUI home")
        for current in (*reversed(self.home.parents), self.home):
            if current.is_symlink():
                raise ValueError("build directory has a symlink ancestor")
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        current = self.home
        for part in path.relative_to(self.home).parts:
            current = current / part
            if current.is_symlink():
                raise ValueError("build directory has a symlink ancestor")
            current.mkdir(exist_ok=True, mode=0o700)
            if not current.is_dir():
                raise ValueError("build directory is not a directory")
        return path

    @staticmethod
    def _read_record(path):
        if not path.exists() and not path.is_symlink():
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("temporary directory ownership record is not a regular file")
            raw = os.read(fd, 16_385)
            if len(raw) > 16_384:
                raise ValueError("temporary directory ownership record is too large")
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError("invalid temporary directory ownership record")
            return value
        finally:
            os.close(fd)

    def _task_tmp(self, task):
        task_id = str(task.get("id", ""))
        if not TASK_ID.fullmatch(task_id):
            raise ValueError("invalid task id for build temporary directory")
        worktree = Path(task["worktree"])
        if not worktree.is_absolute():
            raise ValueError("task worktree must be an absolute path")
        self._directory(self.tmp_root)
        self._directory(self.owner_root)
        # Serialize the two publications across GUI processes. No task
        # gets the metadata directory as a writable sandbox root.
        owners = os.open(self.owner_root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            fcntl.flock(owners, fcntl.LOCK_EX)
            return self._owned_tmp(task_id, worktree, owners)
        finally:
            os.close(owners)

    def _owned_tmp(self, task_id, worktree, owners):
        path = self.tmp_root / task_id
        owner = self.owner_root / f"{task_id}.json"
        record = self._read_record(owner)
        expected = {"task_id": task_id, "worktree": str(worktree), "path": str(path)}
        if record is not None and (record.get("version") not in (1, 2)
                                   or any(record.get(key) != value for key, value in expected.items())):
            raise ValueError("temporary directory ownership does not match the task")
        if path.is_symlink():
            raise ValueError("task temporary directory is a symlink")
        if path.exists():
            info = path.stat()
            if (not path.is_dir() or record is None or "retired" in record
                    or record.get("device") != info.st_dev or record.get("inode") != info.st_ino
                    or not matches_scratch_generation(path, record)):
                raise ValueError("existing temporary directory has no matching ownership record")
            return path
        # Stage on the destination filesystem under a name that cannot be
        # a task ID. Failure before publication leaves the normal path free.
        staged = Path(tempfile.mkdtemp(dir=self.tmp_root, prefix=".new-"))
        directory = os.open(staged, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            info = os.fstat(directory)
            token = secrets.token_hex(16)
            proof = os.open(".codex-gui-owner-" + token, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                            0o600, dir_fd=directory)
            os.close(proof)
            os.fsync(directory)
            expected.update(version=2, device=info.st_dev, inode=info.st_ino, generation=token)
            if not os.path.samestat(info, staged.lstat()) or not matches_scratch_generation(staged, expected):
                raise ValueError("temporary directory ownership changed during creation")
        finally:
            os.close(directory)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=self.owner_root, prefix=f".{task_id}.",
                                             suffix=".json", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(expected, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, owner)
            temporary = None
            os.fsync(owners)
            parent = os.open(self.tmp_root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
            try:
                exclusive_rename(parent, staged.name, parent, path.name)
                os.fsync(parent)
            finally:
                os.close(parent)
            if not os.path.samestat(info, path.lstat()) or not matches_scratch_generation(path, expected):
                raise ValueError("temporary directory ownership changed during publication")
        except Exception:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            # An unpublished generation stays ineligible. Never clean up
            # through a name that may already denote another directory.
            raise
        return path

    def _version(self, binary):
        try:
            info = Path(binary).stat()
            key = (binary, info.st_mtime_ns, info.st_size)
        except OSError:
            return "", None
        if key not in self._versions:
            try:
                result = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=5,
                                        check=False)
                match = re.search(r"\bsccache\s+(\d+)\.(\d+)\.(\d+)([^\s]*)", result.stdout)
                if result.returncode == 0 and match and not match.group(4):
                    self._versions[key] = (match.group(0), tuple(map(int, match.groups()[:3])))
                else:
                    self._versions[key] = ("", None)
            except (OSError, subprocess.SubprocessError):
                self._versions[key] = ("", None)
        return self._versions[key]

    def _sccache(self, env):
        binary = shutil.which("sccache", path=env.get("PATH", os.defpath))
        binary = str(Path(binary).absolute()) if binary else None
        directory = self.root / "sccache"
        socket = directory / "server.sock"
        result = {"available": bool(binary), "enabled": False, "binary": binary, "path": str(directory),
                  "max_bytes": self.max_gib * GIB, "socket": str(socket), "version": "", "reason": "not_installed"}
        if not binary:
            return result
        version, numbers = self._version(binary)
        result["version"] = version
        if not self.enabled:
            result["reason"] = "disabled"
        elif any(name in env for name in RUST_WRAPPERS) or any(name.startswith("SCCACHE_") for name in env):
            result["reason"] = "user_configured"
        elif any(name in env and env[name].lower() not in {"0", "false"} for name in (
                "CARGO_INCREMENTAL", "CARGO_BUILD_INCREMENTAL")) or any(
                name.startswith("CARGO_PROFILE_") and name.endswith("_INCREMENTAL")
                and value.lower() not in {"0", "false"} for name, value in env.items()):
            # Explicit incremental=1 errors in sccache without an additional
            # opt-in. Preserve the user's build policy instead of changing it.
            result["reason"] = "user_incremental_configuration"
        elif os.name != "posix":
            result["reason"] = "managed_socket_unsupported"
        elif numbers is None or numbers < MIN_SCCACHE:
            result["reason"] = "requires_sccache_0.20_client_side"
        elif len(os.fsencode(socket)) > 100:
            result["reason"] = "managed_socket_path_too_long"
        else:
            result.update(enabled=True, reason="ready")
        return result

    def _compilers(self, env):
        names = set()
        for entry in env.get("PATH", os.defpath).split(os.pathsep):
            directory = Path(entry or os.curdir)
            if directory.absolute().is_relative_to(self.shim_root):
                continue
            try:
                for path in directory.iterdir():
                    if COMPILER.fullmatch(path.name) and path.is_file() and os.access(path, os.X_OK):
                        names.add(path.name)
            except OSError:
                continue
        return sorted(names)

    def _ccache(self, env):
        binary = shutil.which("ccache", path=env.get("PATH", os.defpath))
        binary = str(Path(binary).absolute()) if binary else None
        names = self._compilers(env) if binary else []
        result = {"available": bool(binary), "enabled": False, "binary": binary,
                  "path": str(self.root / "ccache"), "max_bytes": self.max_gib * GIB,
                  "compilers": names, "coverage": "PATH compiler commands; absolute compiler paths are unchanged",
                  "reason": "not_installed"}
        if not binary:
            return result
        if not self.enabled:
            result["reason"] = "disabled"
        elif any(name.startswith("CCACHE_") for name in env) or any(
                name in env and (not env[name] or any(char.isspace() for char in env[name])) for name in C_COMPILERS):
            result["reason"] = "user_configured"
        elif os.name != "posix":
            result["reason"] = "compiler_shims_unsupported"
        elif not names:
            result["reason"] = "no_path_compilers"
        else:
            result.update(enabled=True, reason="ready")
        return result

    def status(self):
        env = dict(os.environ)
        return {"enabled": self.enabled, "max_gib": self.max_gib, "root": str(self.root),
                "tmp_root": str(self.tmp_root), "owner_root": str(self.owner_root),
                "sccache": self._sccache(env), "ccache": self._ccache(env),
                "notes": ["Compiler outputs remain isolated in their worktrees.",
                          "An already running managed sccache daemon keeps its startup cache size until it exits."]}

    @staticmethod
    def _cargo_configured(task, env):
        cwd = Path(task_cwd(task)).absolute()
        locations = {base / ".cargo" / name for base in (cwd, *cwd.parents) for name in ("config", "config.toml")}
        cargo_home = cwd / (env.get("CARGO_HOME") or Path.home() / ".cargo")
        locations.update(cargo_home / name for name in ("config", "config.toml"))
        locations.update(base / "Cargo.toml" for base in (cwd, *cwd.parents))

        def incremental(table):
            return isinstance(table, dict) and ("incremental" in table or any(incremental(v) for v in table.values()))

        for path in locations:
            try:
                try:
                    if not stat.S_ISREG(path.lstat().st_mode):
                        return True
                    with path.open(encoding="utf-8") as config_file:
                        raw = config_file.read(1024 * 1024 + 1)
                    if len(raw) > 1024 * 1024:
                        return True
                except FileNotFoundError:
                    continue
                if tomllib is None:
                    return True  # No usable parser means no permission to override the project.
                config = tomllib.loads(raw)
                build = config.get("build", {})
                configured_env = config.get("env", {})
                if ("include" in config or not isinstance(build, dict) or not isinstance(configured_env, dict)
                        or "incremental" in build or incremental(config.get("profile"))
                        or "CARGO_BUILD_INCREMENTAL" in configured_env
                        or any(k.startswith("CARGO_PROFILE_") and k.endswith("_INCREMENTAL") for k in configured_env)
                        or any(key in build for key in ("rustc-wrapper", "rustc-workspace-wrapper"))
                        or any(key in configured_env for key in (*RUST_WRAPPERS, "CARGO_INCREMENTAL"))
                        or any(key.startswith("SCCACHE_") for key in configured_env)):
                    return True
            except (OSError, UnicodeError, ValueError):
                return True  # An unreadable configuration is not permission to override it.
        return False

    def _sccache_config(self):
        self._directory(self.root)
        path = self.root / "sccache.toml"
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        try:
            try:
                fd = os.open(path, flags)
            except FileNotFoundError:
                # link publishes complete bytes and never replaces the winner
                # of another GUI process's simultaneous first-time setup.
                fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".sccache-")
                try:
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(SCCACHE_CONFIG)
                        stream.flush()
                        os.fsync(stream.fileno())
                    try:
                        os.link(tmp, path)
                    except FileExistsError:
                        pass
                finally:
                    os.unlink(tmp)
                fd = os.open(path, flags)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_mode & 0o022 or os.read(fd, len(SCCACHE_CONFIG) + 1) != SCCACHE_CONFIG):
                    raise ValueError("managed sccache configuration was replaced")
            finally:
                os.close(fd)
        except OSError as error:
            if error.errno != errno.ELOOP:
                raise
            raise ValueError("managed sccache configuration was replaced") from error
        return path

    def _compiler_shims(self, binary, names):
        # Preserve the PATH of running tasks when compilers appear or disappear.
        names = sorted(set(names))
        identity = b"\0".join(os.fsencode(value) for value in (binary, *names))
        directory = self.shim_root / hashlib.sha256(identity).hexdigest()[:16]
        self._directory(directory)
        for name in names:
            path = directory / name
            try:
                path.symlink_to(binary)
            except FileExistsError:
                if not path.is_symlink() or os.readlink(path) != binary:
                    raise ValueError("managed compiler shim was replaced")
        if sorted(os.listdir(directory)) != names:
            raise ValueError("unexpected managed compiler shim")
        return directory

    def prepare(self, task):
        prepared = {**task, "build_env": {}, "build_writable_roots": [], "build_environment_notes": []}
        if task.get("sandbox") != "workspace-write":
            return prepared
        env = dict(os.environ)
        values, roots, notes = prepared["build_env"], prepared["build_writable_roots"], prepared["build_environment_notes"]
        with self._lock:
            temporary = self._task_tmp(task)
            values.update(TMPDIR=str(temporary), TMP=str(temporary), TEMP=str(temporary))
            roots.append(str(temporary))
            if not self.enabled:
                return prepared
            cargo_configured = self._cargo_configured(task, env)
            if not cargo_configured and "CARGO_INCREMENTAL" not in env and "CARGO_BUILD_INCREMENTAL" not in env and not any(
                    name.startswith("CARGO_PROFILE_") and name.endswith("_INCREMENTAL") for name in env):
                values["CARGO_INCREMENTAL"] = "0"

            rust = self._sccache(env)
            if rust["enabled"] and cargo_configured:
                rust.update(enabled=False, reason="user_cargo_wrapper")
            if rust["enabled"]:
                self._directory(Path(rust["path"]))
                config = self._sccache_config()
                values.update(RUSTC_WRAPPER=rust["binary"], SCCACHE_DIR=rust["path"],
                              SCCACHE_CACHE_SIZE=f"{self.max_gib}G", SCCACHE_SERVER_UDS=rust["socket"],
                              SCCACHE_CLIENT_SIDE="1", SCCACHE_CONF=str(config))
                roots.append(rust["path"])
            else:
                notes.append("Managed Rust compiler cache: " + rust["reason"])

            native = self._ccache(env)
            if native["enabled"]:
                self._directory(Path(native["path"]))
                shims = self._compiler_shims(native["binary"], native["compilers"])
                values.update(CCACHE_DIR=native["path"], CCACHE_MAXSIZE=f"{self.max_gib}GiB",
                              PATH=str(shims) + os.pathsep + env.get("PATH", os.defpath))
                roots.append(native["path"])
            else:
                notes.append("Managed C/C++ compiler cache: " + native["reason"])
        return prepared
