import asyncio

import pytest

from app.autopilot.policy import manifest
from app.autopilot.roles import reader_policy
from app.providers import session_id
from autopilot_helpers import drive, plan, register
from test_autopilot_execution_mentor import controlled_install  # noqa: F401
from test_providers import configure, fixture_calls


def test_heterogeneous_implementations_reviews_and_same_session_fix(git_repo, make_manager, controlled_install):
    m = configure(make_manager())
    ap = controlled_install(m)
    raw = plan(git_repo, ('A', 'C'))
    raw['nodes'][0].update(provider='claude', provider_options={'trusted_repository':True}, review_provider='codex')
    raw['nodes'][1].update(provider='codex', review_provider='claude')
    raw['policy'].update(allow_provider_fallback=False, roles={'reviewer': {'provider':'claude'}})
    async def scenario():
        identity = await register(ap, raw)
        await drive(m, lambda: ap.ledger.view(identity)['state'] == 'completed')
        view = ap.ledger.view(identity)
        a, c = sorted(view['nodes'], key=lambda n: n['name'])
        task = m.get(a['task_id'])
        assert task['provider'] == 'claude' and task['codex_thread_id'] is None
        assert a['fix_rounds'] == 1 and len(a['candidates']) == 2
        assert [r['provider'] for candidate in a['candidates'] for r in candidate['reviews']] == ['codex', 'codex']
        assert c['candidates'][0]['reviews'][0]['provider'] == 'claude'
        assert all(not review['payload'].get('fallback_reason') for node in (a, c) for candidate in node['candidates'] for review in candidate['reviews'])
        import json
        calls = [json.loads(s) for s in fixture_calls(task['worktree']).read_text().splitlines()]
        assert len(calls) == 2 and calls[0]['session'] == calls[1]['session'] and calls[1]['resume']
        assert m.get(c['task_id'])['worktree'] != task['worktree']
        await m.shutdown()
    asyncio.run(scenario())


def test_roles_manifest_and_unknown_capabilities(git_repo):
    raw = plan(git_repo)
    raw['policy']['roles'] = {
        'implementer':dict(provider='claude', model='sonnet', reasoning_effort='high', allow_subagents=True,
                           provider_options={'trusted_repository':True}),
        'reviewer':dict(provider='codex', model='review-model'),
        'mentor':dict(provider='claude', model='mentor-model'),
        'planner':dict(provider='claude', model='planner-model'),
    }
    result = manifest(raw)
    from app.autopilot.execution import task_fields
    fields = task_fields(result['nodes'][0], result, creation=True)
    assert fields['provider'] == 'claude' and fields['allow_subagents'] and fields['model'] == 'sonnet'
    assert reader_policy(result['policy'], 'reviewer', 'codex')['codex_model'] == 'review-model'
    assert reader_policy(result['policy'], 'planner', 'claude')['claude_model'] == 'planner-model'
    raw['policy']['roles']['reviewer']['allow_subagents'] = True
    with pytest.raises(ValueError, match='no tool/subagent'): manifest(raw)


def test_fallback_requires_explicit_authorization(git_repo, make_manager, controlled_install):
    from autopilot_helpers import FixtureProvider
    m = make_manager()
    ap = controlled_install(m, FixtureProvider('claude', {'quota':True}), FixtureProvider('codex'))
    raw = plan(git_repo)
    raw['policy']['allow_provider_fallback'] = False
    async def scenario():
        identity = await register(ap, raw)
        await drive(m, lambda: ap.ledger.view(identity)['nodes'][0]['state'] == 'waiting_provider')
        reviews = ap.ledger.rows('reviews')
        assert len(reviews) == 1 and reviews[0]['provider'] == 'claude'
        assert not ap.providers['codex'].calls
        await m.shutdown()
    asyncio.run(scenario())


def test_explicit_claude_queue_resume_is_same_session_idempotent_and_restart_safe(git_repo, make_manager, controlled_install):
    from app.task_manager import TaskManager
    from conftest import FakeRunner
    m = configure(make_manager())
    ap = controlled_install(m)
    raw = plan(git_repo, ('C',))
    raw['nodes'][0].update(provider='claude', provider_options={'trusted_repository':True}, prompt='quota-once')
    async def scenario():
        identity = await register(ap, raw)
        await drive(m, lambda: ap.ledger.get('nodes', identity + ':C')['state'] in
                    ('waiting_implementation_provider', 'probing_implementation'))
        await asyncio.sleep(.01)
        node = ap.ledger.get('nodes', identity + ':C')
        task = m.get(node['task_id'])
        assert task['status'] == 'waiting-for-quota' and m.providers.paused('claude')
        original_session = session_id(task)
        await m.shutdown()
        other = TaskManager(m.settings, m.db, FakeRunner())
        restarted = controlled_install(other)
        other.recover()
        try:
            for _ in range(5):
                other.tick()
                await asyncio.sleep(.01)
            assert other.get(task['id'])['status'] == 'waiting-for-quota'
            assert len(other.db.list_attempts(task['id'])) == 1
            # POST /api/providers/claude/resume-queue performs this explicit persisted action.
            other.providers.pause('claude', False)
            await drive(other, lambda: len(other.db.list_attempts(task['id'])) == 2 and
                        other.get(task['id'])['status'] == 'completed')
            done = other.get(task['id'])
            assert done['provider'] == 'claude' and session_id(done) == original_session
            assert done['worktree'] == task['worktree']
            row = restarted.ledger.get('nodes', node['id'])
            assert row['state'] not in ('waiting_implementation_provider', 'probing_implementation')
            assert not restarted._resume_quota_implementation(row, restarted.ledger.get('workflows', identity))
            for _ in range(5):
                other.tick()
                await asyncio.sleep(.01)
            assert len(other.db.list_attempts(task['id'])) == 2
            import json
            calls = [json.loads(line) for line in fixture_calls(task['worktree']).read_text().splitlines()]
            assert len(calls) == 2 and calls[-1]['resume'] and calls[-1]['session'] == original_session
        finally:
            await other.shutdown()
    asyncio.run(scenario())


