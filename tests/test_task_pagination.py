"""SQL-bounded dashboard reads must not change execution/dependency APIs."""
import pytest
from fastapi.testclient import TestClient

from app.database import Database
from app.main import create_app
from conftest import FakeRunner


def seed_tasks(db, count=73):
    for i in range(count):
        db.create_task(id=f"task-{i:03d}", name=f"Task {i:03d}", repository=f"/fixture/repo-{i % 2}",
                       worktree=f"/fixture/wt/{i}", branch=f"task/{i}", base_ref="main", base_sha="abc",
                       prompt="detail-only prompt", status="failed" if i % 3 == 0 else "completed",
                       task_outcome="success", created_at="2026-01-01T00:00:00Z")


@pytest.mark.parametrize("size", [10, 30, 50])
def test_pages_global_filters_sort_and_totals(db, size):
    seed_tasks(db)
    first = db.task_page(page_size=size)
    assert first["total"] == 73 and first["total_pages"] == (73 + size - 1) // size
    assert first["counts"] == {"failed": 25, "completed": 48}
    assert first["repositories"] == ["/fixture/repo-0", "/fixture/repo-1"]
    ids = []
    for page in range(1, first["total_pages"] + 1):
        result = db.task_page(page=page, page_size=size)
        assert len(result["tasks"]) <= size
        ids.extend(t["id"] for t in result["tasks"])
    assert ids == [f"task-{i:03d}" for i in reversed(range(73))]
    assert db.task_page(q="Task 001")["tasks"][0]["id"] == "task-001"  # outside first page
    result = db.task_page(repository="/fixture/repo-0", status="failed", sort="name_asc")
    assert result["total"] == 13 and result["counts"] == {"failed": 13}
    assert [t["id"] for t in result["tasks"]] == [f"task-{i:03d}" for i in range(0, 60, 6)]
    assert db.task_page(sort="created_asc")["tasks"][0]["id"] == "task-000"
    assert db.task_page(sort="name_desc")["tasks"][0]["id"] == "task-072"
    assert db.task_page(sort="status")["tasks"][0]["status"] == "completed"
    assert db.task_page(q="%_")["total"] == 0  # LIKE metacharacters are literal
    assert db.task_page(q="' OR 1=1 --")["total"] == 0


def test_empty_deletion_addition_and_restart(db, settings):
    empty = db.task_page(page=999)
    assert (empty["page"], empty["total_pages"], empty["total"], empty["tasks"]) == (1, 1, 0, [])
    seed_tasks(db, 11)
    assert len(db.task_page(page=2)["tasks"]) == 1
    db._execute("DELETE FROM tasks WHERE id = 'task-000'")
    assert db.task_page(page=2)["page"] == 1
    db.create_task(id="new", name="new", repository="/fixture/repo-0", worktree="/fixture/new", branch="new",
                   base_ref="main", base_sha="abc", prompt="new", status="completed", created_at="2027")
    result = db.task_page(page=2)
    assert result["page"] == 2 and result["total"] == 11
    # Opening existing databases repeatedly preserves data and applies indexes idempotently.
    reopened = Database(settings.db_path)
    try:
        assert reopened.task_page(page=2)["tasks"] == result["tasks"]
    finally:
        reopened.close()


def test_page_count_and_rows_share_snapshot_with_concurrent_writer(db, settings):
    seed_tasks(db, 11)
    writer = Database(settings.db_path)
    changed = False

    def trace(sql):
        nonlocal changed
        if sql.startswith("SELECT id, name") and not changed:
            changed = True
            writer._execute("DELETE FROM tasks WHERE id = 'task-000'")

    db._conn.set_trace_callback(trace)
    try:
        result = db.task_page(page=2)
        assert changed and result["total"] == 11 and len(result["tasks"]) == 1
    finally:
        db._conn.set_trace_callback(None)
        writer.close()
    assert db.task_page(page=2)["total"] == 10


