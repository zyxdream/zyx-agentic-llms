"""Live step activity: previews, throttled snapshots and cheap polling."""
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from backend import agent_tasks as tasks
from backend.ai import base
from backend.database import db
from backend.models import AgentStep, DocumentPreparation
from backend.util import live_progress, step_preview, workspace_service as service
from tests.test_agent_controller import agent  # noqa: F401  (fixture)
from tests.test_document_preparation import app  # noqa: F401  (fixture)


def running_step(row, name='analyze_material', arguments=None):
    step = tasks.add_step(row, 'tool', name, call_id=f'call_{name}',
                          arguments={'raw': json.dumps(arguments or {})})
    step.state = 'running'
    db.session.commit()
    return step


def test_preview_resolves_targets_without_exposing_raw_arguments(agent):
    snapshot = json.loads(agent.data_json)['document_snapshot']['files'][0]
    step = tasks.add_step(agent, 'tool', 'analyze_material', call_id='call_preview',
                          arguments={'raw': json.dumps({
                              'purpose': 'Compare indemnification caps ' * 20,
                              'target_ids': [snapshot['file_id'], 'artifact-only'],
                              'material_ids': ['m1', 'm2', 'm3'],
                              'instructions': 'Do not expose this body.'})})
    db.session.commit()
    filename = db.session.get(DocumentPreparation, snapshot['file_id']).filename
    value = step_preview.preview(agent, step)
    assert value['purpose'].startswith('Compare indemnification caps')
    assert value['purpose'].endswith('…')
    assert value['targets'] == [filename]
    assert value['target_count'] == 2
    assert value['material_count'] == 3
    assert 'Do not expose this body.' not in json.dumps(value)
    assert 'raw' not in value


def test_progress_exposes_running_step_activity(agent):
    snapshot = json.loads(agent.data_json)['document_snapshot']['files'][0]
    step = running_step(agent, 'read_documents', {
        'purpose': 'Review the agreement',
        'documents': [{'file_id': snapshot['file_id'], 'purpose': 'Clause review', 'coverage': 'full'}]})
    step.summary_json = service.encode({'live': {'kind': 'reasoning', 'text': 'looking at clause 4'}})
    db.session.commit()
    filename = db.session.get(DocumentPreparation, snapshot['file_id']).filename
    value = tasks.progress(agent)
    assert value['current']['step_id'] == step.id
    assert value['current']['preview']['purpose'] == 'Review the agreement'
    assert value['current']['preview']['targets'] == [filename]
    assert value['current']['live']['text'] == 'looking at clause 4'
    entry = next(item for item in value['steps'] if item['id'] == step.id)
    assert entry['result'] is None


def test_live_progress_flushes_immediately_then_throttles_and_caps(agent, monkeypatch):
    token = 'live-worker'
    agent.lease_token, agent.lease_until = token, service.now() + timedelta(minutes=5)
    step = running_step(agent)
    clock = [100.0]
    monkeypatch.setattr(live_progress, 'FLUSH_SECONDS', 2.5)
    monkeypatch.setattr(live_progress.time, 'monotonic', lambda: clock[0])
    live_progress.finish()
    with service.execution(agent.id, token):
        live_progress.record('reasoning', 'first')
        db.session.expire_all()
        assert json.loads(db.session.get(AgentStep, step.id).summary_json)['live']['text'].endswith('first')
        clock[0] = 101.0
        live_progress.record('reasoning', ' second')
        db.session.expire_all()
        assert json.loads(db.session.get(AgentStep, step.id).summary_json)['live']['text'].endswith('first')
        clock[0] = 103.0
        live_progress.record('reasoning', ' third')
        db.session.expire_all()
        text = json.loads(db.session.get(AgentStep, step.id).summary_json)['live']['text']
        assert text.endswith('second third')
        assert len(text) <= live_progress.MAX_CHARS
        clock[0] = 106.0
        live_progress.record('output', 'x' * (live_progress.MAX_CHARS + 500))
        db.session.expire_all()
        assert len(json.loads(db.session.get(AgentStep, step.id).summary_json)['live']['text']) <= live_progress.MAX_CHARS
        live_progress.phase('Retrying model call (2/4)')
        db.session.expire_all()
        live = json.loads(db.session.get(AgentStep, step.id).summary_json)['live']
        assert live['kind'] == 'phase' and live['text'] == 'Retrying model call (2/4)'


