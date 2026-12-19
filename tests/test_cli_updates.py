import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import FakeRunner, wait_for
from fastapi.testclient import TestClient
from semver import Version
from test_api import wait_done

from app import cli_updates as cli
from app.cli_updates import CLIUpdates, UpdateSettings, locate
from app.main import create_app


@pytest.fixture
def executable(tmp_path, monkeypatch):
    path = tmp_path / "my-codex"
    path.write_text('#!/bin/sh\n[ "$#" = 1 ] && [ "$1" = "--version" ] || exit 1\necho codex-cli 0.9.9\n')
    path.chmod(0o755)
    monkeypatch.setattr(cli, "locate", locate)
    monkeypatch.setattr(cli, "fetch_latest", AsyncMock(return_value=Version.parse("0.10.0")))
    return str(path)


@pytest.mark.parametrize("target,source", [
    ("lib/node_modules/@openai/codex/bin/codex.js", "npm"),
    ("lib/node_modules/@openai/codex-linux-x64/vendor/bin/codex", "npm"),
    ("homebrew/Caskroom/codex/1.2.3/codex-aarch64-apple-darwin", "Homebrew"),
    ("mnt/c/Program Files/codex/codex.exe", "GitHub"),
    (".codex/packages/standalone/releases/1.2.3/bin/codex", "GitHub"),
])
def test_path_and_distribution(tmp_path, executable, monkeypatch, target, source):
    real = tmp_path / target
    real.parent.mkdir(parents=True)
    Path(executable).rename(real)
    launcher = tmp_path / "codex"
    launcher.symlink_to(real)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert locate("codex")[:2] == (str(launcher), source)
    assert locate(str(launcher))[:2] == (str(launcher), source)


@pytest.mark.parametrize("installed,latest,expected", [
    ("0.9.9", "0.10.0", "available"),
    ("1.0.0+local", "1.0.0+build", "current"),
    ("1.0.0-rc.5", "1.0.0", "available"),
    ("1.1.0-alpha.1", "1.0.9", "current"),
    ("2.0.0", "1.99.99", "current"),
])
def test_semver(db, executable, monkeypatch, installed, latest, expected):
    monkeypatch.setattr(cli, "installed_version", AsyncMock(return_value=Version.parse(installed)))
    cli.fetch_latest.return_value = Version.parse(latest)
    result = asyncio.run(CLIUpdates(db, executable).check())
    assert result["status"] == expected
    assert (result["current"], result["latest"]) == (installed, latest)


@pytest.mark.parametrize("source,data", [
    ("GitHub", {"tag_name": "rust-v1.2.3", "prerelease": True, "draft": False}),
    ("GitHub", {"tag_name": "rust-v1.2.3", "prerelease": False, "draft": True}),
    ("GitHub", {"tag_name": "rust-v1.2.3-alpha.1", "prerelease": False, "draft": False}),
    ("npm", {"version": "1.2.3-beta.0"}), ("Homebrew", {"version": "1.2.3-rc.4"}),
    ("npm", {"version": "01.2.3"}), ("npm", {}), ("npm", []),
])
def test_reject_unstable_or_invalid(source, data):
    with pytest.raises(ValueError):
        cli.stable_version(source, data)


