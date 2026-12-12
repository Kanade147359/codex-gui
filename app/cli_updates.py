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
    status: Literal["unchecked", "available", "current", "missing", "cli_error",
                    "network_error", "parse_error", "check_error"] = "unchecked"
    path: str | None = None
    source: str | None = None
    current: str | None = None
    latest: str | None = None
    checked_at: float | None = None
    failures: int = Field(default=0, ge=0, le=10)
    executable: str | None = None

    @model_validator(mode="after")
    def validate_cached_comparison(self):
        if self.status in ("available", "current"):
            if not self.checked_at or not self.path or not self.current or not self.latest:
                raise ValueError("Incomplete cached comparison")
            latest = Version.parse(self.latest)
            if latest.prerelease or (Version.parse(self.current) < latest) != (self.status == "available"):
                raise ValueError("Inconsistent cached comparison")
        return self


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


async def _version_output(proc: asyncio.subprocess.Process) -> bytearray:
    assert proc.stdout is not None
    output = bytearray()
    while chunk := await proc.stdout.read(VERSION_BYTES):
        output.extend(chunk)
        if len(output) > VERSION_BYTES:
            raise ValueError("Unexpected CLI version size")
    await proc.wait()
    return output


async def installed_version(path: str) -> Version:
    proc = await asyncio.create_subprocess_exec(
        path, "--version", start_new_session=True, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=VERSION_BYTES,
        env={k: os.environ[k] for k in ("HOME", "PATH", "LANG", "CODEX_HOME") if k in os.environ})
    try:
        output = await asyncio.wait_for(_version_output(proc), CLI_TIMEOUT)
    except (asyncio.CancelledError, asyncio.TimeoutError, ValueError):
        # npm launchers may leave a child holding the output pipe. Only stop this probe's session.
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        # Drain the bounded pipe after termination so a paused reader cannot block wait().
        await proc.communicate()
        raise
    if proc.returncode:
        raise OSError("Codex version probe failed")
    version = output.decode().strip().removeprefix("codex-cli ").removeprefix("codex ")
    return Version.parse(version.strip().removeprefix("v"))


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
    async with (
        httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=NETWORK_TIMEOUT) as client,
        client.stream("GET", SOURCES[source], headers={"Accept": "application/json"}) as response,
    ):
        response.raise_for_status()
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body.extend(chunk)
            if len(body) > 2 * 1024 * 1024:
                raise ValueError("Unexpected release size")
    return stable_version(source, json.loads(body))


class CLIUpdates:
    def __init__(self, db: Database, command: str):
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
        self._validating_cache = self.result.checked_at is not None
        self.wake = asyncio.Event()
        self._inflight: asyncio.Task | None = None

    def configure(self, settings: UpdateSettings):
        self.db.set_setting(SETTINGS_KEY, settings.model_dump_json())
        self.settings = settings
        self.wake.set()

    def snapshot(self):
        result = CheckResult() if self._validating_cache else self.result
        return {**self.settings.model_dump(), **result.model_dump(exclude={"executable", "failures"}),
                "checking": self._validating_cache or (self._inflight is not None and not self._inflight.done())}

    def delay(self) -> float | None:
        if not self.settings.enabled:
            return None
        result = self.result
        now = time.time()
        if result.checked_at is None or result.checked_at > now:
            return 0
        interval = self.settings.interval_hours * 3600
        if result.failures:
            interval = min(interval, 300 * 2 ** (result.failures - 1))
        return max(0, result.checked_at + interval - now)

    async def run(self):
        # A replacement, changed PATH or new CODEX_BIN invalidates even a fresh cache.
        cached = self.result
        if cached.checked_at is not None:
            try:
                identity = await asyncio.to_thread(locate, self.command)
            except (OSError, RuntimeError):
                identity = None
            previous = (cached.path, cached.source, cached.executable) if cached.path else None
            if cached is self.result and identity != previous:
                self.result = CheckResult()
            self._validating_cache = False
        while True:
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
        if self._inflight and not self._inflight.done():
            self._inflight.cancel()
            await asyncio.gather(self._inflight, return_exceptions=True)

    async def check(self):
        # The loop and all HTTP handlers share one event loop. Publish before yielding.
        if self._inflight is None or self._inflight.done():
            self._inflight = asyncio.create_task(self._refresh())
        await asyncio.shield(self._inflight)
        return self.snapshot()

    async def _refresh(self):
        result = CheckResult()
        try:
            identity = await asyncio.to_thread(locate, self.command)
            if identity is None:
                result.status = "missing"
            else:
                result.path, result.source, result.executable = identity
                current = await installed_version(result.path)
                result.current = str(current)
                latest = await asyncio.wait_for(fetch_latest(result.source), NETWORK_TIMEOUT)
                result.latest = str(latest)
                result.status = "available" if current < latest else "current"
        except ValueError:
            result.status = "parse_error"
        except (OSError, asyncio.TimeoutError, httpx.HTTPError):
            result.status = "network_error" if result.current else "cli_error"
        except Exception:
            log.exception("Codex CLI update check failed")
            result.status = "check_error"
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