def test_live_progress_is_a_no_op_outside_an_owned_execution_and_after_stop(agent, monkeypatch):
    step = running_step(agent)
    live_progress.finish()
    live_progress.record('reasoning', 'outside')
    db.session.expire_all()
    assert db.session.get(AgentStep, step.id).summary_json is None
    agent.lease_token, agent.lease_until = 'live-worker', service.now() + timedelta(minutes=5)
    db.session.commit()
    with service.execution(agent.id, 'live-worker'):
        live_progress.record('reasoning', 'before stop')
        db.session.expire_all()
        stored = db.session.get(AgentStep, step.id).summary_json
        assert 'before stop' in stored
        stopped = db.session.get(AgentStep, step.id)
        stopped.state = 'failed'
        db.session.commit()
        live_progress.finish(agent.id)
        live_progress.record('reasoning', 'after stop')
        db.session.expire_all()
        assert db.session.get(AgentStep, step.id).summary_json == stored


def test_stream_hook_records_reasoning_and_free_text_only(monkeypatch):
    recorded = []
    monkeypatch.setattr(live_progress, 'record', lambda kind, text: recorded.append((kind, text)))
    monkeypatch.setattr(live_progress, 'phase', lambda text: recorded.append(('phase', text)))
    base._stream_progress(SimpleNamespace(type='response.created'), None)
    base._stream_progress(SimpleNamespace(type='response.reasoning_summary_text.delta', delta='think'), None)
    base._stream_progress(SimpleNamespace(type='response.output_text.delta', delta='readable'), None)
    base._stream_progress(SimpleNamespace(type='response.output_text.delta', delta='{"json"'), object())
    base._stream_progress(SimpleNamespace(type='response.output_item.added',
                                          item=SimpleNamespace(type='function_call')), None)
    assert recorded == [
        ('phase', 'Waiting for model'),
        ('reasoning', 'think'),
        ('output', 'readable'),
        ('phase', 'Choosing next action'),
    ]


def test_status_revision_supports_cheap_unchanged_polling(agent):
    first = service.status(agent, include_revision=True)
    assert first['revision'] and 'info' in first
    again = service.status(agent, revision=first['revision'], include_revision=True)
    assert again == {'run_id': agent.id, 'status': 'running', 'phase': agent.phase,
                     'revision': first['revision'], 'unchanged': True}
    step = running_step(agent)
    changed = service.status(agent, revision=first['revision'], include_revision=True)
    assert changed['revision'] != first['revision'] and 'info' in changed
    live_revision = changed['revision']
    step.summary_json = service.encode({'live': {'kind': 'reasoning', 'text': 'delta'}})
    db.session.commit()
    live = service.status(agent, revision=live_revision, include_revision=True)
    assert live.get('unchanged') is not True and live['revision'] != live_revision
    agent.status = 'completed'
    db.session.commit()
    final = service.status(agent, revision=live['revision'], include_revision=True)
    assert final.get('unchanged') is None and final['status'] == 'completed'


def test_check_failure_common_path_does_not_write(agent):
    db.session.commit()
    engine = db.engine
    writes = []
    def record_write(conn, cursor, statement, parameters, context, many):
        if statement.lstrip().upper().startswith(('UPDATE', 'INSERT', 'DELETE')):
            writes.append(statement)
    event.listen(engine, 'before_cursor_execute', record_write)
    try:
        service.check_failure(agent)
        assert writes == []
    finally:
        event.remove(engine, 'before_cursor_execute', record_write)
    agent.deadline = service.now() - timedelta(seconds=1)
    db.session.commit()
    service.check_failure(agent)
    db.session.expire_all()
    assert agent.status == 'failed'


def test_progress_endpoint_returns_cheap_unchanged_payload(app, agent):
    client = app.test_client()
    full = client.get(f'/api/workspace/runs/{agent.id}')
    assert full.status_code == 200
    revision = full.json['revision']
    cheap = client.get(f'/api/workspace/runs/{agent.id}?revision={revision}')
    assert cheap.status_code == 200
    assert cheap.json['unchanged'] is True and 'info' not in cheap.json
    invalid = client.get(f'/api/workspace/runs/{agent.id}?revision=not-a-revision')
    assert invalid.status_code == 200 and 'info' in invalid.json
