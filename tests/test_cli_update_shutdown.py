"""The CLI probe must never own a task's process group or wait on an inherited pipe."""
import asyncio
import fcntl
import os
import sys
import time

import pytest
from conftest import FakeRunner, wait_for
from fastapi.testclient import TestClient

from app import cli_updates as cli
from app.cli_updates import CLIUpdates, locate
from app.main import create_app


@pytest.fixture
def launcher(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "locate", locate)
    path = tmp_path / "codex"
    marker = tmp_path / "ready"
    path.write_text(
        f"#!{sys.executable}\n"
        "import fcntl, os, subprocess, time\n"
        # This separately managed process outlives the probe and inherits stdout.
        "subprocess.Popen(['/bin/sleep', '2'], start_new_session=True)\n"
        f"marker = open({str(marker)!r}, 'w')\n"
        "fcntl.flock(marker, fcntl.LOCK_EX)\n"
        "marker.write(str(os.getpgrp()))\n"
        "marker.flush()\n"
        "time.sleep(20)\n")
    path.chmod(0o755)
    return str(path), marker


def assert_reaped(marker):
    with pytest.raises(ChildProcessError):
        os.waitpid(int(marker.read_text()), os.WNOHANG)
    # The shell is the direct child. Its launcher must also have exited.
    with marker.open("r+") as lock:
        deadline = time.monotonic() + .5
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    pytest.fail("version launcher still holds the lock")
                time.sleep(.01)


def test_timeout_reaps_launcher_without_waiting_for_detached_stdout(launcher, monkeypatch):
    path, marker = launcher
    monkeypatch.setattr(cli, "CLI_TIMEOUT", .35)
    started = time.monotonic()
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(cli.installed_version(path))
    assert time.monotonic() - started < 1.5
    assert_reaped(marker)


def test_shutdown_during_cli_probe_keeps_unrelated_process_alive(launcher, settings):
    path, marker = launcher
    settings.codex_bin = path

    async def scenario():
        other = await asyncio.create_subprocess_exec("/bin/sleep", "20", start_new_session=True)
        try:
            app = create_app(settings, FakeRunner())
            async with app.router.lifespan_context(app):
                await wait_for(lambda: marker.exists() and marker.stat().st_size)
                started = time.monotonic()
            assert time.monotonic() - started < 1.5
            assert_reaped(marker)
            assert other.returncode is None
            assert not app.state.cli_updates.snapshot()["checking"]
        finally:
            if other.returncode is None:
                other.terminate()
            await other.wait()

    asyncio.run(scenario())


def test_shutdown_cancels_stalled_network_and_rejects_new_checks(settings, monkeypatch):
    import threading
    entered, cancelled = threading.Event(), threading.Event()

    async def hang(source):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def installed(path):
        return cli.Version.parse("1.2.3")

    monkeypatch.setattr(cli, "locate", lambda _: ("/fake", "npm", "fake"))
    monkeypatch.setattr(cli, "installed_version", installed)
    monkeypatch.setattr(cli, "fetch_latest", hang)
    app = create_app(settings, FakeRunner())
    with TestClient(app) as client:
        assert entered.wait(2)
        start = time.monotonic()
        for _ in range(4):
            response = client.post("/api/cli-updates/check")
            assert response.status_code == 202 and response.json()["checking"]
        assert time.monotonic() - start < 1
        client.portal.call(app.state.cli_updates.stop)
        assert cancelled.is_set()
        assert client.post("/api/cli-updates/check").status_code == 503
        assert cli.CACHE_KEY not in app.state.manager.db.get_settings("cli_updates.")
    assert time.monotonic() - start < 1.5


def test_stop_prevents_periodic_restart_and_parallel_manual_checks(db, monkeypatch):
    calls = []

    async def network(_):
        calls.append("start")
        try:
            await asyncio.Event().wait()
        finally:
            calls.append("end")

    async def version(_):
        return cli.Version.parse("1.2.3")

    monkeypatch.setattr(cli, "locate", lambda _: ("/fake", "npm", "identity"))
    monkeypatch.setattr(cli, "installed_version", version)
    monkeypatch.setattr(cli, "fetch_latest", network)

    async def scenario():
        service = CLIUpdates(db, "fake")
        loop = asyncio.create_task(service.run())
        await wait_for(lambda: len(calls) == 1)
        callers = [asyncio.create_task(service.check()) for _ in range(12)]
        await asyncio.sleep(0)
        await asyncio.gather(service.stop(), service.stop())
        await asyncio.wait_for(asyncio.gather(loop, *callers, return_exceptions=True), 1)
        assert calls == ["start", "end"]
        assert not service.snapshot()["checking"]
        with pytest.raises(cli.UpdatesStopped):
            await service.check()
        await asyncio.wait_for(service.run(), 1)
        assert cli.CACHE_KEY not in db.get_settings("cli_updates.")
        assert calls == ["start", "end"]

    asyncio.run(scenario())


def test_stopping_probe_leaves_active_task_and_app_server_running(launcher, git_repo, make_manager):
    from test_app_server import create, finished, running

    path, marker = launcher

    async def scenario():
        manager = make_manager(backend="app-server")
        service = CLIUpdates(manager.db, path)
        try:
            task_id = (await create(manager, git_repo, "sleep"))["id"]
            before = await running(manager, task_id)
            service.start()
            await wait_for(lambda: marker.exists() and marker.stat().st_size)
            await service.stop()
            assert_reaped(marker)
            after = manager.get(task_id)
            assert after["status"] == "running" and after["pid"] == before["pid"]
            await manager.send_instruction(task_id, "wake up")
            done = await finished(manager, task_id)
            assert done["status"] == "completed"
            assert done["codex_thread_id"] == before["codex_thread_id"]
        finally:
            await service.stop()
            await manager.shutdown()

    asyncio.run(scenario())


def test_slow_network_cleanup_cannot_block_shutdown_or_publish_late(db, monkeypatch):
    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_exit(_):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await release.wait()

        async def version(_):
            return cli.Version.parse("1.2.3")

        monkeypatch.setattr(cli, "STOP_TIMEOUT", .05)
        monkeypatch.setattr(cli, "locate", lambda _: ("/fake", "npm", "identity"))
        monkeypatch.setattr(cli, "installed_version", version)
        monkeypatch.setattr(cli, "fetch_latest", slow_exit)
        service = CLIUpdates(db, "fake")
        service.start()
        await asyncio.wait_for(started.wait(), 2)
        try:
            await asyncio.wait_for(service.stop(), .5)
            with pytest.raises(cli.UpdatesStopped):
                service.request_check()
        finally:
            release.set()
        await wait_for(lambda: not service.snapshot()["checking"])
        assert service.result.status == "unchecked"
        assert cli.CACHE_KEY not in db.get_settings("cli_updates.")

    asyncio.run(scenario())


def test_timeout_stops_same_group_pipe_holder_after_wrapper_exits(tmp_path, monkeypatch):
    path = tmp_path / "wrapper"
    marker = tmp_path / "survived"
    path.write_text(f"#!/bin/sh\n(sleep 1 && touch '{marker}') &\nexit 0\n")
    path.chmod(0o755)
    monkeypatch.setattr(cli, "CLI_TIMEOUT", .35)
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(cli.installed_version(str(path)))
    time.sleep(1)
    assert not marker.exists()
