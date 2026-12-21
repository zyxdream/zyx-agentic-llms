"""Purpose-driven reading against real SQL; provider decisions are offline doubles."""
import copy
import json
import uuid

import pytest
from flask import current_app

from backend.ai import agent_tools, base
from backend.ai.token_budget import estimate_text_tokens
from backend.database import db
from backend.models import AgentArtifact, AgentStep, UploadedFiles
from backend.util import agent_context, document_reading as reading, workspace_service as service
from tests.test_agent_controller import agent, call, tick, last_result
from tests.test_agent_spreadsheets import add_input
from tests.test_document_preparation import app
from tests.test_agent_context import context_row


def execute(row, monkeypatch, name, args):
    monkeypatch.setattr(base, 'responses_completion', lambda request: call(name, args, call_id=str(uuid.uuid4())))
    assert tick(row) == {'continued': True}
    assert tick(row) == {'continued': True}
    return last_result(row)


def start(uid, mode='full', ranges=None):
    return {'action': 'start', 'reading_id': None, 'purpose': 'Compare findings with source-linked notes.',
            'documents': [{'file_id': uid, 'purpose': 'Comparison evidence', 'coverage': mode, 'ranges': ranges or []}],
            'continuation_id': None}


def follow(rid, cursor=None):
    return {'action': 'continue' if cursor else 'status', 'reading_id': rid, 'documents': [],
            'purpose': None, 'continuation_id': cursor}


def saved(uid):
    return json.loads(db.session.get(AgentArtifact, uid).content_json)


def note(rid, ref, revision=0, prior=None):
    return {'expected_revision': revision, 'brief': 'Comparison remains qualified; verify the disputed claim.',
            'open_questions': ['Does the independent evidence support the claim?'], 'entries': [
                {'note_id': prior, 'reading_id': rid, 'text': 'Reviewed the presented source; verification remains open.',
                 'source_ranges': [ref] if ref else [], 'material_ids': []}]}


def file_id(row):
    return json.loads(row.data_json)['document_snapshot']['files'][0]['file_id']


def read_range(row, monkeypatch, start, end):
    result = execute(row, monkeypatch, 'read_sources', {
        'artifact_id': None,
        'ranges': [{'file_id': file_id(row), 'start': start, 'end': end}],
        'start': 0, 'end': None})
    ref = {k: result['references'][0][k]
           for k in ('file_id', 'prepared_artifact_id', 'start', 'end')}
    return result, ref


def test_successful_source_with_retained_diagnostics_is_recorded_as_presented(agent, monkeypatch):
    result, ref = read_range(agent, monkeypatch, 0, 10)
    step = db.session.get(AgentStep, db.session.get(AgentArtifact, result['artifact_id']).step_id)
    stored = json.loads(step.result_json)
    stored['diagnostics'] = {'attempts': [{'message': 'PRIOR_FAILED_ATTEMPT_ONLY'}]}
    step.result_json = service.encode(stored)
    db.session.commit()
    before = step.result_json
    assert not reading.coverage_events(agent)[1]
    supplied = []
    monkeypatch.setattr(base, 'responses_completion', lambda request: (
        supplied.append(copy.deepcopy(request)) or call('list_documents', {}, call_id=str(uuid.uuid4()))))
    assert tick(agent) == {'continued': True}
    assert tick(agent) == {'continued': True}
    assert len(supplied) == 1
    visible = next(json.loads(item['output']) for item in supplied[0]['input']
                   if item.get('type') == 'function_call_output' and item['call_id'] == step.call_id)
    assert visible['text'] == result['text'] and visible['references'] == result['references']
    assert 'diagnostics' not in visible
    presented = reading.coverage_events(agent)[1][ref['file_id'], ref['prepared_artifact_id']]
    assert reading.merge(presented) == [{'start': ref['start'], 'end': ref['end']}]
    assert db.session.get(AgentStep, step.id).result_json == before


