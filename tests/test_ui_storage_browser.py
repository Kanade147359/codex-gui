"""Opt-in browser regression: temporary DB/repository, fake Codex, localhost ephemeral port."""
import os

import pytest

from test_ui_attachments_browser import gui_url  # noqa: F401

pytestmark = pytest.mark.skipif(os.environ.get('CODEX_GUI_BROWSER') != '1', reason='opt-in Chromium check')


def test_storage_dry_run_settings_and_history(gui_url):
    playwright = pytest.importorskip('playwright.sync_api')
    url, _ = gui_url
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get('CODEX_GUI_CHROMIUM') or None)
        page = browser.new_page(viewport={'width': 390, 'height': 844})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        try:
            page.goto(url + '/storage')
            page.wait_for_function("!document.getElementById('gc-dry-run').disabled")
            page.wait_for_selector('#storage-volumes tr')
            assert page.locator('#storage-volumes tr').count() >= 3
            assert 'タスク' in page.locator('#storage-admission').inner_text()
            assert 'sccache' in page.locator('#storage-cache-tools').inner_text()
            assert 'ccache' in page.locator('#storage-cache-tools').inner_text()
            assert 'tmp/tasks' in page.locator('#storage-volumes').inner_text()
            assert page.locator('#gc-days').input_value() == '5'
            assert not page.locator('#gc-delete').is_checked()
            assert page.locator('#gc-run').is_disabled()
            page.locator('#gc-dry-run').click()
            page.wait_for_function("document.getElementById('gc-message').textContent.includes('の調査が完了しました。')")
            assert '候補 0 件' in page.locator('#gc-summary').inner_text()
            assert 'Dry Run' in page.locator('#gc-history').inner_text()
            page.locator('#gc-days').fill('7')
            page.locator('#gc-settings button').click()
            page.wait_for_function("document.getElementById('gc-message').textContent === '設定を保存しました。'")
            page.reload()
            page.wait_for_function("document.getElementById('gc-days').value === '7'")
            assert not errors
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
        finally:
            browser.close()

def test_storage_summary_metadata_excludes_full_rows(gui_url):
    playwright = pytest.importorskip('playwright.sync_api')
    url, _ = gui_url
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        try:
            page.goto(url + '/storage')
            page.wait_for_selector('#storage-volumes tr')
            assert not page.locator('#gc-item-details').evaluate('(el) => el.open')
            assert page.locator('#gc-items tr').count() == 0
            assert page.locator('#gc-helper-status').inner_text()
        finally:
            browser.close()


def test_mobile_storage_saved_report_lazy_pages_and_filters(gui_url):
    playwright = pytest.importorskip('playwright.sync_api')
    url, app = gui_url
    db = app.state.manager.db
    items = [dict(path=f'/managed/{index}/target', bytes=2**30, candidate=index < 31,
                  reasons=[] if index < 31 else ['within_retention']) for index in range(105)]
    run = db.gc_start(True, 'fixture')
    db.gc_finish(run, dict(items=items, dry_run=True, status='completed', candidate_count=31,
                           candidate_bytes=31 * 2**30, total_bytes=105 * 2**30, released_bytes=0,
                           size_complete=False, excluded_reasons={'within_retention': 74}))
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={'width': 390, 'height': 844})
        requests = []
        page.on('request', lambda req: requests.append(req.url))
        try:
            page.goto(url + '/storage')
            expect = playwright.expect
            summary = page.locator('#gc-summary')
            expect(summary).to_contain_text(f'#{run} / Dry Run: 候補 31 件 / 31.00 GiB')
            expect(summary).to_contain_text('検出 105 件 / 105.00 GiB')
            expect(summary).to_contain_text('一部未集計')
            expect(page.locator('#gc-reasons')).to_contain_text('within_retention: 74')
            assert not any('/items?' in request for request in requests)
            page.locator('#gc-item-details summary').click()
            rows = page.locator('#gc-items tr')
            expect(rows).to_have_count(30)
            page.locator('#gc-items-next').click()
            expect(rows).to_have_count(1)
            expect(rows.first).to_contain_text('/managed/30/target')
            expect(page.locator('#gc-items-next')).to_be_disabled()
            page.locator('#gc-items-prev').click()
            expect(rows.first).to_contain_text('/managed/0/target')
            page.select_option('#gc-items-filter', 'excluded')
            expect(rows.first).to_contain_text('/managed/31/target')
            page.select_option('#gc-items-page-size', '50')
            expect(rows).to_have_count(50)
            page.select_option('#gc-items-filter', 'all')
            expect(rows.first).to_contain_text('/managed/0/target')
            page.select_option('#gc-items-page-size', '100')
            expect(rows).to_have_count(100)
            page.locator('#gc-items-next').click()
            expect(rows).to_have_count(5)
            expect(page.locator('#gc-items-status')).to_contain_text('全 105 件中 101–105 件')
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
            page.locator('#gc-history button', has_text=f'#{run} ').click()
            expect(rows).to_have_count(0)
            assert not page.locator('#gc-item-details').evaluate('(el) => el.open')
        finally:
            browser.close()


def test_storage_distinguishes_opt_in_from_audited_result(gui_url, monkeypatch):
    playwright = pytest.importorskip('playwright.sync_api')
    url, app = gui_url
    monkeypatch.setenv("CODEX_GUI_GC_PROCESS_HELPER", "1")
    monkeypatch.setattr("app.routes._trusted_helper", lambda: True)
    monkeypatch.setattr("app.gc_processes._helper_snapshot", lambda roots: pytest.fail("no helper on page load"))
    db = app.state.manager.db
    run = db.gc_start(True, "fixture")
    db.gc_finish(run, dict(items=[], dry_run=True, status="completed",
                           last_observation=dict(source="local", unknown=True, helper_failed=True),
                           excluded_reasons={"removed_owner_manual_review": 1}))
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            page = browser.new_page()
            page.goto(url + "/storage")
            status = page.locator("#gc-helper-status")
            playwright.expect(status).to_contain_text("利用設定あり（動作未確認）")
            playwright.expect(status).to_contain_text("ヘルパー呼び出し失敗、不明（削除保留）")
            playwright.expect(page.locator("#gc-reasons")).to_contain_text("所有元の作業ツリーは削除済み")
        finally:
            browser.close()
