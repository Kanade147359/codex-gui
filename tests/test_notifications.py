import asyncio
import json
import os
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from app import notification_store as store
from app.database import Database
from app.main import create_app
from app.procinfo import process_identity
from app.notification_delivery import Notifications, Policy, quiet_end
from app.notification_transport import DeliveryError, Outbound, encode_key, generate_vapid, public_vapid
from app.gui_auth import GuiAuth
from app.notification_transport import external_origin, ntfy_targets
from conftest import FakeAppServer, FakeRunner
from test_api import wait_done


def task(db, tid="task", **fields):
    row = dict(id=tid, name="Project name", repository="/repo", worktree="/worktree", branch="branch",
               base_ref="main", base_sha="abc", prompt="PRIVATE PROMPT", status="queued",
               created_at="2026-01-01T00:00:00Z")
    row.update(fields)
    return db.create_task(**row)


def start(db, tid):
    db.set_status(tid, "starting")
    db.set_status(tid, "running")


def kinds(db, tid):
    with db._lock:
        return [r[0] for r in db._conn.execute("SELECT kind FROM gui_notices WHERE task_id=? ORDER BY id", (tid,))]


def configure_owner(settings):
    password = settings.home / "owner-password"
    password.write_text("isolated-long-password")
    password.chmod(0o600)
    settings.notification_password_file = str(password)


def login(client):
    return client.post("/login", data={"username": "owner", "password": "isolated-long-password"}, follow_redirects=False)


@pytest.mark.parametrize("backend", ["exec", "app-server"])
def test_flow_continuation_retry_and_stop(settings, git_repo, backend):
    settings.backend = backend
    settings.retry_backoff_seconds = (.1,)
    settings.scheduler_interval_seconds = .05
    application = create_app(settings, FakeRunner(), FakeAppServer() if backend == "app-server" else None)
    with TestClient(application) as client:
        db = application.state.manager.db
        def make(prompt):
            result = client.post("/api/tasks", json={"repository": str(git_repo), "prompt": prompt})
            assert result.status_code == 200, result.text
            return result.json()["id"]
        tid = make("semantic NEEDS_INPUT question-for-human")
        blocked = wait_done(client, tid)
        assert blocked["task_outcome"] == "needs_input"
        action = client.get("/api/notifications?action=true").json()["items"]
        notice = next(row for row in action if row["kind"] == "input")
        assert notice["path"] == f"/tasks/{tid}#completion-gate"
        assert client.post("/api/notifications/read", json={"ids": [notice["id"]]}).status_code == 200
        assert client.get("/api/notifications?action=true").json()["items"][0]["seen"]
        assert client.get(notice["path"]).status_code == 200
        for _ in range(2):
            sent = client.post(f"/api/tasks/{tid}/messages", json={"prompt": "ok"})
            assert sent.status_code == 200, sent.text
            final = wait_done(client, tid)
            assert final["task_outcome"] == "success"
            assert final["codex_thread_id"] == blocked["codex_thread_id"]
        assert kinds(db, tid).count("success") == 2
        assert not client.get("/api/notifications?action=true").json()["items"]
        retry = make("crash" if backend == "exec" else "dieonce")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and db.get_task(retry)["task_outcome"] != "success":
            time.sleep(.05)
        assert {"retry", "recovery_started", "recovery_success", "success"}.issubset(kinds(db, retry))
        assert "failed" not in kinds(db, retry)
        stopped = make("sleep")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and db.get_task(stopped)["status"] != "running":
            time.sleep(.05)
        assert client.post(f"/api/tasks/{stopped}/stop").status_code == 200
        assert wait_done(client, stopped)["status"] == "stopped"
        assert "stopped" in kinds(db, stopped)
        assert not {"failed", "process"}.intersection(kinds(db, stopped))

    with TestClient(create_app(settings, FakeRunner(), FakeAppServer() if backend == "app-server" else None)) as reopened:
        history = reopened.get("/api/notifications?limit=2").json()
        older = reopened.get("/api/notifications", params={"before": history["next"], "limit": 2}).json()
        assert len(history["items"]) == len(older["items"]) == 2
        assert min(row["id"] for row in history["items"]) > max(row["id"] for row in older["items"])