@pytest.mark.parametrize('view', ['complete', 'notice', 'altered', 'legacy'])
def test_source_presentation_requires_the_complete_controller_visible_result(agent, monkeypatch, view):
    result, _ = read_range(agent, monkeypatch, 0, 10)
    step = db.session.get(AgentStep, db.session.get(AgentArtifact, result['artifact_id']).step_id)
    if view != 'legacy':
        stored = json.loads(step.result_json)
        stored['diagnostics'] = {'attempts': [{'message': 'RETAINED_DIAGNOSTIC_ONLY'}]}
        step.result_json = service.encode(stored)
        db.session.commit()
    before = step.result_json
    wire = next(copy.deepcopy(item) for group in agent_context._groups(agent, -1) for item in group.items
                if item.get('type') == 'function_call_output' and item['call_id'] == step.call_id)
    assert 'diagnostics' not in json.loads(wire['output'])
    if view == 'notice':
        wire['output'] = service.encode({'body_presented': False, 'artifact_id': result['artifact_id']})
    elif view == 'altered':
        changed = json.loads(wire['output'])
        changed['text'] += ' Changed original text.'
        wire['output'] = service.encode(changed)
    elif view == 'legacy':
        assert wire['output'] == before
    assert reading.presented_calls(agent, [wire]) == ([step.call_id] if view in {'complete', 'legacy'} else [])
    assert db.session.get(AgentStep, step.id).result_json == before


def test_task_notes_after_read_sources_without_session(agent, monkeypatch):
    _, ref = read_range(agent, monkeypatch, 0, 2)
    result = execute(agent, monkeypatch, 'save_reading_notes', note(None, ref))
    assert result['revision'] == 1
    entry = saved(result['entry_ids'][0])
    assert entry['reading_id'] is None
    assert entry['source_ranges'] == [ref]
    assert reading.notes_context(agent)['revision'] == 1


def test_task_note_without_ranges_or_materials(agent, monkeypatch):
    result = execute(agent, monkeypatch, 'save_reading_notes', note(None, None))
    assert result['revision'] == 1
    entry = saved(result['entry_ids'][0])
    assert entry['reading_id'] is None
    assert entry['source_ranges'] == [] and entry['material_ids'] == []


def test_task_note_with_saved_artifact_material(agent, monkeypatch):
    source, _ = read_range(agent, monkeypatch, 0, 2)
    args = note(None, None)
    args['entries'][0]['material_ids'] = [source['artifact_id']]
    result = execute(agent, monkeypatch, 'save_reading_notes', args)
    assert result['revision'] == 1
    assert saved(result['entry_ids'][0])['material_ids'] == [source['artifact_id']]


def test_task_note_rejects_unpresented_range(agent, monkeypatch):
    _, ref = read_range(agent, monkeypatch, 0, 2)
    result = execute(agent, monkeypatch, 'save_reading_notes',
                     note(None, {**ref, 'start': 10, 'end': 12}))
    assert result.get('error')
    assert 'presented original text' in result['message']
    assert reading.latest_notes(agent)[0] is None


def test_invented_reading_id_gets_clear_error(agent, monkeypatch):
    result = execute(agent, monkeypatch, 'save_reading_notes',
                     note('selective-original', None))
    assert result.get('error')
    assert 'reading_id' in result['message'] and 'read_documents' in result['message']
    assert 'file_id' not in result['message']


def test_mixed_session_and_task_entries(agent, monkeypatch):
    first = execute(agent, monkeypatch, 'read_documents', start(file_id(agent)))
    rid = first['reading_id']
    session_ref = {k: first['references'][0][k]
                   for k in ('file_id', 'prepared_artifact_id', 'start', 'end')}
    session_ref = {**session_ref, 'end': session_ref['start'] + 2}
    _, task_ref = read_range(agent, monkeypatch, 2, 4)
    args = {
        'expected_revision': 0,
        'brief': 'Mixed session and task notes.',
        'open_questions': [],
        'entries': [
            {'note_id': None, 'reading_id': rid, 'text': 'Session finding.',
             'source_ranges': [session_ref], 'material_ids': []},
            {'note_id': None, 'reading_id': None, 'text': 'Task finding.',
             'source_ranges': [task_ref], 'material_ids': []},
        ]}
    result = execute(agent, monkeypatch, 'save_reading_notes', args)
    assert result['revision'] == 1
    entries = [saved(uid) for uid in result['entry_ids']]
    assert [entry['reading_id'] for entry in entries] == [rid, None]
    session = next(value for uid, value in reading.sessions(agent) if uid == rid)
    reviewed = reading.report(agent, rid, session)['documents'][0]['llm_recorded_review_ranges']
    assert {'start': session_ref['start'], 'end': session_ref['end']} in reviewed
    assert {'start': 2, 'end': 4} not in reviewed


