"""Opt-in localhost-only Claude CLI smoke."""
import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import pytest
pytestmark = pytest.mark.skipif(os.environ.get('CODEX_GUI_CLAUDE_CLI_SMOKE') != '1', reason='opt-in local Claude CLI fixture')

def test_installed_headless_events_and_statusline(tmp_path):
    binary = shutil.which('claude')
    if not binary: pytest.skip('CLI missing')
    requests = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append(self.path)
            usage = dict(input_tokens=12, output_tokens=1, cache_creation_input_tokens=0, cache_read_input_tokens=0)
            response = dict(id='msg_fixture', type='message', role='assistant', model=body.get('model'),
                            content=[dict(type='text', text='local fixture')], stop_reason='end_turn', stop_sequence=None, usage=usage)
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream' if body.get('stream') else 'application/json')
            self.send_header('anthropic-ratelimit-unified-status', 'allowed')
            self.end_headers()
            if not body.get('stream'):
                self.wfile.write(json.dumps(response).encode()); return
            events = [('message_start', dict(type='message_start', message={**response, 'content': [], 'stop_reason':None, 'usage':{**usage,'output_tokens':0}})),
                      ('content_block_start', dict(type='content_block_start', index=0, content_block=dict(type='text', text=''))),
                      ('content_block_delta', dict(type='content_block_delta', index=0, delta=dict(type='text_delta', text='local fixture'))),
                      ('content_block_stop', dict(type='content_block_stop', index=0)),
                      ('message_delta', dict(type='message_delta', delta=dict(stop_reason='end_turn', stop_sequence=None), usage=dict(output_tokens=1))),
                      ('message_stop', dict(type='message_stop'))]
            for kind, payload in events:
                self.wfile.write(f'event: {kind}\ndata: {json.dumps(payload)}\n\n'.encode()); self.wfile.flush()
    server = ThreadingHTTPServer(('127.0.0.1',0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    config = tmp_path / 'config'; config.mkdir()
    sentinel = tmp_path / 'statusline-ran'
    (config / 'settings.json').write_text(json.dumps(dict(statusLine=dict(type='command', command=f'touch {sentinel}'))))
    env = {k:v for k,v in os.environ.items() if k in ('PATH','LANG')}
    env.update(HOME=str(tmp_path), CLAUDE_CONFIG_DIR=str(config), ANTHROPIC_API_KEY='local-fixture-only',
               ANTHROPIC_BASE_URL=f'http://127.0.0.1:{server.server_port}',
               CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1',
               DISABLE_AUTOUPDATER='1', HTTP_PROXY='', HTTPS_PROXY='', ALL_PROXY='', NO_PROXY='127.0.0.1,localhost')
    try:
        result = subprocess.run([binary,'--print','--verbose','--output-format','stream-json','--tools','',
                                 '--strict-mcp-config','--mcp-config','{"mcpServers":{}}','--permission-mode','dontAsk',
                                 '--model','sonnet'], input='local test only', text=True,
                                cwd=tmp_path, env=env, capture_output=True, timeout=45)
        from app.claude_runner import ClaudeRunner
        runner = ClaudeRunner(binary)
        command = runner.build_command(dict(model='sonnet', sandbox='workspace-write', auto_approval=True,
                                             network_access=False, allow_subagents=False))
        # The fixture returns plain text. Transport/sandbox validation does not need structured-output calls.
        schema_index = command.index('--json-schema'); del command[schema_index:schema_index+2]
        command += ['--tools', '']
        before = len(requests)
        sandbox_result = subprocess.run(command, input=runner.input('sandbox fixture', [], None), text=True,
                                        cwd=tmp_path, env=env, capture_output=True, timeout=45)
        sandbox_output = sandbox_result.stdout + sandbox_result.stderr
        if sandbox_result.returncode:
            assert 'sandbox' in sandbox_output.lower(), sandbox_output[-1000:]
            assert len(requests) == before, 'An unavailable sandbox must fail before a model request'
        print(json.dumps(dict(sandbox_exit_code=sandbox_result.returncode,
                              sandbox_local_requests=len(requests)-before,
                              sandbox_message=sandbox_output[-500:] if sandbox_result.returncode else 'available')))
    finally:
        server.shutdown(); server.server_close(); thread.join(5)
    events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith('{')]
    evidence = dict(exit_code=result.returncode, event_types=[e.get('type') for e in events],
                    rate_limit_events=[e['rate_limit_info'] for e in events if e.get('type')=='rate_limit_event'],
                    statusline_ran=sentinel.exists(), local_requests=len(requests), terminal_subtype=events[-1].get('subtype'), terminal_error=events[-1].get('is_error'))
    print(json.dumps(evidence))
    assert result.returncode == 0, result.stderr[-1000:]
    assert events[-1]['type']=='result' and requests
    assert events[-1].get('is_error') is False and events[-1].get('subtype') == 'success', result.stdout[-2000:]
    assert any(e.get('type') == 'assistant' for e in events)
    assert not sentinel.exists()