def test_research_reports_use_both_providers(git_repo, make_manager, controlled_install):
    m = configure(make_manager())
    ap = controlled_install(m)
    raw = plan(git_repo, ('C', 'E'))
    raw['mode'] = 'research'
    raw['nodes'][0].update(provider='claude', provider_options={'trusted_repository':True}, review_provider='codex')
    raw['nodes'][1].update(provider='codex', review_provider='claude', depends_on=['C'])
    async def scenario():
        identity = await register(ap, raw)
        await drive(m, lambda: ap.ledger.view(identity)['state'] == 'completed')
        saved = ap.ledger.view(identity)
        assert saved['plan']['mode'] == 'research'
        assert all(n['spec']['kind'] == 'report' for n in saved['nodes'])
        assert {m.get(n['task_id'])['provider'] for n in saved['nodes']} == {'codex', 'claude'}
        await m.shutdown()
    asyncio.run(scenario())


def test_claude_implementation_uses_execution_auth_and_scrubs_unrelated_api_keys(git_repo, make_manager, controlled_install, monkeypatch, tmp_path):
    home = tmp_path / 'alternate-credential-store'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('OPENAI_API_KEY', 'unrelated-key-must-not-reach-claude')
    m = configure(make_manager())
    ap = controlled_install(m)
    async def forbidden_reader_probe(policy):
        raise AssertionError('Implementation must not use isolated reviewer credentials/environment')
    monkeypatch.setattr(ap.providers['claude'], 'probe_capabilities_and_auth', forbidden_reader_probe)
    raw = plan(git_repo, ('C',))
    raw['policy']['allow_provider_fallback'] = False
    raw['nodes'][0].update(provider='claude', provider_options={'trusted_repository':True}, review_provider='codex')
    async def scenario():
        try:
            identity = await register(ap, raw)
            await drive(m, lambda: ap.ledger.view(identity)['state'] == 'completed')
            node = ap.ledger.view(identity)['nodes'][0]
            task = m.get(node['task_id'])
            assert task['provider'] == 'claude' and node['state'] == 'accepted'
            assert node['candidates'][0]['reviews'][0]['provider'] == 'codex'
            import json
            calls = [json.loads(line) for line in fixture_calls(task['worktree']).read_text().splitlines()]
            assert calls and not any(call['api_env_present'] for call in calls)
            assert not (home / '.claude/.credentials.json').exists()
        finally:
            await m.shutdown()
    asyncio.run(scenario())


@pytest.mark.parametrize('kind,state', [('auth', 'blocked_auth'), ('billing_unknown', 'blocked_configuration')])
def test_claude_workflow_execution_preflight_stops_before_reservation(git_repo, make_manager, controlled_install, monkeypatch, kind, state):
    from app.providers import ProviderError
    m = configure(make_manager())
    ap = controlled_install(m)
    async def denied(task):
        raise ProviderError(kind, 'synthetic expired/unknown subscription route')
    monkeypatch.setattr(m.providers.get('claude'), 'preflight', denied)
    raw = plan(git_repo, ('C',))
    raw['nodes'][0].update(provider='claude', provider_options={'trusted_repository':True}, review_provider='codex')
    async def scenario():
        try:
            identity = await register(ap, raw)
            await drive(m, lambda: ap.ledger.get('nodes', identity + ':C')['state'] == state)
            assert ap.ledger.get('nodes', identity + ':C')['task_id'] is None
            assert not m.db.list_tasks() and not ap.ledger.rows('acceptances')
        finally:
            await m.shutdown()
    asyncio.run(scenario())


