"""Controller receipt, review decisions and the pre-compaction boundary against real SQL."""
import copy
import json

import pytest

from backend import agent_tasks as tasks
from backend.ai import agent_tools, base, token_budget
from backend.database import db
from backend.models import AgentArtifact, AgentStep
from backend.util import agent_context, reading_checkpoints as checkpoints, document_reading as reading
from tests.test_document_reading import execute, start, follow, file_id, note
from tests.test_agent_controller import agent, tick, call
from tests.test_document_preparation import app
from tests.test_agent_context import context_row, prepare, request_for, add_group, summary_provider, claim, small_context_window


def full_read(row, monkeypatch):
    result = execute(row, monkeypatch, 'read_documents', start(file_id(row)))
    execute(row, monkeypatch, 'read_documents', follow(result['reading_id']))
    return result


def pending_checkpoint(row):
    observations, presented, reviewed = checkpoints.activity(row)
    with tasks.service.execution(row.id, claim(row)):
        pending = checkpoints.require_checkpoint(row, max(o['sequence'] for o in observations.values()))
    assert pending and presented - reviewed
    tasks.service.prepare_agent_dispatch(row)
    db.session.commit()
    return pending


def test_receipts_status_polls_replay_and_save(agent, monkeypatch):
    result = full_read(agent, monkeypatch)
    observations, presented, reviewed = checkpoints.activity(agent)
    assert len(observations) == len(presented) == 1 and not reviewed
    execute(agent, monkeypatch, 'read_documents', follow(result['reading_id']))
    assert checkpoints.activity(agent) == (observations, presented, reviewed)
    status = checkpoints.status(agent, [])
    assert status['started'] is False
    assert status['received_since_review'] == {'read_documents': 1}
    args = note(result['reading_id'], {})
    args['entries'] = []
    saved = execute(agent, monkeypatch, 'save_reading_notes', args)
    assert saved['revision'] == 1
    assert checkpoints.activity(agent)[2] == presented
    assert not checkpoints.status(agent, [])['received_since_review']
    assert 'related reads may be grouped' in tasks.SYSTEM


def test_checkpoint_confirmation_preserves_notes_and_rejects_stale(agent, monkeypatch):
    full_read(agent, monkeypatch)
    pending = pending_checkpoint(agent)
    captured = []
    args = {'checkpoint_id': pending['checkpoint_id'], 'expected_revision': 0,
            'reason': 'Only an initial observation; no useful findings to record yet.'}
    monkeypatch.setattr(base, 'responses_completion', lambda request: (
        captured.append(copy.deepcopy(request)) or call('confirm_reading_notes_current', args)))
    assert tick(agent) == {'continued': True}
    assert len(captured) == 1  # preflight interception did not dispatch a failed call
    assert {t['name'] for t in captured[0]['tools']} == {'save_reading_notes', 'confirm_reading_notes_current'}
    assert 'reading_notes_checkpoint' in json.dumps(captured[0]['input'])
    assert tick(agent) == {'continued': True}
    assert checkpoints.pending(agent) is None
    assert reading.latest_notes(agent)[1]['revision'] == 0
    assert checkpoints.activity(agent)[1] == checkpoints.activity(agent)[2]
    rejected = execute(agent, monkeypatch, 'confirm_reading_notes_current', args)
    assert rejected['error']
    reviews = reading.records(agent, checkpoints.REVIEW)
    assert len(reviews) == 1
    assert json.loads(reviews[0].content_json)['reason'] == args['reason']


