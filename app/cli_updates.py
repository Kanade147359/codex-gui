"""Read-only Codex CLI update checks, independent of task and app-server lifecycles."""
import asyncio
import json
import logging
import os
import re
import shutil
import signal
import time
from contextlib import suppress
from pathlib import Path
from typing import Literal

import httpx
from pydantic import (
    BaseModel,
    Field,
    StrictBool,
    ValidationError,
    field_validator,
    model_validator,
)
from semver import Version

from .database import Database

log = logging.getLogger(__name__)
SOURCES = {
    "GitHub": "https://api.github.com/repos/openai/codex/releases/latest",
    "npm": "https://registry.npmjs.org/@openai%2fcodex/latest",
    "Homebrew": "https://formulae.brew.sh/api/cask/codex.json",
}
SETTINGS_KEY = "cli_updates.settings"
CACHE_KEY = "cli_updates.cache"
CLI_TIMEOUT = 5
NETWORK_TIMEOUT = 10
VERSION_BYTES = 4096
REAP_TIMEOUT = 0.5
STOP_TIMEOUT = 1.0
PROBE_ENV = ("HOME", "PATH", "LANG", "LC_ALL", "LC_CTYPE", "CODEX_HOME",
             "WSL_INTEROP", "WSLENV", "WSL_DISTRO_NAME")
VERSION_LINE = re.compile(r"codex(?:-cli)?[ \t]+(\S+)", re.IGNORECASE)


class UpdatesStopped(RuntimeError):
    """The application is shutting down and cannot accept another check."""


class UpdateSettings(BaseModel):
    enabled: StrictBool = True
    interval_hours: Literal[1, 3, 6, 12, 24] = 6

    @field_validator("interval_hours", mode="before")
    @classmethod
    def require_integer(cls, value):
        if type(value) is not int:
            raise ValueError("Expected an integer hour interval")
        return value


class CheckResult(BaseModel):
    status: Literal["unchecked", "available", "current", "missing", "cli_error", "relative_path",
                    "cli_timeout", "network_error", "network_timeout", "parse_error", "release_parse_error",
                    "github_api_error", "check_error"] = "unchecked"
    path: str | None = None
    source: str | None = None
    current: str | None = None
    latest: str | None = None
    checked_at: float | None = None
    failures: int = Field(default=0, ge=0, le=10)
    executable: str | None = None
    http_status: int | None = None

    @model_validator(mode="after")
    def validate_cached_comparison(self):
        if self.status in ("available", "current"):
            if not self.checked_at or not self.path or not self.current or not self.latest:
                raise ValueError("Incomplete cached comparison")
            latest = Version.parse(self.latest)
            if latest.prerelease or (Version.parse(self.current) < latest) != (self.status == "available"):
                raise ValueError("Inconsistent cached comparison")
        return self


def depends_on_cwd(command: str) -> bool:
    if os.path.dirname(command):
        return not os.path.isabs(command)
    # An empty entry also searches the current working directory. Later relative
    # entries are harmless if an absolute entry already resolves the executable.
    entries = os.get_exec_path()
    for index, directory in enumerate(entries):
        if not os.path.isabs(directory):
            return not index or not shutil.which(command, path=os.pathsep.join(entries[:index]))
    return False


def locate(command: str) -> tuple[str, str, str] | None:
    """Keep the launcher path for execution, follow symlinks for distribution detection."""
    found = shutil.which(command)
    if not found:
        return None
    path = Path(found).absolute()
    target = path.resolve()
    source = "GitHub"
    if re.search(r"/node_modules/@openai/codex(?:-(?:linux|darwin|win32)-(?:x64|arm64))?/", str(target)):
        source = "npm"
    elif any(part in target.parts for part in ("Caskroom", "Cellar")):
        source = "Homebrew"
    stat = target.stat()
    return str(path), source, f"{target}:{stat.st_ino}:{stat.st_mtime_ns}"


async def _version_output(proc: asyncio.subprocess.Process, reader: asyncio.StreamReader) -> bytearray:
    output = bytearray()
    while chunk := await reader.read(VERSION_BYTES):
        output.extend(chunk)
        if len(output) > VERSION_BYTES:
            raise ValueError("Unexpected CLI version size")
    proc.stdin.close()  # EOF releases the group leader after all writers closed.
    await proc.wait()
    return output