def test_app_server_requests_answer_approve_and_replay(settings, git_repo):
    settings.backend = "app-server"
    application = create_app(settings, FakeRunner(), FakeAppServer())
    with TestClient(application) as client:
        tid = client.post("/api/tasks", json={"repository": str(git_repo), "prompt": "interactive"}).json()["id"]
        path = f"/api/tasks/{tid}/codex-requests"
        deadline = time.monotonic() + 8
        for kind, answer in (("question", {"answers": {"choice": "one"}}), ("approval", {"approve": True})):
            operations = []
            while time.monotonic() < deadline:
                operations = client.get(path).json()["requests"]
                if operations:
                    break
                time.sleep(.025)
            assert len(operations) == 1 and operations[0]["kind"] == kind
            row = next(n for n in client.get("/api/notifications?action=true").json()["items"] if n["kind"] == kind)
            assert row["path"] == f"/tasks/{tid}#codex-requests"
            target = path + "/" + operations[0]["id"]
            assert client.post(target, json=answer).status_code == 200
            assert client.post(target, json=answer).status_code in (404, 409)
        assert wait_done(client, tid)["task_outcome"] == "success"
        db = application.state.manager.db
        assert kinds(db, tid).count("question") == kinds(db, tid).count("approval") == 1
        assert not client.get("/api/notifications?action=true").json()["items"]


def test_completion_gate_and_dependency_aggregation(db):
    task(db, "root")
    for tid, parents in [("one", ["root"]), ("two", ["root"]), ("grandchild", ["one"])]:
        task(db, tid, depends_on=parents, status="waiting_dependencies")
    start(db, "root")
    db.update_task("root", completion_pending=1, task_outcome="needs_review")
    assert "success" not in kinds(db, "root") and "review" not in kinds(db, "root")
    db.set_status("root", "failed", last_failure_kind="process_lost", completion_pending=0)
    for tid in ("one", "two", "grandchild"):
        assert db.block_if_failed(tid, "raw failure detail")
    assert not any("dependency" in kinds(db, tid) for tid in ("one", "two", "grandchild"))
    with db._lock:
        assert store.impact(db._conn, "root") == 3
    db.set_status("root", "queued")
    start(db, "root")
    db.set_status("root", "completed", task_outcome="needs_review")
    assert kinds(db, "root")[-1] == "review"
    db.override_completion("root", "success", "reviewed", "owner")
    db.update_task("root", task_outcome="needs_review", completion_pending=1)
    db.update_task("root", task_outcome="success", completion_pending=0)
    assert kinds(db, "root").count("success") == 1
    assert db.get_task("grandchild")["status"] == "blocked"


def test_migration_does_not_publish_legacy_completion(db, settings):
    with db._lock, db._conn as c:
        for name in ("insert", "state", "delete"):
            c.execute(f"DROP TRIGGER gui_notice_task_{name}")
        c.execute("DELETE FROM gui_notice_meta WHERE key='installed'")
    task(db, "old", status="completed", task_outcome="success")
    task(db, "unresolved", status="completed", task_outcome="needs_review")
    new = Database(settings.db_path)
    try:
        assert kinds(new, "old") == []
        with new._lock:
            row = new._conn.execute("SELECT kind,sendable FROM gui_notices WHERE task_id='unresolved'").fetchone()
            assert tuple(row) == ("review", 0)
    finally:
        new.close()