def test_anonymous_fixed_sources(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://invalid.invalid")
    monkeypatch.setenv("GITHUB_TOKEN", "private")
    client = httpx.AsyncClient
    requests = []

    def respond(request):
        requests.append(str(request.url))
        assert not {"authorization", "cookie", "proxy-authorization", "referer"}.intersection(request.headers)
        assert request.method == "GET" and not request.content
        data = ({"tag_name": "rust-v1.0.1", "prerelease": False, "draft": False}
                if request.url.host == "api.github.com" else {"version": "1.0.2"})
        return httpx.Response(200, json=data)

    def isolated(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", isolated)
    assert [str(asyncio.run(cli.fetch_latest(s))) for s in cli.SOURCES] == ["1.0.1", "1.0.2", "1.0.2"]
    assert requests == list(cli.SOURCES.values())


def test_local_failures_do_not_contact_registry(db, executable, monkeypatch):
    service = CLIUpdates(db, executable)
    path = Path(executable)
    path.write_text("#!/bin/sh\necho unknown\n")
    assert asyncio.run(service.check())["status"] == "parse_error"
    path.write_text("#!/bin/sh\necho codex-cli 0.9.9\nexit 1\n")
    assert asyncio.run(service.check())["status"] == "cli_error"
    monkeypatch.setattr(cli, "CLI_TIMEOUT", .05)
    path.write_text("#!/bin/sh\nsleep 5 &\nwait\n")
    assert asyncio.run(asyncio.wait_for(service.check(), 2))["status"] == "cli_timeout"
    path.unlink()
    assert asyncio.run(service.check())["status"] == "missing"
    cli.fetch_latest.assert_not_awaited()


@pytest.mark.parametrize("version_output", [
    "echo 'launcher warning'; printf 'codex-cli 0.9.9\\r\\n'",
    "echo 'launcher warning'; echo 'codex-cli 0.9.9' >&2",
    "echo 'launcher warning' >&2; echo 0.9.9",
    "echo 'codex-cli warning'; echo 'codex-cli 0.9.9'",
    "echo v0.9.9",
])
def test_version_probe_accepts_launcher_output(db, executable, version_output):
    Path(executable).write_text(f"#!/bin/sh\n{version_output}\n")
    assert asyncio.run(CLIUpdates(db, executable).check())["current"] == "0.9.9"


def test_version_probe_keeps_wsl_interop_environment_without_tokens(db, executable, monkeypatch):
    for name, value in {"WSL_INTEROP": "/run/WSL/test_interop", "WSLENV": "PATH/l",
                        "WSL_DISTRO_NAME": "test", "GITHUB_TOKEN": "private"}.items():
        monkeypatch.setenv(name, value)
    Path(executable).write_text("""#!/bin/sh
[ "$WSL_INTEROP" = /run/WSL/test_interop ] &&
[ "$WSLENV" = PATH/l ] &&
[ "$WSL_DISTRO_NAME" = test ] &&
[ -z "${GITHUB_TOKEN+x}" ] || exit 1
echo codex-cli 0.9.9
""")
    assert asyncio.run(CLIUpdates(db, executable).check())["status"] == "available"


def test_version_probe_rejects_ambiguous_output(db, executable):
    Path(executable).write_text("#!/bin/sh\necho codex-cli 0.9.9\necho codex-cli 0.10.0\n")
    assert asyncio.run(CLIUpdates(db, executable).check())["status"] == "parse_error"
    cli.fetch_latest.assert_not_awaited()


def test_github_api_error_keeps_installed_version_and_http_status(db, executable):
    request = httpx.Request("GET", cli.SOURCES["GitHub"])
    cli.fetch_latest.side_effect = httpx.HTTPStatusError(
        "rate limited", request=request, response=httpx.Response(403, request=request))
    first = CLIUpdates(db, executable)
    result = asyncio.run(first.check())
    assert (result["status"], result["current"], result["http_status"]) == ("github_api_error", "0.9.9", 403)
    assert result["latest"] is None and CLIUpdates(db, executable).result.http_status == 403


def test_version_probe_rejects_excessive_output(db, executable):
    Path(executable).write_text("#!/bin/sh\nprintf '%10000s' ' '\necho codex-cli 0.9.0\n")
    result = asyncio.run(CLIUpdates(db, executable).check())
    assert result["status"] == "parse_error"
    cli.fetch_latest.assert_not_awaited()


def test_replaced_cli_cannot_publish_cached_notice_during_startup(db, executable):
    first = CLIUpdates(db, executable)
    first.configure(UpdateSettings(enabled=False))
    assert asyncio.run(first.check())["status"] == "available"
    restarted = CLIUpdates(db, executable + "-removed")
    assert restarted.snapshot()["status"] == "unchecked"
    assert restarted.snapshot()["checking"]


def test_invalid_cached_release_does_not_become_a_notification(db, executable):
    db.set_setting(cli.CACHE_KEY, '{"status":"available","current":"0.9.9","latest":"1.0.0-rc.1",'
                                  '"path":"/bin/codex","checked_at":123}')
    assert CLIUpdates(db, executable).result.status == "unchecked"
    assert CLIUpdates(db, executable).snapshot()["status"] == "unchecked"


def test_missing_cli_preserves_backoff_across_restart(db, executable):
    async def exercise():
        missing = executable + "-missing"
        first = await CLIUpdates(db, missing).check()
        restarted = CLIUpdates(db, missing)
        loop = asyncio.create_task(restarted.run())
        try:
            await asyncio.sleep(.05)
            assert restarted.snapshot() == first
            assert 298 < restarted.delay() <= 300
            cli.fetch_latest.assert_not_awaited()
        finally:
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)

    asyncio.run(exercise())


def test_exec_relative_path_does_not_probe_the_gui_copy(db, executable, monkeypatch):
    monkeypatch.chdir(Path(executable).parent)
    command = "./my-codex"
    assert asyncio.run(CLIUpdates(db, command, "app-server").check())["status"] == "available"
    cli.fetch_latest.reset_mock()
    per_task = CLIUpdates(db, command, "exec")
    assert per_task.delay() is None
    result = asyncio.run(per_task.check())
    assert result["status"] == "relative_path" and result["current"] is None
    cli.fetch_latest.assert_not_awaited()


def test_periodic_cache_settings_and_restart(db, executable, monkeypatch):
    now = [100000]
    monkeypatch.setattr(cli, "time", type("Clock", (), {"time": lambda: now[0]}))

    async def exercise():
        service = CLIUpdates(db, executable)
        loop = asyncio.create_task(service.run())
        await wait_for(lambda: service.result.status == "available")
        assert service.delay() == 6 * 3600
        assert service.snapshot()["path"] == executable
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
        now[0] += 3600
        service = CLIUpdates(db, executable)
        assert service.delay() == 5 * 3600
        loop = asyncio.create_task(service.run())
        await asyncio.sleep(.05)
        assert cli.fetch_latest.await_count == 1
        service.configure(UpdateSettings(interval_hours=1))
        await wait_for(lambda: service.result.checked_at == now[0])
        assert cli.fetch_latest.await_count == 2
        service.configure(UpdateSettings(enabled=False, interval_hours=12))
        now[0] += 86400
        await asyncio.sleep(.05)
        assert service.delay() is None and cli.fetch_latest.await_count == 2
        assert (await service.check())["status"] == "available"
        assert cli.fetch_latest.await_count == 3
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
        service = CLIUpdates(db, executable)
        assert service.settings == UpdateSettings(enabled=False, interval_hours=12)
        Path(executable).write_text("#!/bin/sh\necho codex-cli 0.10.0\n")
        loop = asyncio.create_task(service.run())
        await wait_for(lambda: service.result.status == "unchecked")
        service.configure(UpdateSettings(enabled=True))
        await wait_for(lambda: service.result.status == "current")
        assert cli.fetch_latest.await_count == 4
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)

    asyncio.run(exercise())


