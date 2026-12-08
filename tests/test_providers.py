import asyncio
import json
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.claude_runner import ClaudeRunner, ClaudeUnavailable
from app.main import create_app
from conftest import FakeAppServer, FakeRunner


class FakeClaude(ClaudeRunner):
    def build_command(self, task, resume_thread=None):
        return [sys.executable, str(Path(__file__).with_name('fake_claude.py'))] + (['--resume', resume_thread] if resume_thread else [])


async def done(m, task_id):
    for _ in range(400):
        task = m.get(task_id)
        if task['status'] not in ('queued','starting','running','retry_wait') and task_id not in m._jobs:
            return task
        await asyncio.sleep(.02)
    raise AssertionError(m.get(task_id)['status_detail'])


def test_claude_new_continue_scheduled_retry_and_restart(make_manager, git_repo):
    async def run():
        m = make_manager(backend='app-server', retry_backoff_seconds=(.01,))
        m.claude_runner = FakeClaude()
        t = await m.create_task(repository=str(git_repo), prompt='ok', provider='claude', extra_usage_disabled_confirmed=True)
        t = await done(m, t['id']); session = t['codex_thread_id']; worktree = t['worktree']
        assert t['task_outcome'] == 'success' and t['model'] == 'claude-sonnet-fixture'
        await m.send_instruction(t['id'], 'ok again'); await done(m, t['id'])
        scheduled = await m.schedule_instruction(t['id'], 'ok scheduled')
        for _ in range(100):
            m.tick(); await asyncio.sleep(.02)
            if m.db.get_scheduled(scheduled['id'])['status'] == 'completed': break
        await done(m, t['id'])
        assert len(m.db.list_turns(t['id'])) == 3
        assert [r['input_tokens'] for r in m.db.list_turns(t['id'])] == [300]*3
        await m.send_instruction(t['id'], 'crash-once')
        for _ in range(100):
            m.tick(); await asyncio.sleep(.03)
            if m.get(t['id'])['status'] == 'completed' and t['id'] not in m._jobs: break
        t = await done(m, t['id'])
        assert t['codex_thread_id'] == session and t['worktree'] == worktree and t['retry_count'] == 1
        await m.shutdown()
        replacement = make_manager(backend='app-server'); replacement.claude_runner = FakeClaude()
        replacement.set_default_provider('codex')
        await replacement.send_instruction(t['id'], 'after restart')
        t = await done(replacement, t['id'])
        assert t['provider'] == 'claude' and t['codex_thread_id'] == session
        assert replacement.present_task(t)['context']['window'] == 200000
        await replacement.shutdown()
    asyncio.run(run())


@pytest.mark.parametrize('prompt,outcome', [('quota','waiting-for-quota'), ('missing-result','failed'), ('bad-session','failed'), ('blocked','completed')])
def test_claude_semantic_failures_never_release_dependents(make_manager, git_repo, prompt, outcome):
    async def run():
        m = make_manager(backend='app-server'); m.claude_runner = FakeClaude()
        t = await m.create_task(repository=str(git_repo), prompt=prompt, provider='claude', extra_usage_disabled_confirmed=True)
        child = await m.create_task(repository=str(git_repo), prompt='child', depends_on=[t['id']])
        t = await done(m, t['id'])
        assert t['status'] == outcome and t['retry_count'] == 0
        assert t['task_outcome'] != 'success'
        assert m.get(child['id'])['status'] in ('waiting_dependencies','blocked')
        await m.shutdown()
    asyncio.run(run())


def test_parallel_claude_and_codex_and_serial_schedules(make_manager, git_repo):
    async def run():
        m = make_manager(backend='app-server'); m.claude_runner = FakeClaude()
        args = dict(repository=str(git_repo), provider='claude', extra_usage_disabled_confirmed=True)
        tasks = await asyncio.gather(m.create_task(prompt='slow one', **args), m.create_task(prompt='ok two', **args),
                                     m.create_task(repository=str(git_repo), prompt='ok'))
        a = await m.schedule_instruction(tasks[0]['id'], 'scheduled a')
        b = await m.schedule_instruction(tasks[0]['id'], 'scheduled b')
        for _ in range(160):
            m.tick(); m.tick(); await asyncio.sleep(.03)
            if m.db.get_scheduled(b['id'])['status'] == 'completed' and tasks[0]['id'] not in m._jobs: break
        for task in tasks: assert (await done(m, task['id']))['task_outcome'] == 'success'
        assert len(m.db.list_turns(tasks[0]['id'])) == 3
        assert m.db.get_scheduled(a['id'])['status'] == 'completed'
        assert len(m.claude_usage.snapshot['windows']) == 1
        await m.shutdown()
    asyncio.run(run())