def test_login_redirect_owner_devices_and_deleted_scope(settings):
    configure_owner(settings)
    app = create_app(settings, FakeRunner())
    with TestClient(app, base_url="https://testserver") as owner:
        assert owner.get("/api/notifications").status_code == 401
        assert owner.post("/login", data={"username": "other", "password": "isolated-long-password"}).status_code == 401
        assert login(owner).status_code == 303
        db = app.state.manager.db
        task(db, status="completed", task_outcome="needs_input")
        item = owner.get("/api/notifications").json()["items"][0]
        deep_link = f"/notifications/open/{item['id']}"
        old_cookie = dict(owner.cookies)
        key = owner.post("/api/notifications/vapid").json()["public_key"]
        assert owner.post("/api/notifications/vapid").json()["public_key"] == key
        endpoint = "https://fcm.googleapis.com/fcm/send/isolated-test"
        # The test enables enrollment but leaves external delivery disabled.
        data = {"endpoint": endpoint, "keys": {"p256dh": public_vapid(generate_vapid()),
                                               "auth": encode_key(b"1234567890abcdef")}}
        assert owner.post("/api/notifications/devices", json={**data, "endpoint": "https://127.0.0.1/test"}).status_code == 422
        one = owner.post("/api/notifications/devices", json=data).json()["id"]
        second = TestClient(app, base_url="https://testserver")
        try:
            assert login(second).status_code == 303
            assert second.post("/api/notifications/devices", json=data).status_code == 409
            two = second.post("/api/notifications/devices", json={**data, "endpoint": endpoint + "-two"}).json()["id"]
            owner.post("/logout", follow_redirects=False)
            assert owner.get("/api/notifications/count").status_code == 401
            assert {row["id"] for row in second.get("/api/notifications/settings").json()["devices"]} == {two}
            assert "endpoint" not in second.get("/api/notifications/settings").text
            assert second.get(deep_link, follow_redirects=False).headers["location"] == "/tasks/task#completion-gate"
            with db._lock, db._conn as c:
                c.execute("DELETE FROM tasks WHERE id='task'")
            assert second.get(deep_link).status_code == 404
            assert second.get("/api/notifications/count").json() == {"unread": 0}
        finally:
            second.close()
        assert one != two
        assert owner.post("/api/notifications/test/ntfy", headers={"Origin": "https://unauthorized.example"}).status_code == 403
        assert owner.get("/login?next=//unauthorized.example").status_code == 200
        assert owner.get(deep_link, follow_redirects=False).headers["location"].startswith("/login?next=")
        owner.cookies.update(old_cookie)
        assert owner.get("/api/notifications").status_code == 401
    with TestClient(create_app(settings, FakeRunner()), base_url="https://testserver") as restarted:
        login(restarted)
        assert restarted.post("/api/notifications/vapid").json()["public_key"] == key


class Clock:
    def __init__(self, start=None):
        self.now = int(time.time()) if start is None else start

    def __call__(self):
        return self.now


class Capture:
    def __init__(self):
        self.calls = []
        self.error = {}

    async def send(self, channel, target, payload, private, subject, now):
        self.calls.append((channel, payload))
        error = self.error.get(channel) or (self.error.get(target["id"]) if channel == "push" else None)
        if error:
            raise error


def worker(db, settings, clock, sender, targets=None, origin="https://gui.example"):
    configure_owner(settings)
    settings.notification_ntfy_targets = targets or json.dumps({
        "private": {"url": "http://127.0.0.1:8766", "topic": "test-allowed"}})
    auth = GuiAuth(db, settings)
    return Notifications(db, settings, auth, ntfy_targets(settings.notification_ntfy_targets),
                         external_origin(origin), outbound=sender, clock=clock)


def prefs(*, aggregate=0):
    p = Policy(aggregate_minutes=aggregate, target="private")
    p.ntfy.enabled = p.push.enabled = True
    return p


def add_device(db, notifications, clock, ident="browser"):
    with store.transaction(db) as c:
        c.execute("INSERT OR IGNORE INTO gui_notice_sessions VALUES (?,?,?)",
                  ("session", notifications.auth.revision, clock.now + 86400))
        c.execute("INSERT INTO gui_notice_devices VALUES (?,?,?,?,?,?,?)",
                  (ident, "session", "https://fcm.googleapis.com/send/" + ident, "key", "auth", ident, store.latest(c)))


def status_rows(db):
    with db._lock:
        return [dict(r) for r in db._conn.execute("SELECT * FROM gui_notice_delivery ORDER BY channel,notice")]


def test_delivery_restart_ambiguity_channel_independence_and_expiry(db, settings):
    sender, clock = Capture(), Clock()
    first = worker(db, settings, clock, sender)
    first.save(prefs(), True)
    add_device(db, first, clock)
    add_device(db, first, clock, "another")
    task(db)
    start(db, "task")
    db.set_status("task", "completed", task_outcome="success", finished_at="one")
    clock.now = max(clock.now, int(time.time()))
    claims, _ = first._claim(clock.now)
    assert len(claims) == 3
    competing = Database(settings.db_path)
    try:
        second = worker(competing, settings, clock, sender)
        assert second._claim(clock.now)[0] == []
        clock.now += 121
        sender.error["ntfy"] = DeliveryError("http_429", retry=True, delay=300)
        asyncio.run(second.tick())
        rows = status_rows(db)
        assert [r["state"] for r in rows] == ["pending", "accepted", "accepted"]
        assert rows[0]["due"] == clock.now + 300
        assert rows[1]["result"] == "accepted_duplicate_possible"
        assert "PRIVATE PROMPT" not in str(sender.calls) and "Project name" not in str(sender.calls)
        assert sender.calls[0][1]["url"].startswith("https://gui.example/notifications/open/")
        clock.now += 301
        sender.error.pop("ntfy")
        asyncio.run(second.tick())
        assert [c for c, _ in sender.calls].count("push") == 2
        sender.error["browser"] = DeliveryError("subscription_expired", expires=True)
        db.set_status("task", "queued")
        start(db, "task")
        db.set_status("task", "completed", task_outcome="success", finished_at="two")
        asyncio.run(second.tick())
        with db._lock:
            assert [r[0] for r in db._conn.execute("SELECT id FROM gui_notice_devices")] == ["another"]
        assert any(r["result"] == "subscription_expired" for r in status_rows(db))
    finally:
        competing.close()


