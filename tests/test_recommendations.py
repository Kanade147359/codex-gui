import asyncio
from datetime import datetime, timezone

import pytest

from app.catalog import ModelCatalog
from app.recommendations import report
from app.task_manager import RETRY_TRIGGERS
from test_database import new_task

NOW = datetime(2026, 10, 15, tzinfo=timezone.utc)
AT = "2026-10-14T12:00:00Z"
END = "2026-10-14T12:00:07Z"


def model(slug):
    return dict(slug=slug, name=slug.upper(), efforts=["low", "medium", "high"],
                default_effort="medium", service_tiers=[])


CATALOG = dict(models=[model("alpha"), model("beta")])


def sample(db, key, slug="alpha", effort="low", prompt=None, outcome="success",
           costs=(100,), reasoning=3, at=END, **fields):
    prompt = prompt or f"Fix dialog {key[1:]}"
    new_task(db, key, message=dict(prompt=prompt, kind="initial"), status="completed", task_outcome=outcome, model=slug, reasoning_effort=effort,
             evidence_result="PASS", prompt=prompt,
             completion_checked_at=at, **fields)
    for n, cost in enumerate(costs, 1):
        db.start_attempt(task_id=key, trigger_kind="initial" if n == 1 else "auto_retry",
                         started_at=AT, finished_at=END, reasoning_effort=effort, result="completed")
        if cost is not None:
            db.add_turn(task_id=key, turn=n, session=1, thread_id=key, created_at=END, model=slug,
                        reasoning_effort=effort, input_tokens=cost, cached_input_tokens=cost//2,
                        output_tokens=10, reasoning_output_tokens=reasoning, total_json='{"input_tokens":99999}')


def compare(db):
    return report(db, CATALOG, RETRY_TRIGGERS, NOW)


def test_whole_tasks_and_attempts_are_counted_once(db):
    sample(db, "a", costs=(100, 200))
    sample(db, "b", outcome="blocked", costs=(50,))
    sample(db, "c", effort="high", reasoning=None)
    sample(db, "d", manual_override=1)
    sample(db, "e", at="2026-01-01T00:00:00Z")
    sample(db, "f", outcome_source="legacy")
    sample(db, "g", completion_pending=1)
    sample(db, "h", slug="retired")
    sample(db, "i", effort="default")
    sample(db, "j", costs=(10, 20))
    db.update_attempt(db.list_attempts("j")[0]["id"], reasoning_effort="high")
    result = compare(db)
    assert result["dashboard"] == "fix / small"
    stats = {r["effort"]: r for r in result["profiles"]["fix / small"]["stats"]}
    assert stats["low"] == dict(model="alpha", effort="low", samples=2, passed=1, gate_pass_rate=0.5,
                                measured=2, input_tokens=350, cached_input_tokens=175, output_tokens=30,
                                reasoning_output_tokens=9, total_tokens=380, completion_tokens=320,
                                tokens_per_pass=380, retries=1, seconds=21)
    assert stats["high"]["reasoning_output_tokens"] is None
    assert stats["high"]["total_tokens"] == 110
    assert db.get_task("b")["task_outcome"] == "blocked"


def test_match_type_and_size_then_protect_quality(db):
    for i in range(5):
        sample(db, f"a{i}", costs=(400,))
        sample(db, f"b{i}", "beta", "medium", costs=(120, 120))
        sample(db, f"c{i}", "beta", "low", costs=(10,), outcome="success" if i else "needs_review")
        sample(db, f"d{i}", "beta", "low", prompt="ドキュメントの更新", costs=(1,))
        sample(db, f"e{i}", "beta", "low", prompt="バグ" + "x"*1000, costs=(1,))
    results = compare(db)["profiles"]
    assert set(results) == {"fix / small", "docs / small", "fix / large"}
    pick = results["fix / small"]
    assert (pick["source"], pick["model"], pick["effort"], pick["confidence"]) == ("history", "beta", "medium", "medium")
    assert pick["samples"] == 5 and "260" in pick["reason"]
    assert results["fix / large"]["source"] == "deferred" and not results["fix / large"]["effort"]