def test_task_note_supersession_with_null_reading_id(agent, monkeypatch):
    first = execute(agent, monkeypatch, 'save_reading_notes', note(None, None))
    original = copy.deepcopy(saved(first['entry_ids'][0]))
    updated = execute(agent, monkeypatch, 'save_reading_notes',
                      note(None, None, 1, first['entry_ids'][0]))
    assert updated['revision'] == 2
    assert saved(first['entry_ids'][0]) == original
    assert saved(updated['entry_ids'][0])['reading_id'] is None


def test_presentation_notes_supersession_and_pinned_context(agent, monkeypatch):
    first = execute(agent, monkeypatch, 'read_documents', start(file_id(agent)))
    rid = first['reading_id']
    assert first['kind'] == 'source'
    assert first['progress']['documents'][0]['returned_ranges_count'] == 1
    assert first['progress']['documents'][0]['presented_ranges_count'] == 0
    assert first['blocks'][0]['start'] == 0
    status = execute(agent, monkeypatch, 'read_documents', follow(rid))
    assert status['documents'][0]['requested_text_presented'] is True
    assert status['documents'][0]['llm_recorded_review_ranges_count'] == 0
    ref = {k: first['references'][0][k] for k in ('file_id', 'prepared_artifact_id', 'start', 'end')}
    update = execute(agent, monkeypatch, 'save_reading_notes', note(rid, ref))
    assert update['revision'] == 1
    original = copy.deepcopy(saved(update['entry_ids'][0]))
    updated = execute(agent, monkeypatch, 'save_reading_notes', note(rid, ref, 1, update['entry_ids'][0]))
    assert updated['revision'] == 2
    assert saved(update['entry_ids'][0]) == original
    assert saved(updated['artifact_id'])['parent_id'] == update['artifact_id']
    assert reading.notes_context(agent)['revision'] == 2
    context = reading.operation_context(agent)
    assert context['documents'][0]['requested_text_presented'] is True
    assert context['notes']['open_questions']
    captured = []
    monkeypatch.setattr(base, 'responses_completion', lambda request: (captured.append(request) or call('list_documents', {}, call_id=str(uuid.uuid4()))))
    assert tick(agent) == {'continued': True}
    assert '<reading_working_notes>' in json.dumps(captured[0]['input'])


def test_bounded_unicode_pages_switching_and_stable_retry(agent, monkeypatch):
    monkeypatch.setitem(current_app.config, 'DOCUMENT_READING_INPUT_TOKENS', 650)
    other_uid = file_id(agent)
    uid = add_input(agent, monkeypatch, 'long.txt', ('café 漢字 😀 evidence\n' * 180).encode())
    args = start(uid)
    args['documents'].append(start(other_uid)['documents'][0])
    first = execute(agent, monkeypatch, 'read_documents', args)
    assert 'reading_id' in first, first
    rid = first['reading_id']
    second_cursor = first['progress']['documents'][1]['next_continuation_id']
    switched = execute(agent, monkeypatch, 'read_documents', follow(rid, second_cursor))
    assert switched['references'][0]['file_id'] == other_uid
    page = first
    spans = []
    canonical = UploadedFiles.query.filter_by(unique_id=uid).one().content
    while True:
        assert page['budget']['estimated_source_tokens'] <= 650
        spans.append(page['displayed_range'])
        span = page['displayed_range']
        assert canonical[span['start']:span['end']] in page['text']
        if not page['has_more']:
            break
        cursor = page['continuation_id']
        page = execute(agent, monkeypatch, 'read_documents', follow(rid, cursor))
        replay = execute(agent, monkeypatch, 'read_documents', follow(rid, cursor))
        assert replay == page
        assert len(spans) < 50
    assert spans[0]['start'] == 0
    assert all(a['end'] == b['start'] for a, b in zip(spans, spans[1:]))
    assert spans[-1]['end'] == first['progress']['documents'][0]['characters']
    status = execute(agent, monkeypatch, 'read_documents', follow(rid))
    assert all(d['requested_text_presented'] for d in status['documents'])