def parse_installed_version(output: bytes | bytearray) -> Version:
    lines = [line.strip() for line in output.decode("utf-8-sig", errors="replace").splitlines() if line.strip()]
    labeled = set()
    bare = set()
    for line in lines:
        match = VERSION_LINE.fullmatch(line)
        with suppress(ValueError):
            version = Version.parse((match[1] if match else line).removeprefix("v"))
            (labeled if match else bare).add(str(version))
    candidates = labeled or bare
    if len(candidates) == 1:
        return Version.parse(candidates.pop())
    raise ValueError("Expected one Codex version")


async def installed_version(path: str) -> Version:
    # Own the read end separately. asyncio's subprocess PIPE can keep wait() blocked
    # after the direct child exits if a detached descendant inherited its stdout.
    reader = asyncio.StreamReader(limit=VERSION_BYTES)
    read_fd, write_fd = os.pipe()
    pipe = os.fdopen(read_fd, "rb", buffering=0)
    transport = None
    try:
        with os.fdopen(write_fd, "wb") as writer:
            transport, _ = await asyncio.get_running_loop().connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(reader), pipe)
            proc = await asyncio.create_subprocess_exec(
                # Keep a session leader until EOF so a wrapper exiting before
                # its helpers cannot leave an unowned process group on timeout.
                # Route only the CLI's stderr to the pipe. The waiting shell
                # must retain no write descriptor after closing its stdout.
                # Pass the path as data, never interpolate it into shell source.
                "/bin/sh", "-c", '"$1" --version </dev/null 2>&1; rc=$?; exec 1>&-; read -r done; exit "$rc"',
                "codex-version", path, start_new_session=True, stdin=asyncio.subprocess.PIPE,
                stdout=writer, stderr=asyncio.subprocess.DEVNULL,
                env={k: os.environ[k] for k in PROBE_ENV if k in os.environ})
        try:
            output = await asyncio.wait_for(_version_output(proc, reader), CLI_TIMEOUT)
        finally:
            if proc.returncode is None:
                # Only the group created for this probe. Never follow a detached child.
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await asyncio.wait_for(proc.wait(), REAP_TIMEOUT)
    finally:
        if transport is None:
            pipe.close()
        else:
            transport.close()
    if proc.returncode:
        raise OSError("Codex version probe failed")
    return parse_installed_version(output)


def stable_version(source: str, data: object) -> Version:
    if not isinstance(data, dict) or not data:
        raise ValueError("Empty or invalid release metadata")
    value = data.get("version")
    if source == "GitHub":
        if data.get("draft") is not False or data.get("prerelease") is not False:
            raise ValueError("Not a published stable release")
        value = data.get("tag_name")
    if not isinstance(value, str) or not value:
        raise ValueError("Missing release version")
    version = Version.parse(value.removeprefix("rust-v").removeprefix("v"))
    if version.prerelease:
        raise ValueError("Not a stable version")
    return version


async def fetch_latest(source: str) -> Version:
    # Fixed public URLs only. Never inherit proxy credentials, follow redirects or send local metadata.
    accept = "application/vnd.github+json" if source == "GitHub" else "application/json"
    async with (
        httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=NETWORK_TIMEOUT) as client,
        client.stream("GET", SOURCES[source], headers={"Accept": accept}) as response,
    ):
        response.raise_for_status()
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body.extend(chunk)
            if len(body) > 2 * 1024 * 1024:
                raise ValueError("Unexpected release size")
    return stable_version(source, json.loads(body))


