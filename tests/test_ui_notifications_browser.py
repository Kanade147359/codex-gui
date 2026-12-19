"""Chromium UI and service worker with simulated browser push transport."""
import json
import os
import socket
import threading
import time

import pytest
import uvicorn

from app.main import create_app
from app.notification_transport import encode_key, generate_vapid, public_vapid
from conftest import FakeAppServer, FakeRunner
from test_notifications import configure_owner, task

pytestmark = pytest.mark.skipif(os.environ.get("CODEX_GUI_BROWSER") != "1", reason="opt-in Chromium check")


@pytest.fixture
def notice_gui(settings):
    configure_owner(settings)
    app = create_app(settings, FakeRunner(), FakeAppServer())
    db = app.state.manager.db
    task(db, "notice-browser", status="completed", task_outcome="needs_input")
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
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


def test_push_enroll_background_click_and_revoke(notice_gui, chromium):
    url, _ = notice_gui
    context = chromium.new_context()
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