def test_quiet_aggregation_transient_warning_summaries_and_stall(db, settings):
    at = datetime(2026, 1, 2, 22, 30, tzinfo=timezone.utc)
    clock, sender = Clock(int(at.timestamp())), Capture()
    n = worker(db, settings, clock, sender, origin="")
    p = prefs(aggregate=5)
    p.push.enabled = False
    p.night = True
    p.ntfy.summary = True
    p.summary_hours = 1
    n.save(p, True)
    # Task triggers use real time; the frozen scenario uses structured condition edges.
    task(db)
    with store.transaction(db) as c:
        store.signal(c, "task", "storage", True, clock.now)
        store.signal(c, "task", "question", True, clock.now, operation="q1")
    assert quiet_end(p, clock.now) == int(datetime(2026, 1, 3, 7, tzinfo=timezone.utc).timestamp())
    asyncio.run(n.tick())
    assert len(sender.calls) == 1 and "要対応" in sender.calls[0][1]["body"] and not sender.calls[0][1]["url"]
    clock.now += 360
    asyncio.run(n.tick())
    with store.transaction(db) as c:
        store.signal(c, "task", "storage", False, clock.now)
    assert len(sender.calls) == 1
    clock.now = quiet_end(p, clock.now)
    asyncio.run(n.tick())
    assert len(sender.calls) == 2 and "サマリー" in sender.calls[1][1]["body"]
    with store.transaction(db) as c:
        store.signal(c, "task", "storage", True, clock.now)
        store.signal(c, "task", "quota", True, clock.now)
    clock.now += 301
    asyncio.run(n.tick())
    assert len(sender.calls) == 3 and "ほか 1 件" in sender.calls[-1][1]["body"]
    start(db, "task")
    db.update_task("task", pid=os.getpid(), proc_identity=process_identity(os.getpid()))
    store.observe(db, "task", "tool", clock.now - 2000)
    n._maintenance_due = 0
    asyncio.run(n.tick())
    assert "stalled" not in kinds(db, "task")
    store.observe(db, "task", "thinking", clock.now - 2000)
    n._maintenance_due = 0
    asyncio.run(n.tick())
    assert kinds(db, "task").count("stalled") == 1
    n._maintenance_due = 0
    asyncio.run(n.tick())
    assert kinds(db, "task").count("stalled") == 1


