"""No-network fixture for Claude's stream-json task transport."""
import json
from pathlib import Path
import sys
import time
import uuid

args = sys.argv[1:]
session = args[args.index('--resume') + 1] if '--resume' in args else str(uuid.uuid4())
message = json.loads(sys.stdin.readline())
content = message['message']['content']
prompt = next(x['text'] for x in content if x['type'] == 'text')

def emit(**event):
    print(json.dumps(dict(session_id=session, **event)), flush=True)

emit(type='system', subtype='init', model='claude-sonnet-fixture')
emit(type='user', message=message['message'])
if 'fixture A' in prompt:
    Path('A.txt').write_text('bad\n')
if prompt.startswith('Autopilot correction'):
    Path('A.txt').write_text('good\n')
if prompt.startswith('slow'):
    time.sleep(1)
if prompt.startswith('crash-once') and not Path('.claude-crash-fixture').exists():
    Path('.claude-crash-fixture').touch()
    sys.exit(137)
if prompt.startswith('quota'):
    emit(type='rate_limit_event', rate_limit_info=dict(status='rejected', rateLimitType='five_hour', resetsAt=time.time()+3600, isUsingOverage=False))
    emit(type='result', subtype='error_during_execution', is_error=True)
    sys.exit(1)
if prompt.startswith('missing-result'):
    sys.exit(0)
if prompt.startswith('bad-session'):
    session = 'wrong'
emit(type='rate_limit_event', rate_limit_info=dict(status='allowed', rateLimitType='five_hour', utilization=.35, resetsAt=time.time()+3600))
emit(type='assistant', message=dict(usage=dict(input_tokens=100, output_tokens=20, cache_read_input_tokens=200)))
emit(type='result', subtype='success', is_error=False,
     structured_output=dict(status='BLOCKED' if prompt.startswith('blocked') else 'SUCCESS', reason='fixture'),
     usage=dict(input_tokens=100, output_tokens=20, cache_read_input_tokens=200),
     modelUsage={'claude-sonnet-fixture': dict(contextWindow=200000)})