def test_concurrent_checks_and_shutdown(db, executable):
    async def exercise():
        gate = asyncio.Event()
        service = CLIUpdates(db, executable)
        async def paused(source):
            await gate.wait()
            return Version.parse("0.10.0")

        cli.fetch_latest.side_effect = paused
        loop = asyncio.create_task(service.run())
        await wait_for(lambda: cli.fetch_latest.await_count == 1)
        calls = [asyncio.create_task(service.check()) for _ in range(6)]
        await asyncio.sleep(.02)
        assert service.snapshot()["checking"]
        assert cli.fetch_latest.await_count == 1
        calls[0].cancel()
        await asyncio.sleep(.02)
        assert service.snapshot()["checking"]
        gate.set()
        results = await asyncio.gather(*calls[1:])
        assert all(r["status"] == "available" for r in results)
        assert cli.fetch_latest.await_count == 1
        gate.clear()
        manual = asyncio.create_task(service.check())
        await wait_for(lambda: cli.fetch_latest.await_count == 2)
        loop.cancel()
        await service.stop()
        await asyncio.gather(loop, manual, *calls, return_exceptions=True)
        assert not service.snapshot()["checking"]
        assert service.result.status == "available"

    asyncio.run(exercise())


def test_backoff_timeout_and_recovery(db, executable, monkeypatch):
    async def hang(source):
        await asyncio.Event().wait()

    service = CLIUpdates(db, executable)
    service.configure(UpdateSettings(interval_hours=1))
    monkeypatch.setattr(cli, "NETWORK_TIMEOUT", .05)
    cli.fetch_latest.side_effect = hang
    assert asyncio.run(service.check())["status"] == "network_timeout"
    assert 299 <= service.delay() <= 300
    cli.fetch_latest.side_effect = httpx.ConnectError("offline")
    for delay in (600, 1200, 2400, 3600, 3600):
        assert asyncio.run(service.check())["status"] == "network_error"
        assert delay - 1 <= service.delay() <= delay
    cli.fetch_latest.side_effect = ValueError()
    assert asyncio.run(service.check())["status"] == "release_parse_error"
    cli.fetch_latest.side_effect = None
    assert asyncio.run(service.check())["status"] == "available"
    assert service.result.failures == 0 and 3599 <= service.delay() <= 3600