def test_selective_explicit_ranges_and_existing_reads_contribute(agent, monkeypatch):
    uid = file_id(agent)
    result = execute(agent, monkeypatch, 'read_documents', start(uid, 'selective', [{'start': 2, 'end': 8}, {'start': 12, 'end': 16}]))
    assert result['kind'] == 'reading_report'
    rid = result['reading_id']
    first = execute(agent, monkeypatch, 'read_documents', follow(rid, result['documents'][0]['next_continuation_id']))
    assert first['displayed_range'] == {'start': 2, 'end': 8}
    second = execute(agent, monkeypatch, 'read_documents', follow(rid, first['continuation_id']))
    assert second['displayed_range'] == {'start': 12, 'end': 16}
    status = execute(agent, monkeypatch, 'read_documents', follow(rid))
    assert status['documents'][0]['requested_text_presented'] is True
    discovery = execute(agent, monkeypatch, 'read_documents', start(uid, 'selective'))
    assert discovery['documents'][0]['requested_text_presented'] is None
    execute(agent, monkeypatch, 'read_sources', {'artifact_id': None, 'ranges': [{'file_id': uid, 'start': 0, 'end': 2}], 'start': 0, 'end': None})
    status = execute(agent, monkeypatch, 'read_documents', follow(discovery['reading_id']))
    detail = saved(status['report_artifact_id'])
    assert detail['documents'][0]['presented_ranges'][0]['start'] == 0
    assert status['documents'][0]['requested_text_presented'] is None


def search_selection(row, monkeypatch, uid):
    from tests.test_scoped_retrieval import arguments, request
    result = execute(row, monkeypatch, 'search_sources',
                     arguments(request(queries=['compatibility']), files=[uid]))
    assert not result.get('error'), result
    hit = result['results'][0]
    args = start(uid, 'selective')
    args['documents'][0]['selections'] = [
        {'search_artifact_id': result['search_artifact_id'], 'result_id': hit['result_id']}]
    return args, result, hit


def test_search_selection_reads_original_context_and_passes_conditions_to_writer(agent, monkeypatch):
    from backend.util import document_drafts
    text = 'Approval policy.\n\nA completed compatibility assessment is required.\n\nAn unresolved failure prevents release.'
    uid = add_input(agent, monkeypatch, 'policy.txt', text.encode())
    args, search, hit = search_selection(agent, monkeypatch, uid)
    result = execute(agent, monkeypatch, 'read_documents', args)
    assert result['kind'] == 'source' and not result['has_more']
    assert all(paragraph in result['text'] for paragraph in text.split('\n\n'))
    assert result['displayed_range'] == {k: hit['read_more'][k] for k in ('start', 'end')}
    assert result['references'][0]['file_id'] == uid
    assert saved(search['search_artifact_id'])['kind'] == 'search_response'
    assert saved(result['artifact_id'])['kind'] == 'source'
    captured = []
    recommendation = 'Release only after a completed compatibility assessment; unresolved failures prevent release.'
    feedback = {'reference': result['artifact_id'], 'explanation': 'Scheduling is not a completed assessment.'}
    def writer(**kwargs):
        captured.append(kwargs)
        return document_drafts.MarkdownDraftResult(title='Release recommendation', markdown=recommendation,
            update_court_format=False, context_conflicts=[feedback])
    monkeypatch.setattr(document_drafts, 'write_document', writer)
    draft = execute(agent, monkeypatch, 'create_draft', {
        'instructions': 'Recheck the recommendation against the original conditions.',
        'material_ids': [result['artifact_id']], 'domain': 'general'})
    assert not draft.get('error'), draft
    assert 'unresolved failure prevents release' in json.dumps(captured[0]['materials'])
    assert saved(draft['artifact_id'])['draft']['markdown'] == recommendation
    assert draft['context_conflicts'] == [feedback]
    assert 'Scheduling' not in saved(draft['artifact_id'])['draft']['markdown']


