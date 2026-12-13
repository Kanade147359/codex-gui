"""Dashboard update checks with a fake CLI and registry, including the mobile header."""
import asyncio
import os
from unittest.mock import AsyncMock

import httpx
import pytest
from semver import Version
from test_ui_attachments_browser import gui_url  # noqa: F401

from app import cli_updates as cli

pytestmark = pytest.mark.skipif(os.environ.get("CODEX_GUI_BROWSER") != "1", reason="opt-in Chromium check")


@pytest.fixture
def fake_releases(monkeypatch):
    monkeypatch.setattr(cli, "locate", lambda _: ("/opt/test/bin/codex", "npm", "id"))
    monkeypatch.setattr(cli, "installed_version", AsyncMock(return_value=Version.parse("0.9.9")))
    latest = AsyncMock(return_value=Version.parse("0.10.0"))
    monkeypatch.setattr(cli, "fetch_latest", latest)
    return latest


def test_dashboard_and_header(fake_releases, gui_url):  # noqa: F811
    playwright = pytest.importorskip("playwright.sync_api")
    url, _ = gui_url
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        try:
            page.goto(url)
            notice = page.locator("#cli-notice")
            notice.wait_for()
            assert "0.10.0" in notice.inner_text()
            assert page.locator("#cli-status").inner_text() == "更新あり"
            assert page.locator("#cli-path").inner_text() == "/opt/test/bin/codex"
            assert page.locator("#cli-current").inner_text() == "0.9.9"
            assert page.locator("#cli-latest").inner_text() == "0.10.0"
            assert page.locator("#cli-source").inner_text().lower() == "(npm)"
            assert page.locator("#cli-time").inner_text() != "—"
            assert page.locator("#cli-notes").get_attribute("href").endswith("/tag/rust-v0.10.0")
            enabled = page.locator("#cli-enabled")
            interval = page.locator("#cli-interval")
            assert enabled.is_checked() and interval.input_value() == "6"
            enabled.uncheck()
            with page.expect_response("**/api/cli-updates/settings"):
                interval.select_option("12")
            page.set_viewport_size({"width": 390, "height": 844})
            page.goto(url + "/storage")
            notice.click()
            page.wait_for_function("document.querySelector('#cli-interval')?.value === '12'")
            assert not enabled.is_checked()
            assert page.locator("#cli-updates").is_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert fake_releases.await_count == 1

            fake_releases.return_value = Version.parse("0.9.9")
            page.locator("#cli-check").click()
            page.get_by_text("更新なし", exact=True).wait_for()
            assert notice.is_hidden()
            fake_releases.side_effect = httpx.ConnectError("offline")
            page.locator("#cli-check").click()
            page.get_by_text("配布元との通信に失敗しました", exact=True).wait_for()
            assert fake_releases.await_count == 3

            for error, message in (
                (asyncio.TimeoutError(), "CLI の実行がタイムアウトしました"),
                (ValueError(), "インストール済み CLI のバージョンを解析できません"),
                (OSError(), "CLI を実行できません"),
            ):
                cli.installed_version.side_effect = error
                page.locator("#cli-check").click()
                page.get_by_text(message, exact=True).wait_for()
            cli.installed_version.side_effect = None
            fake_releases.side_effect = httpx.HTTPStatusError(
                "rate limited", request=httpx.Request("GET", cli.SOURCES["GitHub"]), response=httpx.Response(403))
            with pytest.MonkeyPatch.context() as monkeypatch:
                monkeypatch.setattr(cli, "locate", lambda _: ("/opt/test/bin/codex", "GitHub", "id"))
                page.locator("#cli-check").click()
                page.get_by_text("GitHub API からリリース情報を取得できません (HTTP 403)", exact=True).wait_for()
            assert page.locator("#cli-current").inner_text() == "0.9.9"
            assert not errors
        finally:
            browser.close()