def test_checkpoint_save_and_failed_revision_leave_old_notes(agent, monkeypatch):
    result = full_read(agent, monkeypatch)
    args = note(result['reading_id'], {})
    args['entries'] = []
    first = execute(agent, monkeypatch, 'save_reading_notes', args)
    original = db.session.get(AgentArtifact, first['artifact_id']).content_json
    # Another meaningful observation can change findings without further source reading.
    _, tools = add_group(agent, [{'error': True, 'message': 'Authority unavailable; verification remains open.'}], names=['read_authority'])
    execute(agent, monkeypatch, 'list_documents', {})
    pending_checkpoint(agent)
    bad = execute(agent, monkeypatch, 'save_reading_notes', args)
    assert bad['error'] and checkpoints.pending(agent)
    assert db.session.get(AgentArtifact, first['artifact_id']).content_json == original
    args['expected_revision'] = 1
    args['brief'] = 'Authority unavailable; the source claim remains unverified.'
    saved = execute(agent, monkeypatch, 'save_reading_notes', args)
    assert saved['revision'] == 2 and checkpoints.pending(agent) is None
    assert db.session.get(AgentArtifact, first['artifact_id']).content_json == original
    assert tools[0].id in checkpoints.activity(agent)[2]


def test_compaction_waits_for_review_and_then_proceeds(context_row, monkeypatch):
    row = context_row
    result = full_read(row, monkeypatch)
    # A large new observation forces compaction of already presented reading.
    _, unseen_tools = add_group(row, [{'text': 'unpresented research ' * 14000}], names=['read_authority'])
    summaries = summary_provider(monkeypatch)
    with pytest.raises(agent_context.ReadingNotesCheckpointNeeded):
        prepare(row)
    assert not summaries
    pending = checkpoints.pending(row)
    token = row.lease_token
    from backend.util import workspace_service as service
    with service.execution(row.id, token):
        request = request_for(row)
        items = agent_context.prepare_input(row, request, notes_checkpoint=True)
    assert any('body_presented' in i.get('output', '') for i in items)
    assert not checkpoints.receipts(row, items) or set(checkpoints.receipts(row, items)) <= checkpoints.activity(row)[1]
    # Repeat preflight uses the same durable checkpoint.
    with pytest.raises(agent_context.ReadingNotesCheckpointNeeded):
        prepare(row, token=token)
    assert checkpoints.pending(row)['checkpoint_id'] == pending['checkpoint_id']
    args = note(result['reading_id'], {})
    args['entries'] = []
    # Exercise the actual controller path with a registered model request.
    tasks.service.prepare_agent_dispatch(row)
    db.session.commit()
    monkeypatch.setitem(token_budget.CONTEXT_LIMITS, 'gpt-6.2-sol', small_context_window(row, headroom=5000))
    execute(row, monkeypatch, 'save_reading_notes', args)
    assert unseen_tools[0].id not in checkpoints.activity(row)[1]
    assert unseen_tools[0].id not in checkpoints.activity(row)[2]
    navigation = db.session.get(AgentArtifact, reading.identity(unseen_tools[0].id, 'checkpoint-observation'))
    assert json.loads(navigation.content_json)['result']['text'] == 'unpresented research ' * 14000
    head, _ = reading.latest_notes(row)
    original = db.session.get(AgentArtifact, head).content_json
    prepare(row)
    assert summaries and checkpoints.pending(row) is None
    assert db.session.get(AgentArtifact, head).content_json == original


def test_confirmation_source_version_change_is_rejected(agent, monkeypatch):
    result = full_read(agent, monkeypatch)
    pending = pending_checkpoint(agent)
    artifact = db.session.get(AgentArtifact, result['reading_id'])
    data = json.loads(artifact.content_json)
    data['documents'][0]['prepared_artifact_id'] = 'changed'
    artifact.content_json = json.dumps(data)
    db.session.commit()
    args = {'checkpoint_id': pending['checkpoint_id'], 'expected_revision': 0, 'reason': 'No changes.'}
    monkeypatch.setattr(base, 'responses_completion', lambda request: call('confirm_reading_notes_current', args))
    assert tick(agent) == {'continued': True}
    assert tick(agent) == {'stopped': True}
    # Source-version validation uses the normal fenced stop path, not a saved review.
    assert not reading.records(agent, checkpoints.REVIEW)