def test_scoped_enrichment_and_no_detail_or_all_task_reads(db, make_manager, monkeypatch):
    seed_tasks(db)
    m = make_manager()
    db.add_dependencies("task-072", ["task-000"])
    db.update_task("task-000", task_outcome="needs_input")
    db.add_turn(task_id="task-072", turn=1, session=1, thread_id="thread", created_at="now",
                input_tokens=100, cached_input_tokens=75, output_tokens=5, total_json="{}", kind="turn", model="fixture-model")
    sid = db.create_scheduled(task_id="task-072", prompt="detail-only scheduled prompt", service_tier="default")
    statements = []
    db._conn.set_trace_callback(statements.append)
    for name in ("list_tasks", "latest_turns", "dependency_map", "scheduled_counts", "list_messages", "list_turns"):
        monkeypatch.setattr(db, name, lambda *a, **k: pytest.fail("unbounded/detail read"))
    try:
        result = m.task_page_view()
    finally:
        db._conn.set_trace_callback(None)
    task = result["tasks"][0]
    assert task["deps_total"] == 1 and task["deps_done"] == 0
    assert task["dependencies"][0]["task_outcome"] == "needs_input"
    assert task["cache_hit_rate"] == 75 and task["effective_model"] == "fixture-model"
    assert task["scheduled_pending"] == 1 and sid
    for key in ("prompt", "last_prompt", "pending_turn", "completion_checks", "semantic_result", "messages", "scheduled_instructions"):
        assert key not in task
    assert any("LIMIT 10 OFFSET 0" in sql for sql in statements)
    assert not any("SELECT * FROM tasks" in sql for sql in statements)
    assert not any("task_messages" in sql for sql in statements)


def test_api_validation_legacy_compatibility_and_resume_filters(settings, monkeypatch):
    app = create_app(settings, FakeRunner())
    with TestClient(app) as client:
        db = app.state.manager.db
        seed_tasks(db)
        assert len(client.get("/api/tasks").json()["tasks"]) == 73
        for size in (10, 30, 50):
            data = client.get("/api/tasks/page", params={"page_size": size, "page": 2}).json()
            assert data["page"] == 2 and data["page_size"] == size
            assert len(data["tasks"]) == min(size, 73 - size)
        for query in ("page=0", "page_size=20", "status=invalid", "sort=invalid", "page_size=x", "q=" + "a" * 201):
            assert client.get("/api/tasks/page?" + query).status_code == 422
        assert client.get("/api/tasks/page?page=999999999999999999999").json()["page"] == 8
        for i in (0, 1, 2):
            db._execute("UPDATE tasks SET status = 'interrupted' WHERE id = ?", (f"task-{i:03d}",))
        seen = []

        async def resume(ids):
            seen.append(ids)
            return {"resumed": ids or [], "skipped": []}

        monkeypatch.setattr(app.state.manager, "resume_interrupted", resume)
        client.post("/api/tasks/resume-interrupted", json={"repository": "/fixture/repo-0", "q": "Task 002"})
        assert seen[-1] == ["task-002"]
        client.post("/api/tasks/resume-interrupted", json={"task_ids": ["task-001"], "repository": "/fixture/repo-0"})
        assert seen[-1] == ["task-001"]
        client.post("/api/tasks/resume-interrupted", json={})
        assert seen[-1] is None


def test_page_preserves_provider_without_loading_session_details(db, make_manager):
    seed_tasks(db, 2)
    db.update_task("task-001", provider="claude", model="selected", provider_session_id="private",
                   provider_usage='{"cost":1}', provider_subagents='[{"id":"child"}]')
    db.add_turn(task_id="task-001", turn=1, session=1, thread_id="previous", created_at="now",
                provider="codex", input_tokens=100, cached_input_tokens=75, output_tokens=5,
                total_json="{}", kind="turn", model="previous-model")
    first, second = make_manager().task_page_view()["tasks"]
    assert (first["provider"], first["backend"], second["provider"]) == ("claude", "claude-exec", "codex")
    assert first["effective_model"] == "selected" and first["cache_hit_rate"] is None
    for row in (first, second):
        assert not {"session_id", "provider_session_id", "provider_usage", "provider_options",
                    "provider_subagents", "capabilities"}.intersection(row)