def test_search_selection_context_paginates_without_claiming_unpresented_text(agent, monkeypatch):
    monkeypatch.setitem(current_app.config, 'DOCUMENT_READING_INPUT_TOKENS', 650)
    text = 'A compatibility assessment is required unless an existing approval applies. ' * 150
    uid = add_input(agent, monkeypatch, 'long-policy.txt', text.encode())
    args, _, _ = search_selection(agent, monkeypatch, uid)
    page = execute(agent, monkeypatch, 'read_documents', args)
    rid = page['reading_id']
    assert page['kind'] == 'source' and page['has_more']
    assert page['progress']['documents'][0]['requested_text_presented'] is False
    spans = []
    while True:
        assert page['budget']['estimated_source_tokens'] <= 650
        spans.append(page['displayed_range'])
        if not page['has_more']:
            break
        cursor = page['continuation_id']
        page = execute(agent, monkeypatch, 'read_documents', follow(rid, cursor))
        assert page == execute(agent, monkeypatch, 'read_documents', follow(rid, cursor))
        assert len(spans) < 60
    assert all(a['end'] == b['start'] for a, b in zip(spans, spans[1:]))
    assert spans[0]['start'] == 0 and spans[-1]['end'] == len(text)
    assert execute(agent, monkeypatch, 'read_documents', follow(rid))['documents'][0]['requested_text_presented']


@pytest.mark.parametrize('invalid', ['result', 'file', 'version', 'foreign'])
def test_invalid_search_selections_save_no_reading_session(agent, monkeypatch, invalid):
    from backend.models import WorkspaceRun
    from backend.util import workspace_service as service
    uid = add_input(agent, monkeypatch, 'policy.txt', b'A compatibility assessment is required.')
    args, search, _ = search_selection(agent, monkeypatch, uid)
    selection = args['documents'][0]['selections'][0]
    if invalid == 'result':
        selection['result_id'] = 'not-a-result'
    elif invalid == 'file':
        args['documents'][0]['file_id'] = next(item['file_id'] for item in
            json.loads(agent.data_json)['document_snapshot']['files'] if item['file_id'] != uid)
    else:
        artifact = db.session.get(AgentArtifact, search['search_artifact_id'])
        content = json.loads(artifact.content_json)
        owner = agent.id
        if invalid == 'version':
            content['response']['results'][0]['prepared_artifact_id'] = 'different-version'
        else:
            owner = 'unrelated-selection-run'
            db.session.add(WorkspaceRun(id=owner, user_id=1, chat_thread_id=2, status='completed',
                data_json='{}', payload_json='{}', draft_hash='unused', last_progress_at=service.now(),
                created_at=service.now(), updated_at=service.now(), deadline=service.now()))
            db.session.flush()
        selection['search_artifact_id'] = str(uuid.uuid4())
        db.session.add(AgentArtifact(id=selection['search_artifact_id'], run_id=owner, step_id=artifact.step_id,
            kind='search_response', content_json=json.dumps(content), created_at=service.now()))
        db.session.commit()
    before = len(reading.sessions(agent))
    result = execute(agent, monkeypatch, 'read_documents', args)
    assert result.get('error'), result
    assert len(reading.sessions(agent)) == before


