"""Real polling and bidirectional history in isolated desktop and mobile Chromium."""
import os

import pytest

from app.logstore import TaskLog
from test_task_pagination import seed_tasks
from test_ui_attachments_browser import gui_url  # noqa: F401
from test_ui_mobile_browser import browser, no_overflow  # noqa: F401

pytestmark = pytest.mark.skipif(os.environ.get("CODEX_GUI_BROWSER") != "1", reason="opt-in Chromium check")


@pytest.mark.parametrize("width", [360, 1280])
def test_log_window_and_reconnect(browser, gui_url, width):
    from playwright.sync_api import expect
    url, app = gui_url
    m = app.state.manager
    seed_tasks(m.db, 2)
    path = m.log_path("task-000")
    log = TaskLog(path)
    for i in range(5100):
        log.add_system(f"行{i}")
    log.add_event("item/completed/agentMessage", "summary", {"text": "X" * 2_200_000})
    log.add_system("tail")
    log.close()
    TaskLog.note(m.log_path("task-001"), "another task")
    page = browser.new_page(viewport={"width": width, "height": 800}, is_mobile=width < 500, has_touch=width < 500)
    errors, requests = [], []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("request", lambda r: requests.append(r.url) if "/log?" in r.url else None)
    page.goto(f"{url}/tasks/task-000#logs")
    rows = page.locator("#log .msg")
    expect(rows.last).to_have_text("tail")
    assert rows.count() <= 250
    assert len(requests) == 1
    page.locator("#log-older").click()
    expect(page.locator("#log .agent_message")).to_have_count(1)
    page.locator("#log .agent_message .type").click()
    expect(page.locator("#log pre")).to_contain_text("XXXXX")
    page.locator("#log .agent_message .type").click()
    for _ in range(5):
        page.locator("#log-older").click()
    expect(page.locator("#log-newer")).to_be_visible()
    assert rows.count() <= 750
    lines = [int(s[1:]) for s in rows.all_text_contents()]
    assert lines == list(range(lines[0], lines[-1] + 1))
    no_overflow(page)
    page.locator("#log-newer").click()
    expect(rows.last).not_to_have_text(f"行{lines[-1]}")
    page.locator("#log-latest").click()
    expect(rows.last).to_have_text("tail")
    page.route("**/log?**", lambda route: route.abort(), times=1)
    TaskLog.note(path, "once")
    expect(page.locator("#log-error")).to_be_visible(timeout=6000)
    expect(rows.last).to_have_text("once", timeout=6000)
    expect(page.locator("#log-error")).to_be_hidden()
    assert rows.all_text_contents().count("once") == 1
    assert page.locator("#log").evaluate("el => el.scrollHeight - el.scrollTop - el.clientHeight < 2")
    page.goto(f"{url}/tasks/task-001#logs")
    expect(rows).to_have_text(["another task"])
    assert not errors
