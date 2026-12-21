"""Test-only UMI product capture and exactly two independent judges per turn.

The browser submits normal product generators with the optional judge_models
field omitted. Judging here preserves the previous GPT-6.1 Sol protocol and
forces a complete candidate/history swap, without changing application code.
"""
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
TURNS = ('U1', 'U2', 'U3', 'U4')
ORDERS = ('original', 'swapped')


def read(path):
    return json.loads(path.read_text())


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def emit(value):
    print(json.dumps(value), flush=True)


def context_for_turn(pairs, documents, turn, swapped=False):
    """Earlier results follow their candidate; no later turn or verdict enters."""
    index = TURNS.index(turn)
    assert [pair['turn'] for pair in pairs] == list(TURNS[:index + 1])
    products = ('chatgpt', 'workspace') if swapped else ('workspace', 'chatgpt')
    return {
        'evaluation_scope': 'combined',
        'current_turn': {'id': turn, 'user_request': pairs[index]['user_request']},
        'prior_user_turns': [{'turn': p['turn'], 'user_request': p['user_request']} for p in pairs[:index]],
        'user_uploaded_documents': copy.deepcopy(documents),
        'candidates': [
            {'label': label,
             'prior_delivered_results': [{'turn': p['turn'], 'deliverable': copy.deepcopy(p[product])}
                                         for p in pairs[:index]],
             'current_deliverable': copy.deepcopy(pairs[index][product])}
            for label, product in zip(('A', 'B'), products)],
    }


def configure():
    from scripts import dev
    os.environ.update(dev.environment())


def status(run):
    state = read(run / 'state.json')
    database = Path(read(run / 'database.json')['database_path']).resolve()
    assert database.is_relative_to(ROOT / 'instance')
    out = {'preparations': [], 'turns': {}}
    with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        case = state.get('product_case', {})
        if case.get('project_id'):
            out['preparations'] = [dict(r) for r in conn.execute(
                'SELECT p.filename,p.status,p.error_code FROM document_preparations p '
                'JOIN document_upload_groups g ON g.id=p.group_id WHERE g.project_id=?', (case['project_id'],))]
        for turn in state['turns']:
            if not turn.get('comparison_id'):
                continue
            parent = conn.execute('SELECT * FROM workspace_runs WHERE id=?', (turn['comparison_id'],)).fetchone()
            data = json.loads(parent['data_json'])
            assert data['_comparison']['judges'] == []
            entries = []
            for uid in [parent['id'], *data['_comparison']['run_ids']]:
                row = conn.execute('SELECT * FROM workspace_runs WHERE id=?', (uid,)).fetchone()
                d = json.loads(row['data_json'])
                payload = json.loads(row['payload_json'] or '{}')
                result = json.loads(row['result_json'] or '{}')
                steps = conn.execute('SELECT sequence,name,state FROM agent_steps WHERE run_id=? ORDER BY sequence', (uid,)).fetchall()
                entries.append({'id': uid, 'kind': d['_comparison']['kind'],
                    'product': d['_comparison'].get('generator_kind', 'workspace'),
                    'status': row['status'], 'phase': row['phase'], 'error_message': row['error_message'],
                    'error_code': result.get('error_code'), 'steps': len(steps),
                    'last_step': dict(steps[-1]) if steps else None,
                    'model': d.get('model_selection'),
                    'browser_model': payload.get('chatgpt_capture', {}).get('model_selection'),
                    'send_started': payload.get('chatgpt_capture', {}).get('send_started')})
            out['turns'][turn['id']] = entries
    write(run / 'latest-status.json', out)
    return out