def test_revision_budget_and_unseen_range_rejections_save_nothing(agent, monkeypatch):
    uid = file_id(agent)
    result = execute(agent, monkeypatch, 'read_documents', start(uid, 'selective'))
    version = result['documents'][0]['prepared_artifact_id']
    args = note(result['reading_id'], {'file_id': uid, 'prepared_artifact_id': version, 'start': 0, 'end': 2})
    rejected = execute(agent, monkeypatch, 'save_reading_notes', args)
    assert 'error' in rejected
    assert reading.latest_notes(agent)[0] is None
    args['entries'] = []
    args['brief'] = 'oversized ' * 1000
    monkeypatch.setitem(current_app.config, 'READING_NOTES_BRIEF_TOKENS', 200)
    assert 'error' in execute(agent, monkeypatch, 'save_reading_notes', args)
    assert reading.latest_notes(agent)[0] is None
    args['brief'] = 'Still not reviewed.'
    good = execute(agent, monkeypatch, 'save_reading_notes', args)
    assert good['revision'] == 1
    assert 'error' in execute(agent, monkeypatch, 'save_reading_notes', args)
    assert reading.latest_notes(agent)[1]['revision'] == 1


@pytest.mark.parametrize('change', [
    {'action': 'continue'}, {'continuation_id': 'mixed'}, {'documents': []},
    {'purpose': ' '}, {'action': 'status', 'documents': [], 'purpose': None, 'reading_id': 'r', 'continuation_id': ''},
])
def test_invalid_modes(change):
    args = start('file') | change
    with pytest.raises(ValueError):
        agent_tools.arguments('read_documents', args)


def test_new_tools_have_strict_provider_schemas():
    def check(node):
        if isinstance(node, dict):
            if node.get('type') == 'object':
                assert node['additionalProperties'] is False
                assert set(node['required']) == set(node['properties'])
            for value in node.values():
                check(value)
        elif isinstance(node, list):
            for value in node:
                check(value)
    for tool in agent_tools.definitions():
        if tool['name'] in {'read_documents', 'save_reading_notes'}:
            check(tool['parameters'])


def test_working_notes_survive_forced_compaction_without_crediting_hidden_text(context_row, monkeypatch):
    from backend.ai import token_budget
    from tests.test_agent_context import add_group, summary_provider, small_context_window, prepare, request_for, checkpoint
    row = context_row
    first = execute(row, monkeypatch, 'read_documents', start(file_id(row), 'selective'))
    args = note(first['reading_id'], {})
    args['entries'] = []
    saved_notes = execute(row, monkeypatch, 'save_reading_notes', args)
    head_before = db.session.get(AgentArtifact, saved_notes['artifact_id']).content_json
    # Original text returned but never presented to a successful controller call.
    doc = first['documents'][0]
    ref = {k: doc[k] for k in ('file_id', 'prepared_artifact_id')} | {'start': 0, 'end': 2}
    _, tools = add_group(row, [{'kind': 'source', 'text': 'large unread source ' * 16000, 'references': [ref]}])
    tools[0].summary_json = json.dumps({'source_references': [ref]})
    db.session.commit()
    summary_provider(monkeypatch, 'Reading notes are saved; the outstanding claim still needs verification.')
    monkeypatch.setitem(token_budget.CONTEXT_LIMITS, 'gpt-6-luna', small_context_window(row, headroom=5000))
    request = {**request_for(row), 'model': 'gpt-6-luna'}
    request.pop('max_output_tokens')
    items = prepare(row, request)
    assert checkpoint(row)
    assert '<reading_working_notes>' in json.dumps(items)
    assert args['brief'] in json.dumps(items)
    assert db.session.get(AgentArtifact, saved_notes['artifact_id']).content_json == head_before
    assert reading.presented_calls(row, items) == []
    assert reading.coverage_events(row)[1] == {}


