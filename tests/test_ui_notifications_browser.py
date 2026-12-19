"""Chromium UI and service worker with simulated browser push transport."""
import base64
from contextlib import contextmanager
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import socket
import ssl
import subprocess
import threading
import time

import pytest
import uvicorn

from app.main import create_app
from app.notification_transport import encode_key, generate_vapid, public_vapid
from conftest import FakeAppServer, FakeRunner
from test_notifications import Capture, configure_owner, task

pytestmark = pytest.mark.skipif(os.environ.get("CODEX_GUI_BROWSER") != "1", reason="opt-in Chromium check")


@contextmanager
def running_gui(settings):
    configure_owner(settings)
    app = create_app(settings, FakeRunner(), FakeAppServer())
    app.state.notices.outbound = Capture()
    db = app.state.manager.db
    task(db, "notice-browser", status="completed", task_outcome="needs_input")
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", proxy_headers=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    try:
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(.01)
        assert server.started
        yield f"http://127.0.0.1:{port}", db
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()
        assert not thread.is_alive()


@pytest.fixture
def notice_gui(settings):
    with running_gui(settings) as gui:
        yield gui


@pytest.fixture
def chromium():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as p:
        with p.chromium.launch(channel="chromium") as browser:
            yield browser


def sign_in(page, url, path="/notifications"):
    page.goto(url + path)
    page.get_by_label("ユーザー名").fill("owner")
    page.get_by_label("パスワード").fill("isolated-long-password")
    page.get_by_role("button", name="ログイン").click()
    page.wait_for_url(url + path)


@pytest.mark.parametrize("width", [1280, 390])
def test_center_filter_mark_read_and_task_navigation(notice_gui, chromium, width):
    url, _ = notice_gui
    context = chromium.new_context(viewport={"width": width, "height": 840})
    page = context.new_page()
    sign_in(page, url)
    page.locator("#notice-count").wait_for()
    assert page.locator("#notice-count").text_content() == "1"
    page.get_by_text("未解決の要対応のみ").check()
    second = context.new_page()
    second.goto(url + "/notifications")
    second.get_by_role("button", name="既読にする").click()
    assert second.get_by_text("未解決", exact=True).is_visible()
    page.bring_to_front()
    page.locator("#notice-count").wait_for(state="hidden")
    page.get_by_role("link", name="追加の入力が必要です").click()
    page.wait_for_url(url + "/tasks/notice-browser#completion-gate")
    assert page.locator("#completion-gate").is_visible()
    page.goto(url + "/notifications/settings")
    page.get_by_role("button", name="保存", exact=True).wait_for()
    page.get_by_text("イベント別の配信").click()
    page.locator("#notice-aggregate").fill("7")
    page.get_by_role("button", name="保存", exact=True).click()
    page.get_by_text("通知設定を保存しました。").wait_for()
    assert page.locator("#notice-aggregate").input_value() == "7"
    assert page.evaluate("document.documentElement.scrollWidth === document.documentElement.clientWidth")
    context.close()


def simulate_subscription(context, url):
    context.grant_permissions(["notifications"], origin=url)
    endpoint = "https://fcm.googleapis.com/fcm/send/local-simulation"
    keys = {"p256dh": public_vapid(generate_vapid()), "auth": encode_key(b"1234567890abcdef")}
    subscription = json.dumps(dict(endpoint=endpoint, keys=keys))
    context.add_init_script("const subscription = " + subscription + ";" + """
      let active = null;
      if (!window.PushManager) Object.defineProperty(window, "PushManager", { value: class PushManager {} });
      Object.defineProperty(ServiceWorkerRegistration.prototype, "pushManager", { configurable: true, get: () => ({
        getSubscription: async () => active,
        subscribe: async options => {
          if (!options.userVisibleOnly || options.applicationServerKey.byteLength !== 65) throw Error("invalid VAPID");
          active = { options, toJSON: () => subscription, unsubscribe: async () => { active = null; return true; }};
          return active;
        }
      }) });
    """)


