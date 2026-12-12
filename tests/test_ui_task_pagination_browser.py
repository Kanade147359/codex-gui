"""CODEX_GUI_BROWSER=1 pytest tests/test_ui_task_pagination_browser.py"""
import os
from urllib.parse import parse_qs, urlparse

import pytest

from test_task_pagination import seed_tasks
from test_ui_attachments_browser import gui_url  # noqa: F401
from test_ui_mobile_browser import browser, no_overflow  # noqa: F401

pytestmark = pytest.mark.skipif(os.environ.get("CODEX_GUI_BROWSER") != "1", reason="opt-in Chromium check")


@pytest.mark.parametrize("width", [320, 1280])
def test_page_sizes_filters_polling_changes_and_persistence(browser, gui_url, width):
    from playwright.sync_api import expect
    url, app = gui_url
    db = app.state.manager.db
    seed_tasks(db)
    context = browser.new_context(viewport={"width": width, "height": 844})
    page = context.new_page()
    errors, requests = [], []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("request", lambda r: requests.append(r.url) if "/api/tasks" in r.url else None)
    rows = page.locator("#task-cards .task-card" if width <= 768 else "#tasks-body tr[data-id]")
    page.goto(url)
    expect(page.locator("#task-page-info")).to_have_text("Page 1 / 8 · 73 tasks")
    expect(rows).to_have_count(10)
    no_overflow(page)
    page.locator("#task-next").click()
    expect(page.locator("#task-page-info")).to_have_text("Page 2 / 8 · 73 tasks")
    first = rows.first.get_attribute("data-task-card" if width <= 768 else "data-id")
    with page.expect_response(lambda r: "/api/tasks/page?" in r.url and parse_qs(urlparse(r.url).query)["page"] == ["2"]):
        pass  # the periodic refresh must keep page 2
    expect(rows.first).to_have_attribute("data-task-card" if width <= 768 else "data-id", first)
    # No DOM replacement when the returned page is unchanged.
    rows.first.evaluate("el => { window.originalTaskRow = el; }")
    with page.expect_response(lambda r: "/api/tasks/page?" in r.url):
        pass
    page.wait_for_timeout(100)
    assert rows.first.evaluate("el => el === window.originalTaskRow")
    db._execute("UPDATE tasks SET status = 'stopped' WHERE id = 'task-072'")
    expect(page.locator("#summary")).to_contain_text("Stopped: 1", timeout=6000)
    expect(page.locator("#task-page-info")).to_have_text("Page 2 / 8 · 73 tasks")
    page.locator("#task-prev").click()
    expect(page.locator("#task-page-info")).to_have_text("Page 1 / 8 · 73 tasks")
    page.locator("#task-next").click()
    expect(page.locator("#task-page-info")).to_have_text("Page 2 / 8 · 73 tasks")
    page.locator("#task-search").fill("Task 000")
    expect(page.locator("#task-page-info")).to_have_text("Page 1 / 1 · 1 tasks")
    expect(rows).to_have_count(1)
    page.locator("#task-status").select_option("completed")
    expect(page.locator("#task-page-info")).to_have_text("Page 1 / 1 · 0 tasks")
    expect(rows).to_have_count(0)
    page.locator("#task-search").fill("")
    expect(page.locator("#task-page-info")).to_have_text("Page 1 / 5 · 48 tasks")
    page.locator("#repo-filter").select_option("/fixture/repo-1")
    expect(page.locator("#task-page-info")).to_have_text("Page 1 / 3 · 24 tasks")
    page.locator("#task-sort").select_option("name_asc")
    expect(rows.first).to_contain_text("Task 001")
    page.locator("#repo-filter").select_option("")
    page.locator("#task-status").select_option("")
    for size, pages in ((30, 3), (50, 2), (10, 8)):
        page.locator("#task-page-size").select_option(str(size))
        expect(page.locator("#task-page-info")).to_have_text(f"Page 1 / {pages} · 73 tasks")
        expect(rows).to_have_count(size)
        page.locator("#task-next").click()
        expect(page.locator("#task-page-info")).to_have_text(f"Page 2 / {pages} · 73 tasks")
        expect(rows).to_have_count(min(size, 73 - size))
        no_overflow(page)
    page.locator("#task-page-size").select_option("50")
    page.reload()
    expect(page.locator("#task-page-size")).to_have_value("50")
    expect(rows).to_have_count(50)
    page.locator("#task-next").click()
    expect(rows).to_have_count(23)
    db._execute("DELETE FROM tasks WHERE id <= 'task-022'")
    expect(page.locator("#task-page-info")).to_have_text("Page 1 / 1 · 50 tasks", timeout=6000)
    expect(rows).to_have_count(50)
    db.create_task(id="new", name="New task", repository="/fixture/repo-0", worktree="/fixture/new", branch="new",
                   base_ref="main", base_sha="abc", prompt="fixture", status="completed", created_at="2027")
    expect(page.locator("#task-page-info")).to_have_text("Page 1 / 2 · 51 tasks", timeout=6000)
    page.locator("#task-next").click()
    expect(page.locator("#task-page-info")).to_have_text("Page 2 / 2 · 51 tasks")
    expect(rows).to_have_count(1)
    # Queue/log views have the same pagination controls on phones.
    if width <= 768:
        for tab in ("queue", "logs", "tasks"):
            page.locator(f'[data-mobile-tab="{tab}"]').click()
            expect(page.locator("#task-next")).to_be_visible()
            no_overflow(page)
    assert not errors, errors
    assert requests and all(urlparse(r).path != "/api/tasks" for r in requests), requests
    page.locator("#new-task-btn").click()
    page.locator('[name="run_mode"][value="after"]').check()
    expect(page.locator("#deps-list input[name=dep]")).to_have_count(51)
    # The picker still includes tasks outside the dashboard page and its filters.
    expect(page.locator('#deps-list input[value="new"]')).to_have_count(1)
    expect(page.locator('#deps-list input[value="task-023"]')).to_have_count(1)
    context.close()


def test_slow_responses_navigation_and_recovery(browser, gui_url):
    from playwright.sync_api import expect
    url, app = gui_url
    seed_tasks(app.state.manager.db)
    context = browser.new_context()
    page = context.new_page()
    page.goto(url)
    expect(page.locator("#task-page-info")).to_have_text("Page 1 / 8 · 73 tasks")
    held = []

    def delay(route):
        if parse_qs(urlparse(route.request.url).query).get("page") == ["2"]:
            held.append((route, route.fetch().json()))
        else:
            route.continue_()

    page.route("**/api/tasks/page?*", delay)
    page.locator("#task-next").click()
    page.wait_for_timeout(2300)
    assert len(held) == 1  # slow refreshes do not overlap on a timer
    page.locator("#task-search").fill("Task 000")
    expect(page.locator("#task-page-info")).to_have_text("Page 1 / 1 · 1 tasks")
    route, data = held[0]
    route.fulfill(json=data)
    page.wait_for_timeout(100)
    expect(page.locator("#task-page-info")).to_have_text("Page 1 / 1 · 1 tasks")
    page.unroute("**/api/tasks/page?*", delay)
    page.route("**/api/tasks/page?*", lambda r: r.fulfill(status=503, json={"detail": "test offline"}))
    expect(page.locator("#task-list-error")).to_contain_text("test offline", timeout=6000)
    expect(page.locator("#task-page-info")).to_have_text("Page 1 / 1 · 1 tasks")
    page.unroute("**/api/tasks/page?*")
    expect(page.locator("#task-list-error")).to_be_empty(timeout=6000)
    context.close()