def test_cursor_session_authorization_and_partial_completion(agent, monkeypatch):
    first = execute(agent, monkeypatch, 'read_documents', start(file_id(agent), 'selective'))
    second = execute(agent, monkeypatch, 'read_documents', start(file_id(agent), 'selective'))
    wrong = follow(second['reading_id'], first['documents'][0]['next_continuation_id'])
    result = execute(agent, monkeypatch, 'read_documents', wrong)
    assert result['error'] and 'another reading session' in result['message']
    unknown = execute(agent, monkeypatch, 'read_documents', follow(str(uuid.uuid4())))
    assert unknown['error']
    snapshot = json.loads(agent.data_json)['document_snapshot']
    text = reading.completion_text(agent, snapshot)
    assert 'Only selected passages were in scope.' in text
    full = execute(agent, monkeypatch, 'read_documents', start(file_id(agent)))
    # The tool has returned text, but no subsequent controller call has consumed it.
    assert 'Some requested text remained unread.' in reading.completion_text(agent, snapshot)
    source_session = db.session.get(AgentArtifact, full['reading_id'])
    stale = json.loads(source_session.content_json)
    stale['documents'][0]['prepared_artifact_id'] = 'stale'
    source_session.content_json = json.dumps(stale)
    db.session.commit()
    with pytest.raises(Exception, match='version changed'):
        reading.completion_text(agent, snapshot)


def test_notes_and_scope_reach_analysis_and_writer_without_becoming_evidence(agent, monkeypatch):
    from backend.util import document_drafts
    first = execute(agent, monkeypatch, 'read_documents', start(file_id(agent)))
    args = note(first['reading_id'], {})
    args['entries'] = []
    execute(agent, monkeypatch, 'save_reading_notes', args)
    prompts = []
    monkeypatch.setattr(base, 'chat_completion', lambda prompt, **kw: (prompts.append(prompt) or 'Qualified comparison.'))
    execute(agent, monkeypatch, 'analyze_material', {'instructions': 'Compare source support.',
        'material_ids': [first['artifact_id']], 'material_uses': []})
    assert args['brief'] in prompts[0]
    assert 'requested_text_presented' in prompts[0]
    assert 'not independent evidence' in prompts[0]
    assert first['artifact_id'] in prompts[0]
    writers = []
    monkeypatch.setattr(document_drafts, 'write_document', lambda **kw: (writers.append(kw) or
        document_drafts.MarkdownDraftResult(title='Correction', markdown='Qualified correction.', update_court_format=False)))
    execute(agent, monkeypatch, 'create_draft', {'instructions': 'Draft a correction for the identified issue.',
        'material_ids': [first['artifact_id']], 'material_uses': []})
    assert args['brief'] in writers[0]['instructions']
    assert writers[0]['materials'][0]['kind'] == 'source'
    assert len(writers[0]['materials']) == 1


def test_metadata_heavy_report_preserves_full_scope_and_gap_disclosure(agent, monkeypatch):
    uid = file_id(agent)
    monkeypatch.setitem(current_app.config, 'READING_NOTES_BRIEF_TOKENS', 200)
    args = start(uid, 'selective')
    args['documents'][0]['purpose'] = 'Important qualification. ' * 500
    result = execute(agent, monkeypatch, 'read_documents', args)
    assert result['documents_omitted'] == 1
    assert estimate_text_tokens(result) <= 200
    full = saved(result['report_artifact_id'])
    assert full['documents'][0]['purpose'] == args['documents'][0]['purpose']
    artifact = db.session.get(AgentArtifact, result['reading_id'])
    session = saved(result['reading_id'])
    session['documents'][0]['extraction'] = {'status': 'partial', 'gap_count': 2}
    artifact.content_json = json.dumps(session)
    db.session.commit()
    assert 'Some original content could not be extracted.' in reading.completion_text(
        agent, json.loads(agent.data_json)['document_snapshot'])


