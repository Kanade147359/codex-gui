"""Exercise both surfaces against the real recommendations endpoint, with an isolated fake CLI."""
import os

import pytest

from app.models import now_iso
from test_recommendations import CATALOG, sample
from test_ui_mobile_browser import no_overflow

pytest_plugins = ["test_ui_mobile_browser"]

pytestmark = pytest.mark.skipif(os.environ.get("CODEX_GUI_BROWSER") != "1", reason="opt-in Chromium check")


@pytest.mark.parametrize("width", [390, 1280])
def test_dashboard_and_new_task_recommendations(browser, gui_url, width, git_repo, tmp_path):
    from playwright.sync_api import expect

    url, app = gui_url
    app.state.catalog._cached.update(CATALOG, preferred_model="alpha" if width == 390 else "", new_models=["beta"])
    for i in range(5):
        sample(app.state.manager.db, f"a{i}", at=now_iso())
        sample(app.state.manager.db, f"b{i}", "beta", "medium", costs=(20,), at=now_iso())
    page = browser.new_page(viewport={"width": width, "height": 850})
    page.goto(url)
    dashboard = page.locator("#dashboard-recommendation")
    for label in ("Recommended", "BETA · Medium", "10 recommendation candidates", "10 tasks with recorded usage",
                  "5 for the recommended choice", "90 days", "Confidence medium",
                  "New in Codex: beta", "Completion Gate 5/5"):
        expect(dashboard).to_contain_text(label)
    dashboard.locator("summary").click()
    expect(dashboard.locator("ul")).to_contain_text("Total 150")
    no_overflow(page)
    dashboard.screenshot(path=str(tmp_path / "dashboard.png"))

    page.locator("#new-task-btn").click()
    choice = page.locator("#model-select")
    effort = page.locator("#effort-select")
    rec = page.locator("#task-recommendation")
    expect(choice).to_have_value("alpha" if width == 390 else "")
    expect(choice.locator('[value="beta"]')).to_contain_text("Recommended · Medium")
    choice.select_option("beta")
    effort.select_option("high")
    prompt = page.locator('[name="prompt"]')
    prompt.fill("ドキュメントを作成")
    expect(rec).to_contain_text("Recommendation deferred")
    expect(rec).to_contain_text("Confidence unavailable")
    expect(choice.locator("option").filter(has_text="Recommended")).to_have_count(0)
    expect(choice).to_have_value("beta")
    expect(effort).to_have_value("high")
    choice.select_option("__custom__")
    page.locator("#model-custom").fill("manual")
    prompt.fill("バグを修正")
    expect(rec).to_contain_text("BETA · Medium")
    expect(choice).to_have_value("__custom__")
    expect(effort).to_have_value("high")
    no_overflow(page)
    rec.screenshot(path=str(tmp_path / "new-task.png"))
    page.locator("#cancel-btn").click()
    page.locator("#new-task-btn").click()
    expect(page.locator("#model-custom")).to_be_visible()
    expect(page.locator("#model-custom")).to_have_value("manual")
    expect(effort).to_have_value("high")
    page.locator('[name="repository"]').fill(str(git_repo))
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/tasks")) as response:
        page.locator("#run-btn").click()
    assert response.value.ok
    task = response.value.json()
    assert (task["model"], task["reasoning_effort"], task["service_tier"]) == ("manual", "high", "default")
    page.close()


def test_deferred_dashboard_shows_measurements_and_exclusions(browser, gui_url):
    from playwright.sync_api import expect

    url, app = gui_url
    db = app.state.manager.db
    astra = "gpt-6.3-astra"
    app.state.catalog._cached.update(models=[{"slug": astra, "name": "GPT-6.3 Astra", "efforts": ["persistent"],
                                              "default_effort": "persistent", "service_tiers": []}])
    sample(db, "a", astra, "persistent", costs=(2_000_000,), at=now_iso())
    db.update_attempt(db.list_attempts("a")[0]["id"], finished_at="2026-10-14T12:01:05Z")
    sample(db, "b", astra, "persistent", costs=(100, None), at=now_iso())
    sample(db, "c", astra, "persistent", costs=(100, 200), at=now_iso())
    db._execute("UPDATE turns SET model='gpt-6.2-sol' WHERE task_id='c' AND turn=2")
    sample(db, "d", astra, "default", prompt="Review logs", costs=(10,), at=now_iso())
    sample(db, "e", "gpt-6.2-sol", "high", prompt="Add logs", costs=(2_000_000_000,), at=now_iso())
    sample(db, "f", "gpt-6.1-sol", "high", prompt="Test logs", costs=(2_000,), at=now_iso())
    page = browser.new_page(viewport={"width": 320, "height": 850})
    page.goto(url)
    dashboard = page.locator("#dashboard-recommendation")
    expect(dashboard).to_contain_text("Recommendation deferred")
    expect(dashboard).to_contain_text("6 tasks with recorded usage across all profiles")
    dashboard.locator("summary").click()
    for label in ("GPT-6.3 Astra · Persistent", "95% CI", "P95 1 min 5 s", "Cached input 1M",
                  "Uncached input 1M", "Output 10", "Reasoning 3", "Total 2M", "Total 2B", "Total 2.01K", "Tokens per gate pass —",
                  "Mixed execution settings or sessions (1)", "Unknown model, effort or service tier (1)",
                  "Incomplete usage or timing (1)"):
        expect(dashboard).to_contain_text(label)
    no_overflow(page)
    page.close()