def capture(run, turn):
    configure()
    from backend.app import create_app
    from backend.database import db
    from backend.models import WorkspaceRun
    from backend.workspace import comparison_judge_input as inputs
    from backend.workspace.external_generators import is_external_generator
    state = read(run / 'state.json')
    saved = next(t for t in state['turns'] if t['id'] == turn)
    expected = read(run / 'scenarios.json')
    spec = next(w for w in expected['product_comparisons'] if w['id'] == 'umi-research')
    turn_spec = next(t for t in spec['turns'] if t['id'] == turn)
    with create_app().app_context():
        parent = db.session.get(WorkspaceRun, saved['comparison_id'])
        assert parent.status == 'completed', 'Both generators must complete before capture/judging.'
        data = json.loads(parent.data_json)
        assert data['query'].strip() == (run / turn_spec['prompt_file']).read_text().strip()
        assert data['_comparison']['judges'] == []
        data['_comparison_uploads'] = inputs.capture_uploads(parent)
        proxy = SimpleNamespace(id=parent.id, user_id=parent.user_id,
            chat_thread_id=parent.chat_thread_id, payload_json=parent.payload_json,
            data_json=json.dumps(data))
        evidence = inputs.build(proxy)
        allowed = {expected['files'][key]['sha256'] for key in spec['project_documents']}
        assert len(evidence['user_uploaded_documents']) == 9
        assert {doc['source_hash'] for doc in evidence['user_uploaded_documents']} == allowed
        pair = {'turn': turn, 'user_request': evidence['user_request']}
        audit = {}
        for result in evidence['results']:
            generator = db.session.get(WorkspaceRun, result['generator_run_id'])
            accepted = json.loads(generator.data_json)
            assert accepted['query'] == data['query']
            product = 'chatgpt' if is_external_generator(generator) else 'workspace'
            model = accepted['model_selection']
            assert model['model'] == 'gpt-6.2-sol' and model['effort'] == 'medium'
            if product == 'workspace':
                for role, setting in accepted['model_settings']['roles'].items():
                    assert setting['model'] == ('gpt-6.2-sol' if role in ('controller','analysis','writer') else 'gpt-6-luna')
                    assert setting['effort'] == 'medium'
            else:
                checkpoint = json.loads(generator.payload_json or '{}')['chatgpt_capture']
                observed = checkpoint['model_selection']
                assert observed['model'] == 'gpt-6.2-sol' and observed['effort'] == 'medium'
                audit['chatgpt_model_selection'] = observed
                audit['chatgpt_conversation_url'] = checkpoint.get('conversation_url') or checkpoint.get('observed_conversation_url')
                audit['chatgpt_upload_count'] = len(checkpoint.get('staged_ids', []))
            pair[product] = {key: value for key, value in result.items() if key != 'generator_run_id'}
            assert pair[product]['final_response'].strip()
        folder = run / turn
        write(folder / 'pair.json', pair)
        write(folder / 'evidence.json', evidence)
        write(folder / 'capture-audit.json', audit)
        for product in ('workspace', 'chatgpt'):
            (folder / (product + '-response.md')).write_text(pair[product]['final_response'])
            output = pair[product].get('output') or {}
            if output.get('markdown'):
                (folder / (product + '-output.md')).write_text(output['markdown'])
        emit({'captured': turn, 'products': ['workspace', 'chatgpt'], **audit})