def test_api_offline_and_task_execution(settings, executable, git_repo):
    settings.codex_bin = executable
    cli.fetch_latest.side_effect = httpx.ConnectError("offline")
    url = "/api/cli-updates"
    with TestClient(create_app(settings, FakeRunner())) as client:
        accepted = client.post(url + "/check")
        assert accepted.status_code == 202 and accepted.json()["checking"]
        for _ in range(100):
            result = client.get(url).json()
            if not result["checking"]:
                break
            time.sleep(.01)
        assert result["status"] == "network_error"
        assert result["current"] == "0.9.9" and result["latest"] is None
        assert result["path"] == executable and result["checked_at"]
        assert client.get(url).json() == result
        for hours in [0, 2, 48, True]:
            assert client.put(url + "/settings", json={"enabled": True, "interval_hours": hours}).status_code == 422
        for hours in [1, 3, 6, 12, 24]:
            body = {"enabled": False, "interval_hours": hours}
            assert client.put(url + "/settings", json=body).json()["interval_hours"] == hours
        task = client.post("/api/tasks", json={"repository": str(git_repo), "prompt": "ok",
                                               "model": "manual-model", "reasoning_effort": "medium"}).json()
        assert wait_done(client, task["id"])["status"] == "completed"
        before = client.get("/api/tasks/" + task["id"]).json()
        client.post(url + "/check")
        after = client.get("/api/tasks/" + task["id"]).json()
        assert after["model"] == before["model"] == "manual-model"
        assert after["reasoning_effort"] == before["reasoning_effort"] == "medium"
        assert after["codex_thread_id"] == before["codex_thread_id"]
    cli.fetch_latest.reset_mock()
    with TestClient(create_app(settings, FakeRunner())) as client:
        for _ in range(100):
            data = client.get(url).json()
            if not data["checking"]:
                break
            time.sleep(.01)
        assert not data["enabled"] and data["interval_hours"] == 24
        assert data["status"] == "network_error"
        cli.fetch_latest.assert_not_awaited()


@pytest.mark.parametrize("prefix", ["./bin:", ":"])
def test_exec_search_depends_on_relative_path_before_match(db, executable, monkeypatch, prefix):
    parent = Path(executable).parent
    monkeypatch.setenv("PATH", prefix + str(parent))
    service = CLIUpdates(db, "my-codex", "exec")
    assert asyncio.run(service.check())["status"] == "relative_path"
    cli.fetch_latest.assert_not_awaited()
    monkeypatch.setenv("PATH", str(parent) + ":./bin")
    service = CLIUpdates(db, "my-codex", "exec")
    assert asyncio.run(service.check())["status"] == "available"


def test_exec_search_recovers_after_install_before_relative_entry(db, executable, monkeypatch):
    parent = Path(executable).parent
    monkeypatch.setenv("PATH", str(parent) + ":.")
    service = CLIUpdates(db, "installed-later", "exec")
    assert asyncio.run(service.check())["status"] == "relative_path"
    assert 0 < service.delay() <= 300
    cli.fetch_latest.assert_not_awaited()
    (parent / "installed-later").symlink_to(executable)
    assert asyncio.run(service.check())["status"] == "available"