@pytest.mark.parametrize('phase', ['launch', 'execution'])
def test_claude_workflow_needs_its_own_billing_confirmation(git_repo, make_manager, controlled_install, phase):
    m = configure(make_manager())  # Global Provider confirmation alone is insufficient for this workflow.
    ap = controlled_install(m)
    raw = plan(git_repo, ('C',))
    raw['policy']['extra_usage_disabled_confirmed'] = False
    raw['nodes'][0].update(provider='claude', provider_options={'trusted_repository':True}, review_provider='codex')
    async def scenario():
        try:
            identity = await register(ap, raw)
            task = None
            if phase == 'execution':
                # A durable task reservation can survive a restart; recheck before any CLI launch.
                task = await m.create_task(repository=str(git_repo), prompt='fixture C', provider='claude',
                    provider_options={'trusted_repository':True}, _defer_dispatch=True)
                ap.ledger.transition(identity + ':C', 'pending', 'implementing', task_id=task['id'])
            await drive(m, lambda: ap.ledger.get('nodes', identity + ':C')['state'] == 'blocked_configuration')
            node = ap.ledger.get('nodes', identity + ':C')
            assert 'confirm extra usage' in node['reason']
            assert not ap.ledger.rows('acceptances')
            if task:
                assert m.get(task['id'])['status'] == 'failed'
                assert m.get(task['id'])['last_failure_kind'] == 'billing_confirmation'
                assert not fixture_calls(task['worktree']).exists()
            else:
                assert node['task_id'] is None and not m.db.list_tasks()
        finally:
            await m.shutdown()
    asyncio.run(scenario())


def test_claude_workflow_continuation_does_not_resume_other_tasks(git_repo, make_manager, controlled_install):
    from app.autopilot.workflow_controls import add_instruction, control_target
    from app.task_manager import TaskError, _Turn

    m = configure(make_manager())
    ap = controlled_install(m)
    raw = plan(git_repo, ("C",))
    raw["nodes"][0].update(provider="claude", provider_options={"trusted_repository": True}, review_provider="codex")

    async def scenario():
        try:
            identity = await register(ap, raw)
            await drive(m, lambda: ap.ledger.view(identity)["state"] == "completed")
            m.settings.autopilot_new_starts = False
            m.providers.pause("claude")
            node = ap.ledger.view(identity)["nodes"][0]
            tid = node["task_id"]
            thread = session_id(m.get(tid))
            for action in (m.send_instruction, m.start_new_session):
                with pytest.raises(TaskError, match="cannot restart"):
                    await action(tid, "continue")
                assert m.providers.paused("claude")
            assert thread and node["task"]["session_id"] == thread
            body = dict(owner_action=True, node_id="C", prompt="continue", request_key="claude-owner-turn",
                        expected_target=control_target(ap.ledger.get("workflows", identity)))
            with pytest.raises(TaskError, match="cannot restart"):
                await add_instruction(ap, identity, body)
            m.settings.autopilot_new_starts = True
            await add_instruction(ap, identity, body)
            assert m.providers.paused("claude")
            assert _Turn.from_json(m.get(tid)["pending_turn"]).resume_thread == thread
        finally:
            await m.shutdown()

    asyncio.run(scenario())


def test_reader_rejects_overage_before_success_and_persists_pause(make_manager):
    import json
    from app.autopilot.providers import ClaudeProvider, ProviderFailure, reader_slot

    m = make_manager()
    output = "\n".join(json.dumps(event) for event in (
        dict(type="rate_limit_event", rate_limit_info={"isUsingOverage": True}),
        dict(type="result", subtype="success", is_error=False, session_id="fixture", structured_output={}),
    ))

    async def scenario():
        try:
            with pytest.raises(ProviderFailure) as failure:
                async with reader_slot(m.providers, "claude"):
                    ClaudeProvider().consume_replan(output, "fixture")
            assert failure.value.kind == "billing_violation"
            assert m.providers.paused("claude") and not m.providers.paused("codex")
            with pytest.raises(ProviderFailure, match="paused"):
                async with reader_slot(m.providers, "claude"):
                    pytest.fail("paused provider must not run")
            with pytest.raises(ProviderFailure) as review:
                ClaudeProvider().consume_events(output, "fixture", {"payload": {}})
            assert review.value.kind == "billing_violation"
        finally:
            await m.shutdown()

    asyncio.run(scenario())


def test_explicit_review_override_keeps_mentor_and_model_independent():
    from app.autopilot.roles import review_provider

    roles = dict(reviewer=dict(provider="claude", model="claude-fixture"),
                 mentor=dict(provider="claude", model="mentor-fixture"))
    policy = dict(roles=roles, codex_model="codex-fixture")
    node = dict(review_provider="codex")
    assert review_provider(node, policy, "reviewer") == "codex"
    assert review_provider(node, policy, "mentor") == "claude"
    assert reader_policy(policy, "reviewer", "codex")["codex_model"] == "codex-fixture"


def test_paused_reader_waits_without_switching_provider(git_repo, make_manager, controlled_install):
    m = make_manager()
    ap = controlled_install(m)
    raw = plan(git_repo)
    raw["policy"]["allow_provider_fallback"] = True

    async def scenario():
        try:
            m.providers.pause("claude")
            identity = await register(ap, raw)
            await drive(m, lambda: ap.ledger.view(identity)["nodes"][0]["state"] == "waiting_provider")
            assert not ap.ledger.rows("reviews")
            m.providers.pause("claude", False)
            await drive(m, lambda: ap.ledger.view(identity)["state"] == "completed")
            assert [r["provider"] for r in ap.ledger.rows("reviews")] == ["claude"]
        finally:
            await m.shutdown()

    asyncio.run(scenario())
