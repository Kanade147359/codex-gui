"""Isolated desktop/mobile E2E with fixture CLIs; no provider billing."""
import os

import pytest

from test_ui_attachments_browser import gui_url  # noqa: F401
from test_providers import FakeClaude

pytestmark = pytest.mark.skipif(os.environ.get('CODEX_GUI_BROWSER') != '1', reason='opt-in Playwright browser check')


@pytest.mark.parametrize('width', [390, 1440])
def test_provider_selection_usage_continue_schedule_and_default(gui_url, width):
    from playwright.sync_api import sync_playwright
    url, app = gui_url
    app.state.manager.claude_runner = FakeClaude()
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport=dict(width=width,height=1000))
        errors=[]; page.on('pageerror', lambda e: errors.append(str(e)))
        page.goto(url)
        page.locator('#new-task-btn').click()
        page.locator('#provider-select').select_option('claude')
        assert page.locator('#model-select option').all_text_contents() == ['Default','Opus','Sonnet','Haiku','Other…']
        assert page.locator('#effort-select').input_value() == 'default'
        assert page.locator('#ctx-tool-profile').is_disabled()
        assert page.locator('#ctx-tool-output').is_disabled()
        page.locator('[name="prompt"]').fill('ok fixture')
        from test_attachments import image_bytes
        page.locator('#new-task-attachments input[type=file]').set_input_files(
            dict(name='claude.png', mimeType='image/png', buffer=image_bytes()))
        page.locator('[name="extra_usage_disabled_confirmed"]').check()
        page.locator('#run-btn').click()
        page.locator('#new-task-dialog').wait_for(state='hidden') if page.locator('#new-task-dialog').count() else page.wait_for_timeout(200)
        target = '#task-cards .task-card-link' if width < 769 else '#tasks-body tr[data-id]'
        page.locator(target).first.click()
        page.wait_for_url('**/tasks/*')
        page.wait_for_function("document.querySelector('#meta').textContent.includes('Claude Code')")
        page.wait_for_function("!document.querySelector('#send-btn').disabled")
        assert page.locator('#send-fast-btn').is_hidden()
        page.wait_for_function("document.querySelector('#context-dl').textContent.includes('Remaining')")
        task_id = page.url.rsplit('/',1)[-1]
        initial = page.request.get(url+'/api/tasks/'+task_id).json()
        page.locator('#instruction').fill('slow continuation')
        with page.expect_response(f'**/api/tasks/{task_id}/messages') as response:
            page.locator('#send-btn').click()
        assert response.value.ok, response.value.text()
        page.wait_for_function("!document.querySelector('#instruction').disabled")
        page.locator('#instruction').fill('ok reserved')
        with page.expect_response(f'**/api/tasks/{task_id}/scheduled') as response:
            page.locator('#schedule-btn').click()
        assert response.value.ok, response.value.text()
        for _ in range(150):
            current = page.request.get(url+'/api/tasks/'+task_id).json()
            usage = page.request.get(url+f'/api/tasks/{task_id}/usage').json()
            if current['status']=='completed' and len(usage['turns'])==3: break
            page.wait_for_timeout(100)
        assert len(usage['turns']) == 3 and current['codex_thread_id'] == initial['codex_thread_id']
        page.goto(url)
        page.wait_for_function("document.querySelector('#claude-limits').textContent.includes('65% left')")
        assert page.locator('#claude-limits .bar.ok').count() == 1
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        if width < 769:
            page.locator('[data-mobile-tab="settings"]').click()
        with page.expect_response('**/api/providers/settings') as response:
            page.locator('#default-provider').select_option('claude')
        assert response.value.ok

        page.locator('#new-task-btn').click()
        page.locator('#new-task-dialog').wait_for()
        assert page.locator('#provider-select').input_value() == 'claude'
        page.goto(url+'/autopilot')
        page.wait_for_function("document.querySelector('#ap-provider').value === 'claude'")
        assert 'Sonnet' in page.locator('#ap-model').text_content()
        assert not errors
        browser.close()