def judge(run, turn):
    configure()
    from backend.ai import base
    from backend.ai.comparison_judge import BLACK_BOX_INSTRUCTIONS, JudgeVerdict
    from backend.ai.token_budget import validate_text_request, estimate_text_tokens, usable_input_budget
    index = TURNS.index(turn)
    for earlier in TURNS[:index]:
        assert (run / earlier / 'judge-summary.json').exists(), 'Finish both earlier judges first.'
    pairs = [read(run / t / 'pair.json') for t in TURNS[:index + 1]]
    documents = read(run / turn / 'evidence.json')['user_uploaded_documents']
    for earlier in TURNS[:index]:
        assert documents == read(run / earlier / 'evidence.json')['user_uploaded_documents']
    instructions = BLACK_BOX_INSTRUCTIONS + '''
Evaluate only the CURRENT TURN. Earlier user requests and each candidate's own
earlier deliverables provide chronological context, not independent proof.
Both products received the same nine uploads and current user request. These
are fresh live product results, not saved historical comparators. No later
turns, prior judge verdicts, internal traces or evaluator answer keys are supplied.
Assess useful synthesis, evidence and clarity without a preference for shorter
or longer writing. External research not present in the uploads cannot be
independently verified here; distinguish a demonstrated error from an unresolved
claim. Return one current-turn verdict. No research tools are available.
'''
    contexts = [context_for_turn(pairs, documents, turn, swapped=order == 'swapped') for order in ORDERS]
    assert all(contexts[0][key] == contexts[1][key] for key in ('current_turn','prior_user_turns','user_uploaded_documents'))
    for a, b in zip(contexts[0]['candidates'], reversed(contexts[1]['candidates'])):
        assert {k:v for k,v in a.items() if k != 'label'} == {k:v for k,v in b.items() if k != 'label'}
    receipts = []
    for order, content in zip(ORDERS, contexts):
        folder = run / 'judge-calls' / (turn + '-' + order)
        assert not (folder / 'started.json').exists(), 'Previously attempted judge call: no automatic retry.'
        request = {'model': 'gpt-6.1-sol', 'reasoning': {'effort': 'medium'},
            'input': [{'role':'system','content':instructions}, {'role':'user','content':json.dumps(content,ensure_ascii=False)}],
            'text': {'format': {'type':'json_schema','name':'ComparisonJudgeVerdict','strict':True,'schema':JudgeVerdict.model_json_schema()}}}
        validate_text_request(request)
        assert estimate_text_tokens(request) + 256 <= usable_input_budget(request), 'No truncation or split fallback is allowed.'
        write(folder / 'request.json', request)
        mapping = dict(zip(('A','B'), ('chatgpt','workspace') if order == 'swapped' else ('workspace','chatgpt')))
        with (folder / 'started.json').open('x') as f:
            json.dump({'request_hash':digest(request),'maximum_provider_attempts':1,'sdk_max_retries':0,'mapping':mapping},f)
        emit({'event':'judge_started','turn':turn,'order':order,'model':'gpt-6.1-sol','effort':'medium'})
        start = time.monotonic()
        try:
            client = base.get_openai_client().with_options(max_retries=0)
            with client.responses.stream(**request, timeout=1800) as stream:
                for _ in stream:
                    pass
                response = stream.get_final_response()
            assert response.status == 'completed'
            verdict = JudgeVerdict.model_validate_json(response.output_text)
            write(folder / 'result.json', verdict.model_dump())
            receipt = {'turn':turn,'order':order,'mapping':mapping,'status':response.status,
                'model':response.model,'effort':'medium','response_id':response.id,
                'preferred_product':mapping.get(verdict.choice,verdict.choice),
                'choice':verdict.choice,'difference_tier':verdict.difference_tier,
                'elapsed_seconds':time.monotonic()-start,'usage':response.usage.model_dump(),
                'provider_attempts':1,'request_hash':digest(request)}
            write(folder / 'receipt.json',receipt)
            receipts.append(receipt)
            emit({'event':'judge_completed',**receipt})
        except Exception as exc:
            write(folder/'failure.json',{'type':type(exc).__name__,'status_code':getattr(exc,'status_code',None),'retry_attempted':False})
            raise
    summary = {'turn':turn,'calls':receipts,'agree':receipts[0]['preferred_product']==receipts[1]['preferred_product'],
        'included_turns':list(TURNS[:index+1]),'later_turns_included':False,'swap_verified':True}
    write(run / turn / 'judge-summary.json',summary)
    emit(summary)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run',type=Path)
    parser.add_argument('action',choices=('status','capture','judge'))
    parser.add_argument('turn',nargs='?',choices=TURNS)
    args = parser.parse_args()
    if args.action == 'status':
        emit(status(args.run))
    else:
        assert args.turn
        (capture if args.action == 'capture' else judge)(args.run,args.turn)