def test_confirmation_strict_schema_and_no_session_activity(agent):
    assert checkpoints.activity(agent) == ({}, set(), set())
    schema = next(t for t in agent_tools.definitions() if t['name'] == 'confirm_reading_notes_current')['parameters']
    assert set(schema['required']) == set(schema['properties'])
    with pytest.raises(ValueError):
        agent_tools.arguments('confirm_reading_notes_current', {'checkpoint_id': 'x', 'expected_revision': 0, 'reason': ' '})


@pytest.mark.parametrize('field,value', [('checkpoint_id', 'other-run-checkpoint'), ('expected_revision', 3)])
def test_pending_checkpoint_rejects_wrong_identity_and_revision(agent, monkeypatch, field, value):
    full_read(agent, monkeypatch)
    pending = pending_checkpoint(agent)
    args = {'checkpoint_id': pending['checkpoint_id'], 'expected_revision': 0, 'reason': 'No change.'}
    args[field] = value
    result = execute(agent, monkeypatch, 'confirm_reading_notes_current', args)
    assert result['error']
    assert checkpoints.pending(agent)['checkpoint_id'] == pending['checkpoint_id']
    assert not reading.records(agent, checkpoints.REVIEW)


def test_pending_checkpoint_cancelled_worker_cannot_record_review(agent, monkeypatch):
    from backend.util import workspace_service as service
    full_read(agent, monkeypatch)
    pending = pending_checkpoint(agent)
    monkeypatch.setattr(base, 'responses_completion', lambda request: call('confirm_reading_notes_current', {
        'checkpoint_id': pending['checkpoint_id'], 'expected_revision': 0, 'reason': 'No change.'}))
    assert tick(agent) == {'continued': True}
    token = claim(agent)
    service.stop(agent, cancelled=True)
    with service.execution(agent.id, token), pytest.raises(service.WorkflowStopped):
        agent_tools.Operations(agent, tasks.steps(agent).order_by(tasks.AgentStep.sequence.desc()).first(), None).confirm_reading_notes_current(
            agent_tools.arguments('confirm_reading_notes_current', {
                'checkpoint_id': pending['checkpoint_id'], 'expected_revision': 0, 'reason': 'No change.'}))
    assert not reading.records(agent, checkpoints.REVIEW)


def test_receipts_failed_dispatch_and_metadata_only_history(agent, monkeypatch):
    result = execute(agent, monkeypatch, 'read_documents', start(file_id(agent), 'selective'))
    # Metadata observation can precede meaningful notes, without blocking the next read.
    assert checkpoints.status(agent, [])['started'] is False
    assert not checkpoints.activity(agent)[1]
    monkeypatch.setattr(base, 'responses_completion', lambda request: (_ for _ in ()).throw(ValueError('provider unavailable')))
    assert tick(agent) == {'stopped': True}
    assert not checkpoints.activity(agent)[1]  # preflight alone is not receipt


def test_historical_receipts_remain_qualified_and_saved_json_unchanged(agent, monkeypatch):
    full_read(agent, monkeypatch)
    before = []
    for step in tasks.steps(agent).filter_by(state='ready'):
        step.summary_json = '{}'
        before.append((step.id, step.result_json))
    db.session.commit()
    observations, presented, reviewed = checkpoints.activity(agent)
    assert observations and presented and not reviewed
    assert checkpoints.status(agent, [])['historical_receipts_unconfirmed']
    assert before == [(s.id, s.result_json) for s in tasks.steps(agent).filter_by(state='ready')]


def test_reading_saved_notes_does_not_create_research_activity(agent, monkeypatch):
    result = full_read(agent, monkeypatch)
    args = note(result['reading_id'], {})
    args['entries'] = []
    saved = execute(agent, monkeypatch, 'save_reading_notes', args)
    before = checkpoints.activity(agent)
    execute(agent, monkeypatch, 'read_sources', {'artifact_id': saved['artifact_id'], 'ranges': [], 'start': 0, 'end': None})
    execute(agent, monkeypatch, 'list_documents', {})
    assert checkpoints.activity(agent) == before


