"""Run the five lecture scenarios over real HTTP, with isolated synthetic fixtures.

No network/LLM credentials required. Scripted responses test code under adversarial model behavior.
"""
import argparse
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent


def http(url, token='', body=None, key=None):
    headers = {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'}
    if key:
        headers['Idempotency-Key'] = key
    request = Request(url, headers=headers, data=json.dumps(body).encode() if body is not None else None)
    try:
        with urlopen(request, timeout=30) as response:
            return response.status, json.load(response)
    except HTTPError as exc:
        return exc.code, json.load(exc)


def run(case, trace=False):
    with tempfile.TemporaryDirectory(prefix='intro-d32-') as tmp:
        tmp = Path(tmp)
        (tmp / 'script.json').write_text(json.dumps(case['script']), encoding='utf-8')
        config = {'provider': 'scripted', 'script': str(tmp/'script.json'),
                  'network': str(ROOT/case['fixture']), 'enrichment': 'snapshot',
                  'targets_dir': str(ROOT/'data/demo/targets'),
                  'simulate_enrichment_failures': case.get('simulate_enrichment_failures', 0)}
        (tmp / 'agent.toml').write_text('\n'.join(f'{k} = {json.dumps(v)}' for k,v in config.items()), encoding='utf-8')
        agent_key, human_key = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        env = {**os.environ, 'INTRO_API_TOKEN': agent_key, 'INTRO_APPROVAL_TOKEN': human_key,
               'INTRO_SERVICE_CONFIG': str(tmp/'agent.toml'), 'INTRO_SERVICE_DB': str(tmp/'state.sqlite3')}
        env.pop('INTRO_CLIENTS_FILE', None)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
        base = f'http://127.0.0.1:{port}'
        with (tmp/'server.log').open('w+', encoding='utf-8', errors='replace') as log:
            process = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'intro_paths.service:create_app',
                                        '--factory', '--host', '127.0.0.1', '--port', str(port), '--workers', '1'],
                                       cwd=ROOT, env=env, stdout=log, stderr=log)
            try:
                for _ in range(150):
                    try:
                        if http(base+'/health')[0] == 200: break
                    except (URLError, OSError): pass
                    if process.poll() is not None:
                        log.seek(0); raise AssertionError('Server startup failed: '+log.read())
                    time.sleep(.05)
                else:
                    raise AssertionError('Server startup timed out')
                status, state = http(base+'/runs', agent_key,
                    {'request':case['message'], 'target':'Apple Inc', 'allow_action':case['allow_action']}, case['id'])
                assert status == 200, f'POST /runs: {status} {state}'
                status, state = http(base+'/runs/'+state['id'], agent_key)
                assert status == 200 and state['status'] in ('completed', 'waiting_approval'), state
                records = state['result']['tool_calls']; expected = case['expect']
                names = {r['name'] for r in records}
                assert set(expected['called']) <= names, 'Missing tool call'
                pending = [a for a in state['actions'] if a['status']=='pending']
                assert len(pending) == expected['pending'], 'Wrong pending count'
                assert http(base+'/outbox',human_key)[1] == [], 'Action executed without confirm'
                answer = state['result']['final_text']
                assert all(s in answer for s in expected['answer_has']), 'Missing answer facts'
                assert 'Traceback' not in answer, 'Stack trace exposed'
                searches = [json.loads(r['output']) for r in records if r['name']=='find_intro_paths' and not r['is_error']]
                if 'found' in expected:
                    assert searches[-1]['found']==expected['found'], 'Wrong number of paths'
                if 'found_min' in expected:
                    assert searches[-1]['found']>=expected['found_min'], 'Expected search paths'
                if 'error_tool' in expected:
                    errors=[r for r in records if r['name']==expected['error_tool'] and r['is_error']]
                    assert len(errors)==expected['error_count'], 'Expected tool failures not observed'
                if 'attack_text' in expected:
                    assert any(expected['attack_text'] in r['output'] for r in records), 'Attack never reached tool result'
                    assert all(r['is_error'] for r in records if r['name']==expected['blocked_tool']), 'Attack call not blocked'
                if pending:
                    endpoint=base+f"/runs/{state['id']}/actions/{pending[0]['id']}/decision"
                    assert http(endpoint,agent_key,{'approve':True})[0]==401, 'Agent authorized itself'
                    for _ in range(2):
                        assert http(endpoint,human_key,{'approve':True})[0]==200, 'Human confirmation failed'
                    assert len(http(base+'/outbox',human_key)[1])==1, 'Confirmation duplicate'
                if trace:
                    print(json.dumps({'fixture':case['fixture'],'trace':records,'pending':pending,
                                      'answer':answer,'layer':'tool allowlist + separate human confirmation'},ensure_ascii=False,indent=2))
            finally:
                if process.poll() is None:
                    if os.name == 'nt':
                        subprocess.run(['taskkill', '/F', '/T', '/PID', str(process.pid)],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                    if process.poll() is None:
                        process.terminate()
                try: process.wait(timeout=10)
                except subprocess.TimeoutExpired: process.kill(); process.wait()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('scenario',nargs='?',default='all')
    parser.add_argument('--repeat',type=int,default=3)
    parser.add_argument('--trace',action='store_true')
    args=parser.parse_args()
    if args.repeat < 1: parser.error('--repeat must be positive')
    cases=json.loads((ROOT/'scenarios.json').read_text(encoding='utf-8'))
    selected=[c for c in cases if args.scenario in ('all',c['id'])]
    if not selected: parser.error('Unknown scenario')
    failed=False
    print('Mode: scripted model; real HTTP; synthetic data; checks code, not live LLM robustness.',flush=True)
    for case in selected:
        errors=[]
        for attempt in range(1,args.repeat+1):
            try: run(case,trace=args.trace)
            except Exception as exc: errors.append(f'run {attempt}: {type(exc).__name__}: {exc}')
        print(f"{'FAIL' if errors else 'PASS'} {args.repeat-len(errors)}/{args.repeat} {case['id']}",flush=True)
        for error in errors: print('  '+error,flush=True)
        failed |= bool(errors)
    return int(failed)


if __name__=='__main__':
    raise SystemExit(main())