def test_push_enroll_background_click_and_revoke(notice_gui, chromium):
    url, _ = notice_gui
    context = chromium.new_context()
    simulate_subscription(context, url)
    page = context.new_page()
    sign_in(page, url, "/notifications/settings")
    page.get_by_role("button", name="保存", exact=True).wait_for()
    assert page.locator("#notice-register").is_enabled(), (
        page.locator("#notice-browser-status").text_content(),
        page.evaluate("({secure: isSecureContext, sw: 'serviceWorker' in navigator, "
                      "push: 'PushManager' in window, notification: typeof Notification, "
                      "permission: window.Notification?.permission})"),
    )
    page.locator("#notice-register").click()
    page.get_by_text("端末を登録しました。").wait_for()
    page.locator("#notice-enabled-push").check()
    page.get_by_role("button", name="保存", exact=True).click()
    page.get_by_text("通知設定を保存しました。").wait_for()
    # No publishing call to a real push service. The browser worker receives a
    # synthetic push event and uses its real registration to show a notification.
    device = page.request.get(url + "/api/notifications/settings").json()["devices"][0]["id"]
    worker = context.service_workers[0]
    page.goto(url + "/notifications")
    page.get_by_role("link", name="追加の入力が必要です").wait_for()
    context.new_page().goto("about:blank")
    payload = {"body": "要対応 · 模擬 Web Push", "device": device, "url": url + "/notifications/open/1"}
    worker.evaluate("""async payload => {
      const event = new Event("push");
      Object.defineProperties(event, {data: {value: {json: () => payload}},
        waitUntil: {value: promise => { self.testPush = promise; }}});
      self.dispatchEvent(event);
      await self.testPush;
    }""", payload)
    assert worker.evaluate("async () => (await registration.getNotifications())[0]?.body") == payload["body"]
    opened = worker.evaluate("""async () => {
      const [notice] = await registration.getNotifications();
      clients.openWindow = async link => { self.testLink = link; };
      const event = new Event("notificationclick");
      Object.defineProperties(event, {notification: {value: notice},
        waitUntil: {value: promise => { self.testClick = promise; }}});
      self.dispatchEvent(event);
      await self.testClick;
      return self.testLink;
    }""")
    assert opened == payload["url"]
    page.goto(opened)
    page.wait_for_url(url + "/tasks/notice-browser#completion-gate")
    page.goto(url + "/notifications/settings")
    page.get_by_role("button", name="解除").click()
    page.get_by_text("端末を解除しました。").wait_for()
    assert page.request.get(url + f"/api/notifications/devices/{device}/active").status == 404
    context.close()


def test_turn_permission_button_explains_duration(notice_gui, chromium):
    url, _ = notice_gui
    context = chromium.new_context(viewport={"width": 390, "height": 840})
    page = context.new_page()
    sign_in(page, url)
    answers, prompts = [], []

    def requests(route):
        if route.request.method == "POST":
            answers.append(route.request.post_data_json)
            route.fulfill(json={"ok": True})
        else:
            route.fulfill(json={"requests": [] if answers else [{
                "id": "operation", "kind": "approval", "title": "追加の権限", "details": "表示された権限",
                "reason": "", "scope": "turn", "can_approve": True, "revision": None}]})

    def confirm(dialog):
        prompts.append(dialog.message)
        dialog.accept()

    page.route("**/api/tasks/notice-browser/codex-requests**", requests)
    page.on("dialog", confirm)
    page.goto(url + "/tasks/notice-browser#codex-requests")
    with page.expect_response("**/codex-requests/operation"):
        page.get_by_role("button", name="このターンの権限を付与").click()
    assert prompts == ["表示された権限を、このターンの終了まで付与しますか？"]
    assert answers == [{"approve": True, "scope": "turn", "revision": None}]
    context.close()