def test_checkpoint_never_discards_previously_presented_unreviewed_body(context_row, monkeypatch):
    row = context_row
    full_read(row, monkeypatch)
    add_group(row, [{'text': 'already presented research ' * 14000}], names=['read_authority'])
    execute(row, monkeypatch, 'list_documents', {})  # ample ordinary model window
    summaries = summary_provider(monkeypatch)
    with pytest.raises(agent_context.ReadingNotesCheckpointNeeded):
        prepare(row)
    from backend.util import workspace_service as service
    with service.execution(row.id, row.lease_token), pytest.raises(token_budget.ContextBudgetExceeded):
        agent_context.prepare_input(row, request_for(row), notes_checkpoint=True)
    assert not summaries
    assert not reading.records(row, 'reading_observation')
    assert checkpoints.pending(row)


@pytest.mark.parametrize('raw', ['invalid JSON', '[]'])
def test_invalid_read_arguments_still_record_failure_observations(agent, monkeypatch, raw):
    full_read(agent, monkeypatch)
    coverage_before = reading.coverage_events(agent)
    response = call('read_sources', {})
    response['output'][-1]['arguments'] = raw
    monkeypatch.setattr(base, 'responses_completion', lambda request: response)
    assert tick(agent) == {'continued': True}
    assert tick(agent) == {'continued': True}
    failed = tasks.steps(agent).filter_by(kind='tool', name='read_sources').order_by(tasks.AgentStep.sequence.desc()).first()
    stored = failed.result_json
    assert json.loads(stored)['error'] and json.loads(stored)['diagnostics']['attempts']
    supplied = []
    monkeypatch.setattr(base, 'responses_completion', lambda request: (
        supplied.append(copy.deepcopy(request)) or call('list_documents', {}, call_id='after-invalid-read')))
    assert tick(agent) == {'continued': True}
    assert tick(agent) == {'continued': True}
    assert len(supplied) == 1
    visible = next(json.loads(item['output']) for item in supplied[0]['input']
                   if item.get('type') == 'function_call_output' and item['call_id'] == failed.call_id)
    assert visible['error'] and visible['code'] and visible['message'] and visible['next_action']
    assert 'diagnostics' not in visible
    observations, presented, reviewed = checkpoints.activity(agent)
    assert observations[failed.id]['error']
    assert failed.id in presented and failed.id not in reviewed
    assert db.session.get(AgentStep, failed.id).result_json == stored
    assert reading.coverage_events(agent) == coverage_before


@pytest.mark.parametrize('view', ['complete', 'notice', 'altered', 'legacy'])
def test_receipts_require_the_complete_controller_visible_result(agent, monkeypatch, view):
    result = full_read(agent, monkeypatch)
    step = db.session.get(AgentStep, db.session.get(AgentArtifact, result['artifact_id']).step_id)
    if view != 'legacy':
        stored = json.loads(step.result_json)
        stored['diagnostics'] = {'attempts': [{'message': 'RETAINED_DIAGNOSTIC_ONLY'}]}
        step.result_json = tasks.service.encode(stored)
        db.session.commit()
    before = step.result_json
    wire = next(copy.deepcopy(item) for group in agent_context._groups(agent, -1) for item in group.items
                if item.get('type') == 'function_call_output' and item['call_id'] == step.call_id)
    assert 'diagnostics' not in json.loads(wire['output'])
    if view == 'notice':
        wire['output'] = tasks.service.encode({'body_presented': False, 'artifact_id': result['artifact_id']})
    elif view == 'altered':
        changed = json.loads(wire['output'])
        changed['text'] += ' Changed original text.'
        wire['output'] = tasks.service.encode(changed)
    elif view == 'legacy':
        assert wire['output'] == before
    assert checkpoints.receipts(agent, [wire]) == ([step.id] if view in {'complete', 'legacy'} else [])
    assert db.session.get(AgentStep, step.id).result_json == before
