"""Byte cursors, task isolation and structured streams with local fixtures only."""
import asyncio
import json
import sys

import pytest
from fastapi.testclient import TestClient

from app.autopilot.runner import InfrastructureUnavailable, run_bounded
from app.logstore import READ_CHUNK_BYTES, TaskLog, read_log
from app.main import create_app
from conftest import FakeRunner
from test_app_server import create, finished
from test_task_pagination import seed_tasks


def test_large_line_partial_write_and_reopen(tmp_path):
    path = tmp_path / "log"
    log = TaskLog(path)
    log.add_stdout(json.dumps(dict(type="event", text="界" * (READ_CHUNK_BYTES // 3 + 1))))
    log.close()
    end = path.stat().st_size
    TaskLog.note(path, "after")
    entries, cursor = read_log(path)
    assert cursor == end and len(entries[0]["event"]["text"]) == READ_CHUNK_BYTES // 3 + 1
    entries, cursor = read_log(path, cursor)
    assert [e["message"] for e in entries] == ["after"]
    with path.open("ab") as f:
        f.write(b'{"incomplete":')
    assert read_log(path, cursor) == ([], cursor)
    before = path.read_bytes()
    TaskLog.note(path, "restart")
    assert path.read_bytes().startswith(before)
    assert [e["message"] for e in read_log(path, cursor)[0]] == ['{"incomplete":', "restart"]


def test_history_and_live_cursors(settings):
    app = create_app(settings, FakeRunner())
    with TestClient(app) as client:
        m = app.state.manager
        seed_tasks(m.db, 2)
        path = m.log_path("task-000")
        url = "/api/tasks/task-000/log"
        TaskLog.note(m.log_path("task-001"), "private to other task")
        log = TaskLog(path)
        for i in range(600):
            log.add_system(f"行{i}")
        big = "x" * (READ_CHUNK_BYTES + 1)
        log.add_event("item/completed/agentMessage", "summary", {"text": big})
        log.add_stderr(big)
        log.add_system("last")
        log.close()
        expected = [f"行{i}" for i in range(600)] + ["summary", big[:100], "last"]
        end = path.stat().st_size
        with path.open("ab") as f:
            f.write(b'{"message":"next"')

        def page(view, offset=0):
            r = client.get(url, params=dict(view=view, offset=offset))
            assert r.status_code == 200
            if view != "entry":
                assert len(r.content) < 100_000
            return r.json()

        data = page("tail")
        assert data["offset"] == end and not data["more"]
        history = data["entries"]
        while data["start"]:
            before = data["start"]
            data = page("older", before)
            assert data["offset"] == before and data["start"] < before
            history = data["entries"] + history
        assert [e["message"][:100] for e in history] == expected
        assert page("entry", history[-3]["start"])["entries"][0]["event"]["text"] == big
        assert page("entry", history[-2]["start"])["entries"][0]["message"] == big
        assert client.get("/api/tasks/missing/log?view=tail").status_code == 404
        assert page("newer", end)["entries"] == []
        assert page("newer", end - 1)["reset"]
        with path.open("ab") as f:
            f.write(b'}\n')
        cursor = 0
        forward = []
        while cursor < path.stat().st_size:
            data = page("newer", cursor)
            assert data["start"] == cursor < data["offset"]
            forward.extend(data["entries"])
            cursor = data["offset"]
        assert [e["message"][:100] for e in forward] == expected + ["next"]
        assert page("newer", cursor + 10)["reset"]
        assert set(client.get(url).json()) == {"entries", "offset"}


@pytest.mark.parametrize("backend", ["exec", "app-server"])
def test_parallel_logs_are_task_local(backend, make_manager, git_repo):
    async def scenario():
        m = make_manager(backend=backend)
        tasks = [await create(m, git_repo, f"ok probe-{i}", name=f"task-{i}") for i in range(2)]
        results = await asyncio.gather(*(finished(m, t["id"]) for t in tasks))
        await m.shutdown()
        for i, result in enumerate(results):
            entries = m.read_log(result["id"])[0]
            text = json.dumps(entries)
            assert f"probe-{i}" in text and f"probe-{1-i}" not in text
            assert result["codex_thread_id"] and results[1-i]["codex_thread_id"] not in text
            assert not any(e["type"].endswith("/delta") for e in entries)
            assert sum(e["type"] in ("turn.completed", "turn/completed") for e in entries) == 1
    asyncio.run(scenario())


def test_claude_stream_diagnostics_do_not_corrupt_jsonl(tmp_path):
    path = tmp_path / "events.jsonl"
    cmd = [sys.executable, "-c", """
import sys
print('{"type":"system"}', flush=True)
print('warning password=example', file=sys.stderr)
print('{"type":"result"}')
"""]
    rc, output, timeout = asyncio.run(run_bounded(cmd, log_path=path, json_stdout=True))
    assert rc == 0 and not timeout
    assert path.read_text() == output
    assert [json.loads(s)["type"] for s in output.splitlines()] == ["system", "result"]
    assert path.with_suffix(".stderr.log").read_text() == "warning password=[REDACTED]\n"


def test_shared_server_diagnostics_do_not_leak_to_tasks():
    from types import SimpleNamespace
    from app.appserver import AppServerClient, CLOSED

    async def scenario():
        client = AppServerClient()
        proc = client._proc = SimpleNamespace(stdout=asyncio.StreamReader(), stderr=asyncio.StreamReader())
        queues = [client.subscribe(t) for t in ("task-a", "task-b")]
        proc.stderr.feed_data(b"private diagnostic for task-a\n")
        proc.stderr.feed_eof()
        proc.stdout.feed_eof()
        await client._drain_stderr(proc)
        await client._read_loop(proc)
        assert client.stderr_tail == ["private diagnostic for task-a"]
        for q in queues:
            method, params = q.get_nowait()
            assert method == CLOSED["method"] and "task-a" not in params["reason"]
    asyncio.run(scenario())


def test_bad_records_cannot_hide_later_events(settings):
    app = create_app(settings, FakeRunner())
    with TestClient(app) as client:
        m = app.state.manager
        seed_tasks(m.db, 1)
        path = m.log_path("task-000")
        log = TaskLog(path)
        log.add_stdout('{"type":"turn.completed","usage":"bad"}')
        log.add_stdout(r'{"type":"error","message":"\ud800"}')
        log.add_stdout('{"type":"event","value":NaN}')
        log.add_stdout('{"type":"turn.started"}')
        log.close()
        for view in ("full", "tail"):
            entries = client.get(f"/api/tasks/task-000/log?view={view}").json()["entries"]
            assert len(entries) == 4 and entries[-1]["type"] == "turn.started"


def test_claude_stream_keeps_combined_output_limit():
    cmd = [sys.executable, "-c", """
import sys
print("x" * 1200000, flush=True)
print("y" * 1200000, file=sys.stderr)
"""]
    with pytest.raises(InfrastructureUnavailable, match="output limit exceeded"):
        asyncio.run(run_bounded(cmd, json_stdout=True, timeout=5))


@pytest.mark.parametrize("extra", [r'"\ud811"', 'NaN'])
def test_raw_log_retains_unserializable_event(tmp_path, extra):
    line = ('{"type":"item.completed","item":{"type":"agent_message","text":"done",'
            '"id":"id123","extra":' + extra + '}}')
    path = tmp_path / "events"
    log = TaskLog(path)
    try:
        parsed = log.add_stdout(line + "\n")
        log.add_event("item/completed", "done", parsed["event"])
        log.add_stdout('{"type":"turn.started"}')
    finally:
        log.close()
    stdout, notification, following = read_log(path)[0]
    assert stdout["type"] == notification["type"] == "raw"
    assert stdout["message"] == line
    assert json.loads(notification["message"])["event"]["item"]["id"] == "id123"
    assert following["type"] == "turn.started"
    json.dumps([stdout, notification], ensure_ascii=False, allow_nan=False).encode()


def test_bounded_cleanup_does_not_wait_for_detached_pipe_holder(tmp_path):
    # The helper outlives the leader and releases its inherited pipes only after
    # run_bounded returns. A finite fallback keeps a failed test self-cleaning.
    release = tmp_path / "release"
    helper = """
from pathlib import Path
import sys, time
for _ in range(400):
    if Path(sys.argv[1]).exists():
        break
    time.sleep(.01)
"""
    cmd = [sys.executable, "-c", """
import subprocess, sys
subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2]], start_new_session=True)
print("started", flush=True)
""", helper, str(release)]

    async def scenario():
        try:
            _, output, timed_out = await asyncio.wait_for(
                run_bounded(cmd, timeout=.5, json_stdout=True, stdin="x" * 2_000_000), timeout=2)
            assert timed_out and "started" in output
        finally:
            release.touch()

    asyncio.run(scenario())


def test_bounded_cleanup_preserves_success_after_flushing_stdin():
    cmd = [sys.executable, "-c", "import sys; print(len(sys.stdin.read()))"]
    result = asyncio.run(run_bounded(cmd, stdin="x" * 2_000_000, json_stdout=True, timeout=5))
    assert result == (0, "2000000\n", False)