@pytest.fixture
def https_proxy(settings, tmp_path):
    """HTTPS browser -> local TLS terminator -> HTTP GUI with a rewritten Host."""
    host = "gui.private.test"

    class Proxy(BaseHTTPRequestHandler):
        def forward(self):
            upstream = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                headers = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "connection")}
                headers["X-Forwarded-Proto"] = "https"
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                upstream.request(self.command, self.path, body, headers)
                response = upstream.getresponse()
                self.send_response(response.status)
                for name, value in response.getheaders():
                    if name.lower() not in ("connection", "transfer-encoding"):
                        self.send_header(name, value)
                self.end_headers()
                self.wfile.write(response.read())
            finally:
                upstream.close()

        do_GET = do_POST = do_PUT = do_DELETE = forward

        def log_message(self, *args):
            pass

    cert, key = tmp_path / "test.crt", tmp_path / "test.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-keyout", str(key), "-out", str(cert), "-subj", f"/CN={host}"],
                   check=True, capture_output=True)
    # Chromium's service worker also verifies TLS. Trust only this disposable test key.
    public = subprocess.check_output(["openssl", "pkey", "-in", str(key), "-pubout", "-outform", "DER"])
    pin = base64.b64encode(hashlib.sha256(public).digest()).decode("ascii")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    with ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as proxy:
        proxy.socket = ctx.wrap_socket(proxy.socket, server_side=True, do_handshake_on_connect=False)
        url = f"https://{host}:{proxy.server_port}"
        settings.notification_external_url = url
        with running_gui(settings) as (internal, db):
            port = int(internal.rsplit(":", 1)[1])
            thread = threading.Thread(target=proxy.serve_forever, daemon=True)
            thread.start()
            try:
                yield url, db, pin
            finally:
                proxy.shutdown()
                thread.join(5)


def test_proxy_sync_independent_devices_and_push(https_proxy):
    playwright = pytest.importorskip("playwright.sync_api")
    url, db, pin = https_proxy
    for ident in ("second", "third"):
        task(db, ident, status="completed", task_outcome="needs_input")
    with playwright.sync_playwright() as p, p.chromium.launch(channel="chromium", args=[
            "--host-resolver-rules=MAP gui.private.test 127.0.0.1", "--no-proxy-server",
            "--ignore-certificate-errors-spki-list=" + pin]) as browser:
        desktop = browser.new_context()
        mobile = browser.new_context(viewport={"width": 390, "height": 820},
                                     is_mobile=True, has_touch=True)
        simulate_subscription(desktop, url)
        pc, phone = desktop.new_page(), mobile.new_page()
        for page in (pc, phone):
            page.set_default_timeout(12000)
            sign_in(page, url)
            playwright.expect(page.locator("#notice-count")).to_have_text("3")
        pc.bring_to_front()
        pc.get_by_role("button", name="既読にする").first.click()
        phone.bring_to_front()
        playwright.expect(phone.locator("#notice-count")).to_have_text("2", timeout=12000)
        with phone.expect_response("**/api/notifications/read") as saved:
            phone.locator("#notice-read-page").click()
        assert saved.value.status == 200
        phone.locator("#notice-count").wait_for(state="hidden")
        pc.bring_to_front()
        pc.locator("#notice-count").wait_for(state="hidden")
        pc.reload()
        pc.get_by_text("未解決", exact=True).first.wait_for()
        assert pc.get_by_text("未解決", exact=True).count() == 3
        assert not pc.get_by_role("button", name="既読にする").count()
        phone.bring_to_front()
        phone.route("**/api/notifications?*", lambda route: route.abort(), times=1)
        phone.evaluate("window.dispatchEvent(new Event('online'))")
        playwright.expect(phone.locator("#notice-sync")).to_contain_text("通信に失敗")
        phone.locator("#notice-sync").wait_for(state="hidden")
        for page in (phone, pc):
            page.bring_to_front()
            page.goto(url + "/notifications/settings")
            playwright.expect(page.locator("#notice-origins")).to_contain_text(url)
            assert "http://127.0.0.1:" in page.locator("#notice-origins").inner_text()
            assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
        pc.locator("#notice-register").click()
        playwright.expect(pc.locator("#notice-settings-status")).to_have_text("端末を登録しました。")
        pc.locator("#notice-enabled-push").check()
        pc.get_by_role("button", name="保存", exact=True).click()
        pc.get_by_text("通知設定を保存しました。").wait_for()
        pc.locator("#notice-test-push").click()
        pc.get_by_text("テスト通知を予約しました。", exact=False).wait_for()
        pc.get_by_role("button", name="解除").click()
        pc.get_by_text("端末を解除しました。").wait_for()
        pc.get_by_role("button", name="ログアウト").click()
        pc.wait_for_url(url + "/login*")
        phone.bring_to_front()
        phone.reload()
        phone.get_by_role("button", name="保存", exact=True).wait_for()