def test_local_ntfy_http_plain_text_token_click_and_retry(tmp_path):
    messages = []
    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            messages.append((self.path, self.headers, self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(503 if len(messages) == 1 else 200)
            self.send_header("Retry-After", "17")
            self.end_headers()
        def log_message(self, *_):
            pass
    token = tmp_path / "token"
    token.write_text("local-test-token")
    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            dest = ntfy_targets(json.dumps({"private": {"url": f"http://127.0.0.1:{server.server_port}",
                                                        "topic": "test", "token_file": str(token)}}))["private"]
            out = Outbound()
            args = ("ntfy", dest, {"body": "要対応 · テスト", "urgent": True, "url": "https://gui.example/notifications"},
                    "", "", int(time.time()))
            with pytest.raises(DeliveryError) as caught:
                asyncio.run(out.send(*args))
            assert caught.value.retry and caught.value.delay == 17
            asyncio.run(out.send(*args))
            assert len(messages) == 2
            route, headers, body = messages[1]
            assert route == "/test" and headers["Authorization"] == "Bearer local-test-token"
            assert headers["Click"] == "https://gui.example/notifications"
            assert body.decode() == "要対応 · テスト"
        finally:
            server.shutdown()
            thread.join(2)


def test_pr_only_after_verified_existing_pull_request(db):
    from app.notification_pull_requests import PullRequests

    remote_results = [{"number": 42, "headRefName": "codex-gui/task-demo",
                       "headRefOid": "a" * 40, "createdAt": "2026-02-01T00:00:00Z"},
                      {"number": 43, "headRefName": "another-task", "headRefOid": "a" * 40,
                       "createdAt": "2026-02-01T00:00:00Z"}]
    commands = []

    async def read(*args):
        commands.append(args)
        if "config" in args:
            return "git@github.com:example/repo.git"
        if "rev-parse" in args:
            return "a" * 40
        return json.dumps(remote_results)

    probe = PullRequests(db, {"example/repo"}, Clock(), read)
    probe.gh = "simulated-gh"
    task(db, branch="codex-gui/task-demo")
    start(db, "task")
    db.set_status("task", "completed", task_outcome="success", finished_at="first")
    asyncio.run(probe.tick())
    db.set_status("task", "queued")
    start(db, "task")
    db.set_status("task", "completed", task_outcome="success", finished_at="second")
    asyncio.run(probe.tick())
    assert kinds(db, "task").count("pull_request") == 1
    assert [cmd[:3] for cmd in commands if cmd[0] == "simulated-gh"] == [("simulated-gh", "pr", "list")] * 2


def test_slow_transport_does_not_hold_database_or_scheduler(db, settings):
    clock = Clock()

    class Paused:
        def __init__(self):
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def send(self, *_):
            self.started.set()
            await self.release.wait()

    async def scenario():
        paused = Paused()
        n = worker(db, settings, clock, paused)
        p = prefs()
        p.push.enabled = False
        n.save(p, True)
        task(db)
        start(db, "task")
        db.set_status("task", "completed", task_outcome="success", finished_at="t1")
        clock.now = int(time.time())
        pending = asyncio.create_task(n.tick())
        await asyncio.wait_for(paused.started.wait(), 3)
        task(db, "other")
        start(db, "other")
        db.set_status("other", "completed", task_outcome="success", finished_at="t2")
        assert "success" in kinds(db, "other")
        n.settings.notification_external_disabled = True
        paused.release.set()
        await pending
        await n.tick()
        assert [r["state"] for r in status_rows(db)] == ["accepted"]

    asyncio.run(scenario())


def test_auth_rotation_and_pending_review_recovered(settings):
    configure_owner(settings)
    application = create_app(settings, FakeRunner())
    db = application.state.manager.db
    task(db, status="running", completion_pending=1, task_outcome="needs_review")
    with TestClient(application, base_url="https://testserver") as client:
        assert login(client).status_code == 303
        previous = dict(client.cookies)
        assert client.get("/api/notifications?action=true").json()["items"][0]["kind"] == "review"
        key = client.post("/api/notifications/vapid").json()["public_key"]
    with open(settings.notification_password_file, "w") as stream:
        stream.write("rotated-long-password")
    restarted = create_app(settings, FakeRunner())
    with TestClient(restarted, base_url="https://testserver", cookies=previous) as client:
        assert client.get("/api/notifications").status_code == 401
        assert client.post("/login", data={"username": "owner", "password": "rotated-long-password"},
                           follow_redirects=False).status_code == 303
        assert client.post("/api/notifications/vapid").json()["public_key"] == key
        assert restarted.state.manager.get("task")["status"] == "completed"
        assert kinds(restarted.state.manager.db, "task").count("review") == 1


def test_scheduled_dependency_uses_same_root(db):
    task(db, "root")
    task(db, "target", status="completed", task_outcome="success", codex_thread_id="thread")
    scheduled = db.create_scheduled("target", "private scheduled prompt", "default", depends_on=["root"])
    db.set_status("root", "stopped")
    assert db.advance_scheduled(scheduled["id"]) == "blocked"
    assert "dependency" in kinds(db, "root")
    with db._lock:
        assert store.impact(db._conn, "root") == 1
    assert db.cancel_scheduled(scheduled["id"])
    with db._lock:
        assert store.impact(db._conn, "root") == 0


def test_web_push_uses_vapid_and_encrypted_payload_with_pinned_public_address():
    import http_ece
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    receiver = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    secret = b"1234567890abcdef"
    subscription = {"endpoint": "https://fcm.googleapis.com/fcm/send/test-endpoint",
                    "public_key": encode_key(receiver), "auth": encode_key(secret)}
    message = {"body": "要対応 · 承認", "urgent": True}
    seen = []

    async def resolve(host, port, **_):
        assert (host, port) == ("fcm.googleapis.com", 443)
        return [(None, None, None, None, ("8.8.8.8", port))]

    async def post(url, address, headers, data):
        assert url.hostname == "fcm.googleapis.com" and address == "8.8.8.8"
        assert headers["Content-Encoding"] == "aes128gcm"
        assert any(k.lower() == "authorization" and v.startswith("vapid ") for k, v in headers.items())
        seen.append(json.loads(http_ece.decrypt(data, private_key=key, auth_secret=secret, version="aes128gcm")))
        return 202, None

    asyncio.run(Outbound(post, resolve).send("push", subscription, message, generate_vapid(),
                                           "mailto:test@example.invalid", int(time.time())))
    assert seen == [message]

    async def blocked_dns(*_, **__):
        return [(None, None, None, None, ("127.0.0.1", 443))]

    with pytest.raises(DeliveryError, match="destination_rejected"):
        asyncio.run(Outbound(post, blocked_dns).send("push", subscription, message, generate_vapid(),
                                                   "mailto:test@example.invalid", int(time.time())))


@pytest.mark.parametrize(("method", "raw", "paths", "complete"), [
    ("item/commandExecution/requestApproval", {"command": "x" * 4050}, [], True),
    ("item/fileChange/requestApproval", {"grantRoot": "/mock"}, ["example.txt"], False),
    ("item/permissions/requestApproval", {"permissions": {"example": "x" * 4050}}, [], True),
])
def test_approval_requires_the_entire_scope_to_be_visible(method, raw, paths, complete):
    from app.task_notifications import TaskNotices

    assert not TaskNotices._view(method, raw, paths, complete)["can_approve"]


def test_https_login_exposes_pwa_and_keeps_secure_session(settings):
    configure_owner(settings)
    settings.notification_external_url = "https://gui.example.test"
    application = create_app(settings, FakeRunner())
    with TestClient(application, base_url=settings.notification_external_url) as client:
        page = client.get("/login")
        assert 'href="/notification.webmanifest"' in page.text
        assert client.get("/notification.webmanifest").json()["display"] == "standalone"
        worker = client.get("/notification-sw.js")
        assert worker.headers["service-worker-allowed"] == "/"
        assert worker.headers["cache-control"] == "no-cache"
        response = login(client)
        assert response.status_code == 303 and "Secure" in response.headers["set-cookie"]
        policy = client.get("/api/notifications/settings").json()
        assert policy["external_link"] and policy["can_manage_external"]


def test_ntfy_alias_change_discards_prior_claims_and_backlog(db, settings):
    clock, sender = Clock(), Capture()
    first = worker(db, settings, clock, sender)
    policy = prefs()
    policy.push.enabled = False
    first.save(policy, True)

    def complete(tid):
        task(db, tid)
        start(db, tid)
        db.set_status(tid, "completed", task_outcome="success", finished_at="done")
        clock.now = max(clock.now, int(time.time()))

    complete("reserved")
    claims, _ = first._claim(clock.now)
    assert len(claims) == 1
    complete("unprojected")
    changed = worker(db, settings, clock, sender, json.dumps({
        "private": {"url": "http://127.0.0.1:8766", "topic": "different-topic"}}))
    asyncio.run(changed.tick())
    assert not sender.calls
    changed.save(policy, True)
    asyncio.run(changed._deliver(*claims[0]))
    asyncio.run(changed.tick())
    assert not sender.calls
    assert [row["state"] for row in status_rows(db)] == ["cancelled"]

    complete("new")
    asyncio.run(changed.tick())
    assert len(sender.calls) == 1


def test_local_policy_save_preserves_disabled_external_settings(db, settings):
    notifications = worker(db, settings, Clock(), Capture())
    notifications.save(prefs(), True)
    password_file = settings.notification_password_file
    settings.notification_password_file = ""
    settings.notification_ntfy_targets = ""
    with TestClient(create_app(settings, FakeRunner())) as client:
        saved = client.get("/api/notifications/settings").json()
        assert saved["targets"] == [] and not saved["can_manage_external"]
        policy = saved["policy"]
        policy["retention_days"] = 10
        result = client.put("/api/notifications/settings", json=policy)
        assert result.status_code == 200
        assert result.json()["policy"]["target"] == "private"
        policy["ntfy"]["enabled"] = False
        assert client.put("/api/notifications/settings", json=policy).status_code == 403
    settings.notification_password_file = password_file
    resumed = worker(db, settings, Clock(), Capture())
    with db._lock:
        assert not resumed._authorized(db._conn, "ntfy", resumed.policy(db._conn))


def test_quota_recovery_requires_fresh_allowance(make_manager):
    manager = make_manager()
    db = manager.db
    snapshot = {"windows": [], "reached_type": None}
    manager._set_limits(dict(snapshot, ordinary_usage_allowed=True), "read")
    task(db)
    db.set_status("task", "starting")
    db.set_status("task", "waiting-for-quota")
    manager._set_limits(dict(snapshot), "update")
    with db._lock:
        assert db._conn.execute("SELECT resolved FROM gui_notices WHERE kind='quota'").fetchone()[0] is None
        assert db._conn.execute("SELECT count(*) FROM gui_notices WHERE kind='quota_recovered'").fetchone()[0] == 0
    manager._set_limits(dict(snapshot, ordinary_usage_allowed=True), "read")
    with db._lock:
        assert db._conn.execute("SELECT resolved FROM gui_notices WHERE kind='quota'").fetchone()[0] is not None
        assert db._conn.execute("SELECT count(*) FROM gui_notices WHERE kind='quota_recovered'").fetchone()[0] == 1


def test_file_change_approval_shows_delete_and_move_and_rechecks_scope(db):
    from unittest.mock import Mock
    from app.task_notifications import TaskNotices

    notices = TaskNotices(db)
    task(db)
    client = Mock()
    changes = [
        {"path": "old.txt", "kind": {"type": "delete"}, "diff": "sample change"},
        {"path": "first.txt", "kind": {"type": "update", "move_path": "second.txt"}},
    ]
    notices.progress("task", "item/started", {"item": {"type": "fileChange", "id": "patch", "changes": changes}})
    notices.incoming("task", "turn", 1, client, {"id": 1, "method": "item/fileChange/requestApproval",
        "params": {"turnId": "turn", "itemId": "patch"}})
    old = notices.list("task")[0]
    assert old["can_approve"]
    details = json.loads(old["details"])["changes"]
    assert details == [{"type": "delete", "path": "old.txt"},
                       {"type": "update", "path": "first.txt", "move_path": "second.txt"}]
    notices.progress("task", "item/fileChange/patchUpdated", {"itemId": "patch", "changes": changes[:1]})
    new = notices.list("task")[0]
    with pytest.raises(ValueError, match="変更範囲"):
        notices.respond("task", old["id"], True, {}, revision=old["revision"])
    client.respond_request.assert_not_called()
    assert notices.respond("task", new["id"], True, {}, revision=new["revision"])
    client.respond_request.assert_called_once_with(1, {"decision": "accept"})


def test_turn_permission_grant_requires_explicit_turn_scope(db):
    from unittest.mock import Mock
    from app.task_notifications import TaskNotices

    task(db)
    notices = TaskNotices(db)
    client = Mock()
    permissions = {"network": {"enabled": True}}
    notices.incoming("task", "turn", 1, client, {"id": 1, "method": "item/permissions/requestApproval",
        "params": {"turnId": "turn", "permissions": permissions}})
    item = notices.list("task")[0]
    assert item["can_approve"] and item["scope"] == "turn"
    with pytest.raises(ValueError, match="ターン全体"):
        notices.respond("task", item["id"], True, {})
    client.respond_request.assert_not_called()
    assert notices.respond("task", item["id"], True, {}, scope="turn")
    client.respond_request.assert_called_once_with(1, {"permissions": permissions, "scope": "turn"})


@pytest.mark.parametrize("configured,host", [
    ("https://NODE.private.ts.net:443/", "127.0.0.1:8766"),
    ("", "node.private.ts.net"),
])
def test_serve_https_read_restart_and_origin_guard(settings, configured, host):
    settings.notification_external_url = configured
    origin = "https://node.private.ts.net"
    request = {"Origin": origin, "X-Forwarded-Proto": "https", "Sec-Fetch-Site": "same-origin"}
    base = "http://" + host
    app = create_app(settings, FakeRunner())
    with TestClient(app, base_url=base, client=("127.0.0.1", 39420)) as gui:
        db = app.state.manager.db
        for tid in ("alpha", "beta", "gamma"):
            task(db, tid, status="completed", task_outcome="needs_input")
        url = "/api/notifications"
        ids = [row["id"] for row in gui.get(url).json()["items"]]
        assert len(ids) == 3
        read = url + "/read"
        assert gui.post(read, headers=request, json={"ids": ids[:1]}).status_code == 200
        assert gui.get(url + "/count").json()["unread"] == 2
        info = gui.get(url + "/settings", headers=request).json()["origins"]
        assert info["backend"] == base and info["https"] == origin
        for spoof in ({"Origin": "null"}, {"Origin": origin + ":8443"}, {"Sec-Fetch-Site": "cross-site"},
                      {"Origin": origin + ".evil.example", "X-Forwarded-Host": "node.private.ts.net.evil.example"},
                      {"Origin": "https://other.private.ts.net", "Forwarded": 'proto=https;host=other.private.ts.net'}):
            assert gui.post(read, headers=request | spoof, json={"ids": ids}).status_code == 403
        assert gui.get(url + "/count").json()["unread"] == 2
        assert gui.post(read, headers=request, json={"ids": ids}).status_code == 200
        assert gui.post(read, headers=request, json={"ids": ids}).status_code == 200
        assert gui.get(url + "/count").json()["unread"] == 0
    with TestClient(create_app(settings, FakeRunner()), base_url=base) as again:
        rows = again.get(url + "?action=true").json()["items"]
        assert len(rows) == 3 and all(row["seen"] and row["resolved"] is None for row in rows)
        assert again.get(url + "/count").json()["unread"] == 0


def test_invalid_link_and_untrusted_forwarding(settings):
    settings.notification_external_url = "https://user:secret@node.private.ts.net/path"
    app = create_app(settings, FakeRunner())
    url = "/api/notifications"
    with TestClient(app, base_url="http://127.0.0.1:8766") as gui:
        info = gui.get(url + "/settings")
        assert info.json()["origins"]["invalid"] and "secret" not in info.text
        assert not info.json()["external_link"]
        assert gui.post(url + "/read", json={"ids": [1]},
                        headers={"Origin": "https://node.private.ts.net"}).status_code == 403
    settings.notification_external_url = ""
    app = create_app(settings, FakeRunner())
    with TestClient(app, base_url="http://node.private.ts.net", client=("192.0.2.1", 1000)) as gui:
        headers = {"X-Forwarded-Proto": "https", "X-Forwarded-For": "127.0.0.1",
                   "Origin": "https://node.private.ts.net", "Sec-Fetch-Site": "same-origin"}
        response = gui.post(url + "/read", headers=headers, json={"ids": [1]})
        assert response.status_code == 403 and response.json()["detail"]["code"] == "origin_rejected"


@pytest.mark.parametrize("operation", ["mark_read", "listing"])
def test_read_failure_is_safe_and_independent_of_task(settings, monkeypatch, operation):
    import sqlite3

    configure_owner(settings)
    app = create_app(settings, FakeRunner())
    with TestClient(app, base_url="https://testserver") as gui:
        url = "/api/notifications"
        assert gui.post(url + "/read", json={"ids": [1]}).status_code == 401
        assert login(gui).status_code == 303
        db = app.state.manager.db
        task(db, status="completed", task_outcome="needs_input")
        notice = gui.get(url).json()["items"][0]
        before = db.get_task("task")

        def unavailable(*args):
            raise sqlite3.OperationalError("private path")

        with monkeypatch.context() as m:
            m.setattr(store, operation, unavailable)
            reply = gui.get(url) if operation == "listing" else gui.post(url + "/read", json={"ids": [notice["id"]]})
            assert reply.status_code == 503 and reply.json()["detail"]["code"] == "notice_database"
            assert "private path" not in reply.text
            assert gui.get(url + "/count").json()["unread"] == 1
        assert gui.get(url).json()["unread"] == 1
        assert gui.post(url + "/read", json={"ids": [notice["id"]]}).is_success
        assert gui.get(url + "/count").json()["unread"] == 0
        assert db.get_task("task") == before


def test_loopback_https_login_without_origin_keeps_secure_cookie(settings):
    configure_owner(settings)
    settings.notification_external_url = "https://node.private.ts.net"
    app = create_app(settings, FakeRunner())
    with TestClient(app, base_url="http://127.0.0.1:8766", client=("127.0.0.1", 43820)) as gui:
        gui.headers["X-Forwarded-Proto"] = "https"
        response = login(gui)
        assert response.status_code == 303
        attributes = response.headers["set-cookie"].split("; ")[1:]
        assert {"Secure", "HttpOnly", "SameSite=strict"} <= set(attributes)