def test_provider_api_defaults_validation_limits_and_models(settings, git_repo):
    settings.backend = 'app-server'
    app = create_app(settings, FakeRunner(), FakeAppServer('fake', True))
    app.state.manager.claude_runner = FakeClaude()
    with TestClient(app) as client:
        assert client.get('/api/providers/settings').json()['default_provider'] == 'codex'
        assert client.put('/api/providers/settings', json=dict(default_provider='claude')).status_code == 200
        body = dict(repository=str(git_repo), prompt='ok', extra_usage_disabled_confirmed=True)
        t = client.post('/api/tasks', json=body).json()
        assert t['provider'] == 'claude'
        for _ in range(100):
            t = client.get('/api/tasks/'+t['id']).json()
            if t['status'] == 'completed': break
            time.sleep(.03)
        assert t['task_outcome'] == 'success'
        for _ in range(3):
            values = client.get('/api/providers/limits').json()
            assert values['claude']['windows'][0]['remaining_percent'] == 65
            assert values['codex']['available']
        assert [m['slug'] for m in client.get('/api/options').json()['providers']['claude']['models']] == ['opus','sonnet','haiku']
        assert client.post('/api/tasks', json={**body, 'provider':'bad'}).status_code == 422
        assert client.post('/api/tasks', json={**body, 'extra_usage_disabled_confirmed':False}).status_code == 400


@pytest.mark.parametrize("missing", [False, True])
def test_probe_failures_cached_without_model_requests(monkeypatch, missing):
    async def run():
        runner = ClaudeRunner(); calls=[]
        async def capture(*args):
            calls.append(args)
            if missing: raise FileNotFoundError()
            if args == ('--version',): return '2.1.185'
            if args == ('--help',): return '--safe-mode --strict-mcp-config --json-schema --resume --setting-sources'
            return '{"loggedIn":false}'
        monkeypatch.setattr(runner, '_capture', capture)
        assert (await runner.metadata())['state'] == 'unavailable'
        assert (await runner.metadata())['state'] == 'unavailable' and len(calls) == (1 if missing else 3)
        assert all('--print' not in args for args in calls)
        monkeypatch.setenv('ANTHROPIC_API_KEY','must-never-be-used')
        with pytest.raises(ClaudeUnavailable): await runner.require_ready(dict(extra_usage_disabled_confirmed=True))
    asyncio.run(run())


def test_runner_uses_safe_settings_resume_images(db, tmp_path):
    runner = ClaudeRunner()
    task = dict(model='opus', sandbox='workspace-write', auto_approval=1, network_access=0, allow_subagents=0)
    command = runner.build_command(task, 'same-session')
    assert command[command.index('--resume')+1] == 'same-session'
    settings = json.loads(command[command.index('--settings')+1])
    assert settings['sandbox']['enabled'] and settings['sandbox']['failIfUnavailable']
    assert not settings['sandbox']['allowUnsandboxedCommands']
    assert '--dangerously-skip-permissions' not in command and '--fallback-model' not in command
    from app.attachments import AttachmentStore
    from test_attachments import image_bytes
    store = AttachmentStore(tmp_path / 'attachments', db)
    image = store.save(image_bytes(), 'demo.png')
    data = json.loads(runner.input('日本語', [image['id']], store))
    assert data['message']['content'][1]['source']['media_type'] == 'image/png'
    assert data['message']['content'][0]['text'] == '日本語'



def test_provider_migration_preserves_legacy_sessions_and_is_repeatable(tmp_path):
    from app.database import Database
    from test_database import new_task
    path = tmp_path / 'legacy.db'
    db = Database(path)
    new_task(db, codex_thread_id='existing-codex-session')
    db.close()
    # Reproduce the previous schema, retaining real legacy task/session rows.
    import sqlite3
    with sqlite3.connect(path) as connection:
        connection.execute('ALTER TABLE tasks DROP COLUMN provider')
        connection.execute('ALTER TABLE tasks DROP COLUMN extra_usage_disabled_confirmed')
    for _ in range(2):
        db = Database(path)
        task = db.get_task('t1')
        assert task['provider'] == 'codex' and task['codex_thread_id'] == 'existing-codex-session'
        assert not task['extra_usage_disabled_confirmed']
        db.close()


@pytest.mark.parametrize('auth', ['[]', '{"loggedIn":true,"authMethod":"apiKey","apiProvider":"firstParty"}'])
def test_invalid_or_api_key_auth_never_starts_a_turn(monkeypatch, auth):
    async def run():
        runner = ClaudeRunner()
        async def capture(*args):
            if args == ('--version',): return '2.1.185'
            if args == ('--help',): return '--safe-mode --strict-mcp-config --json-schema --resume --setting-sources'
            return auth
        monkeypatch.setattr(runner, '_capture', capture)
        assert (await runner.metadata())['state'] == 'unavailable'
        with pytest.raises(ClaudeUnavailable): await runner.require_ready(dict(extra_usage_disabled_confirmed=True))
    asyncio.run(run())