def test_missing_usage_is_unknown_and_cannot_win(db):
    for i in range(5):
        sample(db, f"a{i}")
        sample(db, f"b{i}", "beta", costs=(None, 1))
    pick = compare(db)["profiles"]["fix / small"]
    other = next(s for s in pick["stats"] if s["model"] == "beta")
    assert other["samples"] == other["retries"] == 5 and other["measured"] == 0
    assert other["tokens_per_pass"] is other["total_tokens"] is other["input_tokens"] is None
    assert pick["source"] == "deferred" and not pick["model"]


def test_empty_and_sparse_history_defers(db):
    result = compare(db)
    assert result["profiles"] == {} and not result["fallback"][""]["effort"]
    assert not result["fallback"]["small"]["model"]
    assert report(db, {"models": []}, RETRY_TRIGGERS, NOW)["fallback"][""]["source"] == "deferred"
    sample(db, "a")
    sample(db, "b", "beta", costs=(1,))
    assert compare(db)["profiles"]["fix / small"]["source"] == "deferred"


def test_catalog_refresh_detects_new_candidate_and_reranks(db, monkeypatch):
    for i in range(5):
        sample(db, f"a{i}")
        sample(db, f"b{i}", "beta", costs=(20,))
    catalog = ModelCatalog("fake")
    snapshots = iter([{"models": [model("alpha")]}, CATALOG.copy(), {"models": [model("alpha")]}])

    async def load():
        return next(snapshots)

    monkeypatch.setattr(catalog, "_load", load)

    async def check():
        first = await catalog.get()
        assert not first["new_models"] and await catalog.get() is first
        assert report(db, first, RETRY_TRIGGERS, NOW)["profiles"]["fix / small"]["source"] == "deferred"
        catalog._fetched_at -= 601
        updated = report(db, await catalog.get(), RETRY_TRIGGERS, NOW)
        assert updated["new_models"] == ["beta"]
        assert updated["profiles"]["fix / small"]["model"] == "beta"
        catalog._fetched_at -= 601
        assert report(db, await catalog.get(), RETRY_TRIGGERS, NOW)["profiles"]["fix / small"]["source"] == "deferred"

    asyncio.run(check())


def test_server_reported_effort_is_usage_metadata_only(git_repo, make_manager, fake_codex_state, monkeypatch):
    from test_app_server import calls, create, finished

    manager = make_manager(backend="app-server")

    async def scenario():
        server = await manager.client()
        original = server.request

        async def with_effort(method, *args, **kwargs):
            result = await original(method, *args, **kwargs)
            if method in ("thread/start", "thread/resume"):
                result["reasoningEffort"] = "medium"
            return result

        monkeypatch.setattr(server, "request", with_effort)
        task = await create(manager, git_repo, model="alpha")
        await finished(manager, task["id"])
        await manager.send_instruction(task["id"], "more")
        done = await finished(manager, task["id"])
        assert done["reasoning_effort"] == "default"
        assert [t["reasoning_effort"] for t in manager.db.list_turns(task["id"])] == ["medium", "medium"]
        explicit = await create(manager, git_repo, model="beta", reasoning_effort="high")
        await finished(manager, explicit["id"])
        assert manager.db.list_turns(explicit["id"])[0]["reasoning_effort"] == "high"
        stats = report(manager.db, CATALOG, RETRY_TRIGGERS)["profiles"]["other / small"]["stats"]
        assert {(s["model"], s["effort"], s["measured"]) for s in stats} == {("alpha", "medium", 1), ("beta", "high", 1)}
        await manager.shutdown()

    asyncio.run(scenario())
    assert [r["params"].get("effort") for r in calls(fake_codex_state, "turn/start")] == [None, None, "high"]


def test_relative_gate_threshold_and_high_confidence(db):
    for i in range(20):
        sample(db, f"a{i}", costs=(100,))
        sample(db, f"b{i}", "beta", "medium", costs=(10,), outcome="blocked" if i < 2 else "success")
        sample(db, f"c{i}", "alpha", "high", costs=(50,), outcome="incomplete" if i == 0 else "success")
    rec = compare(db)["profiles"]["fix / small"]
    assert (rec["model"], rec["effort"], rec["confidence"]) == ("alpha", "high", "high")