def test_completion_groups_reading_limits_and_keeps_questions_in_working_notes(agent, monkeypatch):
    questions = ['Which version applies?', 'Is the exhibit available?']
    execute(agent, monkeypatch, 'save_reading_notes', {'expected_revision': 0,
        'brief': 'Source review underway.', 'open_questions': questions, 'entries': []})
    uid = file_id(agent)
    for mode in ('selective', 'selective', 'full'):
        execute(agent, monkeypatch, 'read_documents', start(uid, mode))
    snapshot = json.loads(agent.data_json)['document_snapshot']
    sessions = reading.sessions(agent)
    filename = sessions[0][1]['documents'][0]['filename']
    for reading_id, session in sessions:
        session['documents'][0]['extraction'] = {'status': 'unverified', 'gap_count': 2}
        db.session.get(AgentArtifact, reading_id).content_json = json.dumps(session)
    db.session.commit()
    completion = reading.completion_text(agent, snapshot)
    assert f'- {filename}: Some requested text remained unread.' in completion
    assert f'- {filename}: Extraction completeness could not be verified.' in completion
    assert completion.count(filename) == 2
    assert completion.count('Some requested text remained unread.') == 1
    assert completion.count('Extraction completeness could not be verified.') == 1
    assert reading.notes_context(agent)['open_questions'] == questions
    assert 'Outstanding:' not in completion
    assert all(question not in completion for question in questions)
    assert 'requested text presented' not in completion and '2 gaps' not in completion


def test_reading_limitations_group_by_kind_deduplicate_names_and_cap_listing():
    def entry(name, status='unverified', mode='full', presented=True, chars=10):
        return [{'filename': name, 'characters': chars,
                 'extraction': {'status': status}, 'coverage_mode': mode,
                 'requested_text_presented': presented}]
    documents = {f'f{i}': entry(f'Doc {i}.pdf') for i in range(10)}
    documents['f5'][0]['requested_text_presented'] = False
    documents['duplicate'] = entry('Doc 0.pdf')
    documents['empty'] = entry('Empty.pdf', chars=0)
    assert reading._reading_limitation_lines(documents) == [
        '- Doc 0.pdf, Doc 1.pdf, Doc 2.pdf, Doc 3.pdf, Doc 4.pdf, Doc 5.pdf, Doc 6.pdf, '
        'Doc 7.pdf and 2 more: Extraction completeness could not be verified.',
        '- Doc 5.pdf: Some requested text remained unread.',
        '- Empty.pdf: No extracted text was available.',
    ]


def test_native_table_cell_references_survive_reading(agent, monkeypatch):
    import io
    from docx import Document
    doc = Document()
    doc.add_heading('Findings', level=1)
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = 'Claim'
    table.cell(0, 1).text = 'Qualified correction'
    data = io.BytesIO()
    doc.save(data)
    uid = add_input(agent, monkeypatch, 'findings.docx', data.getvalue())
    result = execute(agent, monkeypatch, 'read_documents', start(uid))
    cells = [b for b in result['blocks'] if b.get('table_id')]
    assert len({b['cell_id'] for b in cells}) == 2
    assert len({b['table_id'] for b in cells}) == 1
    assert all(b['start'] < b['end'] for b in cells)
    assert 'Qualified correction' in result['text']


def test_full_reading_visits_tail_condition_omitted_from_compact_navigation(agent, monkeypatch):
    from backend.models import DocumentPreparation, DocumentPreparedArtifact
    monkeypatch.setitem(current_app.config, 'DOCUMENT_READING_INPUT_TOKENS', 650)
    tail = 'Final condition: signed acceptance is required before any cutover.'
    source = '\n\n'.join([f'Background item {n}: ordinary operational history.' for n in range(90)] + [tail])
    uid = add_input(agent, monkeypatch, 'full-record.txt', source.encode())
    doc = DocumentPreparation.query.filter_by(id=uid).one()
    metadata = json.loads(db.session.get(DocumentPreparedArtifact, doc.artifact_id).result_json)
    assert metadata['summary_exhaustive'] is False
    assert tail not in metadata['detailed_digest']
    page = execute(agent, monkeypatch, 'read_documents', start(uid))
    texts, spans = [], []
    while True:
        assert not page.get('error'), page
        texts.append(page['text']); spans.append(page['displayed_range'])
        if not page['has_more']:
            break
        page = execute(agent, monkeypatch, 'read_documents', follow(page['reading_id'], page['continuation_id']))
        assert len(texts) < 50
    original = UploadedFiles.query.filter_by(unique_id=uid).one().content
    assert spans[0]['start'] == 0 and spans[-1]['end'] == len(original)
    assert all(a['end'] == b['start'] for a, b in zip(spans, spans[1:]))
    assert tail in '\n'.join(texts)
