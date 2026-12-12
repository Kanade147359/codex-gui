"""Optional browser E2E: temporary GUI/DB/repo, fixture CLIs, one Start and no approvals."""

import json
import os
import time
from pathlib import Path

import pytest

from test_ui_attachments_browser import gui_url  # noqa: F401
from autopilot_helpers import install, plan

pytestmark = pytest.mark.skipif(os.environ.get("CODEX_GUI_BROWSER") != "1", reason="opt-in isolated Chromium check")


def test_fixture_workflow_ui_candidates_fallback_findings_and_task_details(gui_url, git_repo, tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    url, app = gui_url
    install(app.state.manager)
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CODEX_GUI_CHROMIUM") or None)
        page = browser.new_page(viewport=dict(width=390, height=844))
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(url + "/autopilot")
        page.locator("#ap-manifest").fill(json.dumps(plan(git_repo, ("A", "B", "C"))))
        page.locator("#ap-preview").click()
        page.wait_for_function("!document.querySelector('#ap-start').disabled")
        page.locator("#ap-opt-in").check()
        page.locator("#ap-start").click()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            listing = page.request.get(url + "/api/autopilot/workflows").json()["workflows"]
            if listing and listing[0]["state"] == "completed":
                break
            time.sleep(0.05)
        else:
            raise AssertionError("browser fixture workflow did not complete")
        page.wait_for_function("document.querySelector('#ap-graph').textContent.includes('accepted')")
        # Historical provider evidence is deliberately folded behind the readable workflow summary.
        page.locator("#ap-graph details").evaluate_all("elements => elements.forEach(element => element.open = true)")
        graph = page.locator("#ap-graph").inner_text()
        assert "A-value" in graph and "confirmed Claude included quota" in graph and "codex" in graph
        assert not errors
        assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")
        page.screenshot(path=str(tmp_path / "autopilot-mobile.png"), full_page=True)
        page.get_by_role("link", name="Task詳細", exact=True).first.click()
        page.wait_for_function("!document.querySelector('#ap-task-review').hidden")
        assert "AI review accepted" in page.locator("#ap-task-review").inner_text()
        assert not errors
        browser.close()


def test_markdown_upload_ui_to_planning_parallel_fix_and_integration(gui_url, git_repo, tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    url, app = gui_url
    install(app.state.manager)
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CODEX_GUI_CHROMIUM") or None)
        page = browser.new_page(viewport=dict(width=390, height=844))
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(url + "/autopilot")
        fixture = Path(__file__).parent / "fixtures/autopilot-documents"
        page.locator("#ap-files").set_input_files([str(path) for path in sorted(fixture.glob("*.md"))])
        page.locator("#ap-import").click()
        page.wait_for_function("!document.querySelector('#ap-convert').disabled")
        assert page.get_by_label("COMMON.md", exact=True).input_value().startswith("# Shared")
        assert page.request.get(url + "/api/tasks").json()["tasks"] == []
        page.locator("#ap-repository").fill(str(git_repo))
        page.locator("#ap-import-commit").check()
        page.get_by_text("役割ごとのProvider・モデル", exact=True).click()
        page.locator("#ap-provider-fallback").check()
        page.locator("#ap-convert").click()
        page.wait_for_function("!document.querySelector('#ap-start').disabled")
        page.locator("#ap-opt-in").check()
        page.locator("#ap-start").click()
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            workflows = page.request.get(url + "/api/autopilot/workflows").json()["workflows"]
            if workflows and workflows[0]["state"] == "completed":
                break
            time.sleep(0.05)
        else:
            state = page.request.get(url + "/api/autopilot/workflows/" + workflows[0]["id"]).json()
            raise AssertionError([(n["name"], n["state"], n["reason"]) for n in state["nodes"]])
        page.wait_for_function("document.querySelector('#ap-graph').textContent.includes('COMMON-required')")
        page.locator("#ap-graph details").evaluate_all("elements => elements.forEach(element => element.open = true)")
        assert "計画revision: applied" in page.locator("#ap-graph").inner_text()
        assert not errors
        assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")
        page.screenshot(path=str(tmp_path / "autopilot-markdown-mobile.png"), full_page=True)
        browser.close()


def test_goal_replanning_ui_owner_decision_graph_and_review(gui_url, git_repo, tmp_path):
    from test_autopilot_goals import workflow, install_goal
    playwright = pytest.importorskip("playwright.sync_api")
    url, app = gui_url
    install_goal(app.state.manager)
    raw = workflow(git_repo, "propose_only")
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CODEX_GUI_CHROMIUM") or None)
        page = browser.new_page(viewport=dict(width=390, height=844))
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(url + "/autopilot")
        page.locator("#ap-manifest").fill(json.dumps(raw))
        page.locator("#ap-preview").click()
        page.wait_for_function("!document.querySelector('#ap-start').disabled")
        page.locator("#ap-opt-in").check()
        page.locator("#ap-start").click()
        page.get_by_role("button", name="Owner approve new tasks", exact=True).wait_for(timeout=40000)
        page.locator("#ap-graph details").evaluate_all("elements => elements.forEach(element => element.open = true)")
        graph = page.locator("#ap-graph").inner_text()
        assert "Goal Alignment" in graph and "TASK_ASSUMPTION_FALSE" in graph and "G-adapter" in graph
        assert "R_adapter" in graph and "graph_before" in graph and "graph_after" in graph
        assert "propose_only" in graph and "remaining_nodes" in graph
        page.get_by_label("graph revision owner rationale").fill("Reviewed exact fixed input and replacement DAG")
        page.get_by_role("button", name="Owner approve new tasks", exact=True).click()
        page.wait_for_function("document.querySelector('#ap-workflows').textContent.includes('completed')", timeout=40000)
        assert not errors
        assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")
        page.screenshot(path=str(tmp_path / "autopilot-goal-replanning-mobile.png"), full_page=True)
        browser.close()


def test_frozen_draft_stays_open_for_inspection_without_start(gui_url, git_repo):
    playwright = pytest.importorskip("playwright.sync_api")
    url, app = gui_url
    assert not app.state.settings.autopilot_new_starts
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport=dict(width=390, height=844))
        manifest = plan(git_repo)
        page.goto(url + "/autopilot")
        page.locator("#ap-manifest").fill(json.dumps(manifest))
        page.locator("#ap-preview").click()
        page.locator("#ap-preview-summary h3").wait_for()
        assert page.locator("#ap-start").is_disabled()
        preview = page.request.post(url + "/api/autopilot/dry-run", data=dict(manifest=manifest)).json()
        draft = page.request.post(url + "/api/autopilot/workflows", data=dict(
            manifest=manifest, expected_digest=preview["input_digest"], opt_in=True, start=False))
        assert draft.ok, draft.text()
        page.reload()
        start = page.locator('#ap-workflows [data-action="start"]')
        assert start.is_disabled()
        page.locator('#ap-workflows h3 a').click()
        assert page.locator('#ap-workflow-controls [data-action="start"]').is_disabled()
        assert page.locator('#ap-workflow-controls [data-action="reconcile"]').is_enabled()
        assert page.request.get(url + "/api/tasks").json()["tasks"] == []
        browser.close()