class CLIUpdates:
    def __init__(self, db: Database, command: str, backend: str = "app-server"):
        self.db = db
        self.command = command
        stored = db.get_settings("cli_updates.")
        try:
            self.settings = UpdateSettings.model_validate_json(stored.get(SETTINGS_KEY, "{}"))
        except ValidationError:
            self.settings = UpdateSettings(enabled=False)
        try:
            self.result = CheckResult.model_validate_json(stored.get(CACHE_KEY, "{}"))
        except ValidationError:
            self.result = CheckResult()
        # exec resolves ./codex relative to each task's cwd, which can differ from the GUI's.
        self.per_task = backend == "exec"
        self.fixed_relative = self.per_task and bool(os.path.dirname(command)) and not os.path.isabs(command)
        if self.fixed_relative:
            self.result = CheckResult(status="relative_path", path=command)
        self._validating_cache = self.result.checked_at is not None
        self.wake = asyncio.Event()
        self._inflight: asyncio.Task | None = None
        self._periodic: asyncio.Task | None = None
        self._stopping = False

    def configure(self, settings: UpdateSettings):
        self.db.set_setting(SETTINGS_KEY, settings.model_dump_json())
        self.settings = settings
        self.wake.set()

    def snapshot(self):
        result = CheckResult() if self._validating_cache else self.result
        return {**self.settings.model_dump(), **result.model_dump(exclude={"executable", "failures"}),
                "checking": self._validating_cache or (self._inflight is not None and not self._inflight.done())}

    def delay(self) -> float | None:
        if not self.settings.enabled or self.fixed_relative:
            return None
        result = self.result
        now = time.time()
        if result.checked_at is None or result.checked_at > now:
            return 0
        interval = self.settings.interval_hours * 3600
        if result.failures:
            interval = min(interval, 300 * 2 ** (result.failures - 1))
        return max(0, result.checked_at + interval - now)

    def start(self):
        if not self._stopping and self._periodic is None:
            self._periodic = asyncio.create_task(self.run())

    async def run(self):
        if self._stopping:
            return
        self._periodic = asyncio.current_task()
        # A replacement, changed PATH or new CODEX_BIN invalidates even a fresh cache.
        cached = self.result
        if cached.checked_at is not None and self.per_task and await asyncio.to_thread(depends_on_cwd, self.command):
            self.result = CheckResult(status="relative_path", path=self.command)
            self._validating_cache = False
        elif cached.checked_at is not None:
            try:
                identity = await asyncio.to_thread(locate, self.command)
            except (OSError, RuntimeError):
                identity = None
            previous = (cached.path, cached.source, cached.executable) if cached.path else None
            if cached is self.result and identity != previous:
                self.result = CheckResult()
            self._validating_cache = False
        while not self._stopping:
            self.wake.clear()
            delay = self.delay()
            if delay == 0:
                await self.check()
                continue
            try:
                await asyncio.wait_for(self.wake.wait(), delay)
            except asyncio.TimeoutError:
                pass

    async def stop(self):
        # Close admission before yielding. Repeated shutdown must not cancel a reap in progress.
        tasks = [t for t in (self._periodic, self._inflight) if t and not t.done()]
        if not self._stopping:
            self._stopping = True
            self._validating_cache = False
            for task in tasks:
                task.cancel()
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=STOP_TIMEOUT)
            if pending:
                log.warning("CLI update shutdown exceeded its deadline")

    def request_check(self) -> asyncio.Task:
        # The loop and all HTTP handlers share one event loop. Publish before yielding.
        if self._stopping:
            raise UpdatesStopped()
        if self._inflight is None or self._inflight.done():
            self._inflight = asyncio.create_task(self._refresh())
        return self._inflight

    async def check(self):
        await asyncio.shield(self.request_check())
        return self.snapshot()

    async def _compare(self, result):
        try:
            identity = await asyncio.to_thread(locate, self.command)
            if self._stopping:
                return
            if identity is None:
                result.status = "missing"
                return
            result.path, result.source, result.executable = identity
            current = await installed_version(result.path)
        except asyncio.TimeoutError:
            result.status = "cli_timeout"
            return
        except (OSError, RuntimeError):
            result.status = "cli_error"
            return
        except ValueError:
            result.status = "parse_error"
            return
        if self._stopping:
            return

        result.current = str(current)
        try:
            latest = await asyncio.wait_for(fetch_latest(result.source), NETWORK_TIMEOUT)
        except (asyncio.TimeoutError, httpx.TimeoutException):
            result.status = "network_timeout"
        except ValueError:
            result.status = "release_parse_error"
        except httpx.HTTPStatusError as exc:
            result.status = "github_api_error" if result.source == "GitHub" else "network_error"
            result.http_status = exc.response.status_code
        except (OSError, httpx.HTTPError):
            result.status = "network_error"
        else:
            result.latest = str(latest)
            result.status = "available" if current < latest else "current"

    async def _refresh(self):
        if self.fixed_relative:
            return
        if self.per_task and await asyncio.to_thread(depends_on_cwd, self.command):
            self.result = CheckResult(status="relative_path", path=self.command, checked_at=time.time(), failures=1)
            self._validating_cache = False
            self.wake.set()
            return
        result = CheckResult()
        try:
            await self._compare(result)
        except Exception:
            log.exception("Codex CLI update check failed")
            result.status = "check_error"
        if self._stopping:
            return  # A late result must not write to the closing database.
        if result.status not in ("available", "current"):
            result.failures = min(10, self.result.failures + 1)
        result.checked_at = time.time()
        self.result = result
        self._validating_cache = False
        try:
            self.db.set_setting(CACHE_KEY, result.model_dump_json())
        except Exception:
            log.exception("Could not cache Codex CLI check")
        self.wake.set()