def test_concurrent_refresh_shares_one_new_model_snapshot(monkeypatch):
    catalog = ModelCatalog("fake")
    loads = []

    async def load():
        loads.append(True)
        await asyncio.sleep(0)
        return {"models": CATALOG["models"][:len(loads)]}

    monkeypatch.setattr(catalog, "_load", load)

    async def scenario():
        await catalog.get()
        catalog._fetched_at -= 601
        snapshots = await asyncio.gather(*(catalog.get() for _ in range(5)))
        assert len(loads) == 2
        assert all(s["new_models"] == ["beta"] for s in snapshots)

    asyncio.run(scenario())

@pytest.mark.parametrize("difference", [
    "same", "spaces", "unbalanced", "different", "repository", "revision", "tier", "contract",
    "failed", "interrupted", "stopped", "no_pass", "tools", "subdir",
])
def test_unmatched_history_defers_without_exposing_prompt(db, difference):
    for i in range(20):
        text = f"Fix private dialog {i}"
        if difference == "same":
            text = "Fix private dialog"
        elif difference == "spaces":
            text = "Fix" + " " * (i + 1) + "private dialog"
        outcome = "blocked" if difference == "no_pass" else "success"
        sample(db, f"a{i}", prompt=text, outcome=outcome)
        other = f"Fix private panel {i}" if difference == "different" else text
        sample(db, f"b{i}", "beta", prompt=other, costs=(1,), outcome=outcome)
    if difference == "unbalanced":
        sample(db, "extra", prompt="Fix private dialog 1")
    if difference in ("failed", "interrupted", "stopped"):
        sample(db, "extra", "beta", prompt="Fix private dialog 1")
        db._execute("UPDATE tasks SET status=? WHERE id='extra'", (difference,))
    for field, key in (("repository", "repository"), ("revision", "base_sha"), ("tier", "service_tier"),
                       ("contract", "completion_contract"), ("tools", "tool_profile"), ("subdir", "cwd_subdir")):
        if difference == field:
            db._execute(f"UPDATE tasks SET {key}=? WHERE id='a0'", ("priority" if field == "tier" else "other",))
    result = compare(db)
    pick = result["profiles"]["fix / small"]
    assert pick["source"] == "deferred" and not pick["model"] and not pick["effort"]
    assert "private" not in str(result)


@pytest.mark.parametrize("difference", [
    "steer", "instruction", "scheduled_instruction", "new_session", "attachments", "missing_initial",
    "tool_profile_config", "network_access", "model_verbosity", "actual_profile", "actual_verbosity",
    "unknown_effort", "unknown_model", "same_followup",
])
def test_incomparable_inputs_or_unknown_execution_defer(db, difference):
    for i in range(5):
        sample(db, f"a{i}")
        sample(db, f"b{i}", "beta", costs=(1,))
    assert compare(db)["profiles"]["fix / small"]["source"] == "history"
    if difference in ("steer", "instruction", "scheduled_instruction", "new_session"):
        db.add_message("a0", "private followup", kind=difference)
    elif difference == "same_followup":
        for tid in ("a0", "b0"):
            db.add_message(tid, "private followup")
    elif difference == "attachments":
        db._execute("UPDATE task_messages SET attachment_ids=? WHERE task_id='a0'", ('["private"]',))
    elif difference == "missing_initial":
        db._execute("DELETE FROM task_messages WHERE task_id='a0'")
    elif difference in ("unknown_effort", "unknown_model"):
        sample(db, "extra", "beta" if difference == "unknown_effort" else "",
               effort="default", costs=(None,), outcome="blocked")
    elif difference.startswith("actual_"):
        column = "tool_profile" if difference == "actual_profile" else "verbosity"
        db._execute(f"UPDATE turns SET {column}=? WHERE task_id='a0'", ("private",))
    else:
        db.update_task("a0", **{difference: 1 if difference == "network_access" else "private"})
    result = compare(db)
    assert result["profiles"]["fix / small"]["source"] == "deferred"
    assert "private" not in str(result)


def test_claude_turns_do_not_enter_codex_history(db):
    for i in range(5):
        sample(db, f"a{i}")
        sample(db, f"b{i}", "beta", costs=(1,))
    assert compare(db)["profiles"]["fix / small"]["source"] == "history"
    db._execute("UPDATE turns SET provider='claude' WHERE task_id='a0'")
    db.update_task("b1", provider="claude")
    result = compare(db)["profiles"]["fix / small"]
    assert result["source"] == "deferred" and result["tasks"] == 8
