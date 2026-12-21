"""Independent full agent loops on fresh SQL databases; providers/broker mocked."""
import copy
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from backend import agent_tasks as tasks
from backend.ai import base, agent_tools
from backend.database import db
from backend.models import WorkspaceRun, AgentArtifact, AgentStep, ConversationTurn
from backend.util import workspace_service as service, workspace_store, document_drafts
from backend.util import agent_catalogue, conversation_context
from backend.workspace import comparisons, routes, state as workspace_state
from tests.test_workspace_api import client, new_chat


@pytest.fixture
def comparison(client, monkeypatch):
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'offline-placeholder')
    monkeypatch.setenv('ZYX_SUBQ_KEY', 'offline-placeholder')
    monkeypatch.setattr(comparisons.start, 'apply_async', lambda **kwargs: None)
    monkeypatch.setattr(workspace_state, '_enqueue_brief_update', lambda *a, **k: pytest.fail('Comparison updated conversation brief'))
    chat = new_chat(client)
    data = {'query': 'Write a summary.', 'generator_models': ['openai-sol', 'deepseek-flash'],
            'run_id': 'wf_comparison'}
    url = '/api/workspace/conversations/' + chat['id']
    response = client.post(url + '/comparisons', json=data)
    assert response.status_code == 202, response.json
    assert all(g['ready'] is False for g in response.json['generators'])
    row = db.session.get(WorkspaceRun, response.json['run_id'])
    return SimpleNamespace(client=client, row=row, chat=chat, url=url, data=data)


def start(comparison):
    row = comparison.row
    comparisons.start.push_request(id=row.expected_task_id)
    try:
        result = comparisons.start.run(row.id)
    finally:
        comparisons.start.pop_request()
    db.session.expire_all()
    assert result == {'started': True}, result
    return comparisons.generators(row)


def tick(row):
    tasks.advance.push_request(id=row.expected_task_id)
    try:
        result = tasks.advance.run(row.id)
    finally:
        tasks.advance.pop_request()
    db.session.expire_all()
    return result


def choose(monkeypatch, name, arguments):
    def response(request):
        return SimpleNamespace(model_dump=lambda **kwargs: {'output': [{
            'type': 'function_call', 'name': name, 'call_id': 'call_test',
            'arguments': json.dumps(arguments)}]})
    monkeypatch.setattr(base, 'responses_completion', response)


def operation(row, monkeypatch, name, arguments):
    choose(monkeypatch, name, arguments)
    outcome = tick(row)
    assert outcome == {'continued': True}, row.error_message
    return tick(row)


def finish(row, monkeypatch, response='Finished'):
    result = operation(row, monkeypatch, 'complete_task', {'response': response, 'candidate_id': None})
    assert result == {'completed': True}, result


def test_generator_completion_assembles_same_call_response_parts(comparison, monkeypatch):
    a, b = start(comparison)
    parts = [{'key': 'result', 'text': '**Result:** saved.\n\n'}, {'key': 'next', 'text': 'Review the qualification.'}]
    assert operation(a, monkeypatch, 'complete_task', {'response': None, 'response_parts': parts,
        'candidate_id': None}) == {'completed': True}
    assert json.loads(a.result_json)['response'] == ''.join(p['text'] for p in parts)
    finish(b, monkeypatch, 'Peer result.')


def test_generator_provider_deadline_is_recoverable_without_publication(comparison, monkeypatch):
    generator, _ = start(comparison)
    calls = []

    def timeout(**kwargs):
        calls.append(1)
        raise base.ProviderDeadlineExceeded('Writer budget exhausted.', operation='chat_completion_parse',
                                            elapsed=300.0, attempts=1)

    monkeypatch.setattr(document_drafts, 'write_document', timeout)
    assert operation(generator, monkeypatch, 'create_draft', {
        'instructions': 'Write the requested summary.', 'domain': 'general', 'material_ids': []}) == {'continued': True}
    step = tasks.steps(generator).filter_by(kind='tool').order_by(None).order_by(AgentStep.sequence.desc()).first()
    result = json.loads(step.result_json)
    assert result['code'] == 'provider_deadline_exceeded' and result['retryable']
    assert result['diagnostics']['attempts'][0]['stage'] == 'provider_execution'
    assert len(calls) == 1 and generator.status == 'running'
    assert AgentArtifact.query.filter_by(run_id=generator.id, kind='draft').count() == 0
    assert ConversationTurn.query.filter_by(run_id=generator.id).count() == 0


def test_atomic_admission_replay_and_single_model_exclusion(comparison):
    c = comparison
    assert 'backend.workspace.comparisons' in c.client.application.config['CELERY']['include']
    assert WorkspaceRun.query.count() == 3
    assert len(comparisons.generators(c.row)) == 2
    assert all(g.status == 'pending' and g.active_chat_thread_id is None for g in comparisons.generators(c.row))
    assert c.client.post(c.url + '/comparisons', json=c.data).status_code == 202
    assert WorkspaceRun.query.count() == 3
    for changed in ({'generator_models': ['openai-sol', 'subq-savant']}, {'query': 'Different'}):
        assert c.client.post(c.url + '/comparisons', json={**c.data, **changed}).status_code == 400
    assert c.client.post(c.url + '/runs', json={'query': 'Another prompt'}).status_code == 400
    assert c.client.post(c.url + '/runs', json={**c.data, 'model_selection': 'openai-sol'}).status_code == 400
    view = c.client.get(c.url).json
    assert [(item['query'], item['response']) for item in view['history']] == [(c.data['query'], None)]
    assert ConversationTurn.query.count() == 0
    assert view['active_run']['comparison'] is True


def test_completed_comparison_survives_conversation_reload(comparison, monkeypatch):
    c = comparison
    a, b = start(c)
    finish(a, monkeypatch, 'A answer')
    finish(b, monkeypatch, 'B answer')
    view = c.client.get(c.url).json
    assert view['active_run'] is None
    assert [(item['query'], item['response']) for item in view['history']] == [(c.data['query'], None)]
    assert view['pending_comparison_id'] == c.row.id
    db.session.expire_all()
    row = db.session.get(WorkspaceRun, c.row.id)
    assert view['comparisons'] == [{
        'run_id': row.id, 'status': 'completed', 'phase': row.phase,
        'models': ['openai-sol', 'deepseek-flash'],
        'created_at': row.created_at.isoformat(),
        'selection': None, 'decision_required': True}]
    detail = c.client.get(f'/api/workspace/comparisons/{row.id}').json
    assert detail['successful'] is True and len(detail['generators']) == 2
    assert detail['selection'] is None


def give_draft(row, markdown='# Chosen draft'):
    step = AgentStep.query.filter_by(run_id=row.id).first()
    artifact = AgentArtifact(
        id='cand-' + row.id, run_id=row.id, step_id=step.id, kind='draft',
        content_json=service.encode({'draft': {
            'title': 'Chosen', 'format_version': 2, 'source_format': 'markdown',
            'markdown': markdown, 'revision_id': 'cand-' + row.id}}),
        created_at=service.now())
    db.session.add(artifact)
    result = json.loads(row.result_json)
    result['candidate_id'] = artifact.id
    result['text'] = json.loads(artifact.content_json)['draft']
    row.result_json = service.encode(result)
    db.session.commit()


def test_select_adopts_draft_blocks_submissions_and_is_immutable(comparison, monkeypatch):
    c = comparison
    a, b = start(c)
    finish(a, monkeypatch, 'A answer')
    finish(b, monkeypatch, 'B answer')
    give_draft(a)
    blocked = c.client.post(c.url + '/runs', json={'query': 'Next', 'run_id': 'wf_blocked'})
    assert blocked.status_code == 409
    assert blocked.json == {'code': 'comparison_decision_required', 'comparison_id': c.row.id,
                            'msg': 'Choose a final Output or discard this comparison first.'}
    assert c.client.post(c.url + '/comparisons', json={**c.data, 'run_id': 'wf_blocked_cmp'}).status_code == 409
    view = c.client.get(c.url).json
    document_url = '/api/workspace/documents/' + view['document_id']
    assert c.client.patch(document_url, json={
        'draft': view['document'], 'expected_version': view['document_version']}).status_code == 409
    selected = c.client.post(f'/api/workspace/comparisons/{c.row.id}/select',
                             json={'generator_run_id': a.id})
    assert selected.status_code == 200, selected.json
    assert selected.json['selection']['kind'] == 'adopted'
    assert selected.json['selection']['generator_run_id'] == a.id
    assert selected.json['selection']['draft_version'] == view['document_version'] + 1
    restored = c.client.get(c.url).json
    assert restored['pending_comparison_id'] is None
    assert restored['document']['markdown'] == '# Chosen draft'
    assert restored['document_version'] == view['document_version'] + 1
    assert len(restored['history']) == 1 and restored['history'][0]['response'] == 'A answer'
    meta = restored['history'][0]['metadata']
    assert meta['adopted_generator_run_id'] == a.id and meta['output_run_id'] == a.id
    assert meta['draft_version'] == restored['document_version']
    again = c.client.post(f'/api/workspace/comparisons/{c.row.id}/select',
                          json={'generator_run_id': a.id})
    assert again.status_code == 200
    assert len(c.client.get(c.url).json['history']) == 1
    assert c.client.post(f'/api/workspace/comparisons/{c.row.id}/select',
                         json={'generator_run_id': b.id}).status_code == 409
    assert c.client.post(f'/api/workspace/comparisons/{c.row.id}/discard').status_code == 409
    assert c.client.post(c.url + '/runs', json={'query': 'Next', 'run_id': 'wf_after'}).status_code == 202


def test_select_response_only_and_discard_leave_output_unchanged(comparison, monkeypatch):
    c = comparison
    a, b = start(c)
    finish(a, monkeypatch, 'Only response')
    finish(b, monkeypatch, 'B response')
    before = c.client.get(c.url).json
    selected = c.client.post(f'/api/workspace/comparisons/{c.row.id}/select',
                             json={'generator_run_id': a.id})
    assert selected.status_code == 200, selected.json
    assert selected.json['selection']['draft_version'] == before['document_version']
    restored = c.client.get(c.url).json
    assert restored['document_version'] == before['document_version']
    assert restored['document'] == before['document']
    assert len(restored['history']) == 1 and restored['history'][0]['response'] == 'Only response'
    assert restored['history'][0]['metadata']['candidate_id'] is None


def test_discard_finishes_comparison_without_adoption(comparison, monkeypatch):
    c = comparison
    a, b = start(c)
    finish(a, monkeypatch, 'A answer')
    finish(b, monkeypatch, 'B answer')
    before = c.client.get(c.url).json
    discarded = c.client.post(f'/api/workspace/comparisons/{c.row.id}/discard')
    assert discarded.status_code == 200
    assert discarded.json['selection']['kind'] == 'discarded'
    assert c.client.post(f'/api/workspace/comparisons/{c.row.id}/discard').status_code == 200
    assert c.client.post(f'/api/workspace/comparisons/{c.row.id}/select',
                         json={'generator_run_id': a.id}).status_code == 409
    restored = c.client.get(c.url).json
    assert restored['pending_comparison_id'] is None
    assert [(item['query'], item['response']) for item in restored['history']] == [(c.data['query'], None)]
    assert restored['document_version'] == before['document_version']
    assert restored['comparisons'][0]['selection']['kind'] == 'discarded'


def test_output_changed_during_comparison_requires_discard(comparison, monkeypatch):
    c = comparison
    a, b = start(c)
    view = c.client.get(c.url).json
    document_url = '/api/workspace/documents/' + view['document_id']
    changed = c.client.patch(document_url, json={
        'draft': {**view['document'], 'markdown': '# Edited while running'},
        'expected_version': view['document_version']})
    assert changed.status_code == 200
    finish(a, monkeypatch, 'A answer')
    finish(b, monkeypatch, 'B answer')
    give_draft(a)
    conflict = c.client.post(f'/api/workspace/comparisons/{c.row.id}/select',
                             json={'generator_run_id': a.id})
    assert conflict.status_code == 409
    assert conflict.json['code'] == 'comparison_output_changed'
    assert c.client.post(f'/api/workspace/comparisons/{c.row.id}/discard').status_code == 200
    assert c.client.get(c.url).json['document']['markdown'] == '# Edited while running'


def test_failed_judge_comparison_with_both_generators_can_select(comparison, monkeypatch):
    c = comparison
    a, b = start(c)
    finish(a, monkeypatch, 'A answer')
    finish(b, monkeypatch, 'B answer')
    row = db.session.get(WorkspaceRun, c.row.id)
    row.status = 'failed'
    db.session.commit()
    assert c.client.get(c.url).json['pending_comparison_id'] == row.id
    selected = c.client.post(f'/api/workspace/comparisons/{row.id}/select',
                             json={'generator_run_id': b.id})
    assert selected.status_code == 200, selected.json
    assert selected.json['selection']['generator_run_id'] == b.id


def test_same_saved_start_and_independent_full_draft_loops(comparison, monkeypatch):
    c = comparison
    original = workspace_store.load(c.row.chat_thread_id)['draft']
    # Change live project context after admission: both initial inputs stay frozen.
    a, b = start(c)
    initial_a = json.loads(a.payload_json)
    assert initial_a == json.loads(b.payload_json)
    table_a = json.loads(a.data_json)['model_settings']
    table_b = json.loads(b.data_json)['model_settings']
    assert table_a['roles']['controller']['model'] != table_b['roles']['controller']['model']
    for role in ('preparation', 'research', 'search', 'utility', 'court_format'):
        assert table_a['roles'][role] == table_b['roles'][role]
    monkeypatch.setattr(base, 'chat_completion_parse', lambda prompt, schema, **kw: schema(
        explicit_editor_write_requested=True, explicit_editor_change_prohibited=False,
        source_preservation_requested=False, reason='User requests a draft.', supporting_wording='Write a summary.'))
    monkeypatch.setattr(document_drafts, 'write_document', lambda **kw: document_drafts.MarkdownDraftResult(
        title=kw['model'], markdown='Result from ' + kw['model'], update_court_format=False))
    # Interleave the two models' steps as concurrent workers would.
    choose(monkeypatch, 'create_draft', {'instructions': 'Write a summary', 'material_ids': [], 'domain': 'general'})
    assert tick(a) == tick(b) == {'continued': True}
    assert tick(a) == tick(b) == {'continued': True}
    a_head = json.loads(a.payload_json)['agent_context']['working_candidate_id']
    b_head = json.loads(b.payload_json)['agent_context']['working_candidate_id']
    assert a_head != b_head
    before_b = b.payload_json
    assert operation(a, monkeypatch, 'complete_task', {'response': 'A answer', 'candidate_id': 'working_draft'}) == {'completed': True}
    assert b.payload_json == before_b
    assert c.row.status == 'running'
    assert operation(b, monkeypatch, 'complete_task', {'response': 'B answer', 'candidate_id': 'working_draft'}) == {'completed': True}
    assert comparisons.status(c.row)['status'] == 'completed'
    assert workspace_store.load(c.row.chat_thread_id)['draft'] == original
    assert ConversationTurn.query.count() == 0
    assert json.loads(a.result_json)['text'] != json.loads(b.result_json)['text']
    assert [item['query'] for item in c.client.get(c.url).json['history']] == [c.data['query']]
    output = c.client.get(f'/api/workspace/comparisons/{c.row.id}/generators/{a.id}/output')
    assert output.status_code == 200 and output.json['result']['candidate_id'] == a_head
    # A late delivery of completed work does not publish it or call a model.
    assert tick(a) == {'stale': True}


@pytest.mark.parametrize('remove_source', [False, True], ids=['as-reviewed', 'source-removed'])
def test_reviewed_comparison_draft_can_only_be_adopted_with_its_saved_acceptance(comparison, monkeypatch, remove_source):
    import io
    from werkzeug.datastructures import FileStorage
    from backend import document_preparation_tasks as preparation_tasks
    from backend.util import document_preparation as preparation, preparation_summary
    from backend.util.attachment_parser import manifest_from_blocks
    from tests.test_document_preparation import prepared_provider

    c = comparison
    comparisons.stop(c.row, cancelled=True)
    monkeypatch.setitem(c.client.application.config, 'WORKSPACE_SAVED_DRAFT_REVIEW', True)
    source = 'The release was reverted.'
    monkeypatch.setattr(preparation_tasks.prepare_document, 'apply_async', lambda **kw: None)
    monkeypatch.setattr(preparation_tasks, 'parse_attachment', lambda *a, **kw: manifest_from_blocks([{'text': source}]))
    monkeypatch.setattr(preparation_summary, '_call', prepared_provider)
    group = preparation.admit_group(1, 'chat', c.chat['id'], 'comparison-reviewed-source', [
        {'client_upload_id': 'source', 'filename': 'incident.txt', 'file_size': len(source)}])
    entry = preparation.stage_transfer(preparation.owned_group(group['group_id'], 1), 'source',
        FileStorage(stream=io.BytesIO(source.encode()), filename='incident.txt'))
    for _ in range(100):
        outcome = preparation_tasks.prepare_document.run(entry['document_id'], entry['generation'])
        if not outcome.get('continuing'):
            break
    assert outcome['ok']
    response = c.client.post(c.url + '/comparisons', json={**c.data, 'run_id': 'wf_reviewed_comparison',
        'promptAttachments': [{'file_id': entry['document_id'], 'filename': 'incident.txt'}]})
    assert response.status_code == 202, response.json
    c.row = db.session.get(WorkspaceRun, response.json['run_id'])
    a, b = start(c)

    assert operation(a, monkeypatch, 'read_sources', {'artifact_id': None, 'start': 0, 'end': None,
        'ranges': [{'file_id': entry['document_id'], 'start': 0, 'end': len(source)}]}) == {'continued': True}
    passage = AgentArtifact.query.filter_by(run_id=a.id, kind='source').one()
    markdown = f'# Incident summary\n\n{source}'
    monkeypatch.setattr(document_drafts, 'write_document', lambda **kw: document_drafts.MarkdownDraftResult(
        title='Incident summary', markdown=markdown, update_court_format=False))
    assert operation(a, monkeypatch, 'create_draft', {'instructions': 'Draft the incident summary.',
        'material_ids': [passage.id], 'domain': 'general'}) == {'continued': True}

    def parse(prompt, schema, **options):
        if schema is tasks.EditorWriteCheck:
            return schema(explicit_editor_write_requested=True, explicit_editor_change_prohibited=False,
                          source_preservation_requested=False, reason='The user requests a summary.',
                          supporting_wording='Write a summary.')
        evidence, = json.loads(prompt.rsplit('Original evidence:\n', 1)[1])
        assert evidence['text'] == source and 'original_artifact_ids' not in evidence
        return schema.model_validate({'delivery': 'draft', 'summary': 'The source confirms the reversal.',
            'findings': [{'previous_finding_id': None, 'issue': 'Release outcome', 'draft_excerpt': source,
                          'basis': 'original_source', 'assignment_excerpt': None,
                          'evidence_ids': [evidence['artifact_id']], 'outcome': 'supported',
                          'explanation': 'The record confirms that the release was reverted.', 'missing_evidence': None}]})

    monkeypatch.setattr(base, 'chat_completion_parse', parse)
    assert operation(a, monkeypatch, 'analyze_material', {'mode': 'saved_draft_review',
        'target_ids': ['working_draft'], 'material_ids': [],
        'instructions': 'Review the incident summary.', 'domain': 'general'}) == {'continued': True}
    review = json.loads(tasks.steps(a).filter_by(name='analyze_material').one().result_json)
    assert review.get('kind') == 'draft_review', review
    assert operation(a, monkeypatch, 'complete_task', {'response': 'The summary is ready.',
        'candidate_id': 'working_draft', 'draft_review_id': review['artifact_id']}) == {'completed': True}
    finish(b, monkeypatch, 'Saved internal peer result')
    assert comparisons.status(c.row)['status'] == 'completed' and ConversationTurn.query.count() == 0

    accepted = json.loads(a.result_json)
    assert accepted['draft_review']['review_id'] == review['artifact_id']
    a.result_json = service.encode({key: value for key, value in accepted.items() if key != 'draft_review'})
    db.session.commit()
    endpoint = f'/api/workspace/comparisons/{c.row.id}/select'
    rejected = c.client.post(endpoint, json={'generator_run_id': a.id})
    assert rejected.status_code == 409 and rejected.json['code'] == 'draft_review_invalid'
    assert ConversationTurn.query.count() == 0

    a.result_json = service.encode(accepted)
    db.session.commit()
    original = workspace_store.load(c.row.chat_thread_id)['draft']
    if remove_source:
        removal = c.client.delete(f"/api/workspace/sources/{entry['document_id']}")
        assert removal.status_code == 200, removal.json
    result = c.client.post(endpoint, json={'generator_run_id': a.id})
    if remove_source:
        assert result.status_code == 409 and result.json['code'] == 'draft_review_invalid'
        assert workspace_store.load(c.row.chat_thread_id)['draft'] == original
        assert ConversationTurn.query.count() == 0
        return
    assert result.status_code == 200, result.json
    view = c.client.get(c.url).json
    assert view['document']['markdown'] == markdown
    assert view['history'][-1]['metadata']['draft_review'] == accepted['draft_review']


@pytest.mark.parametrize('drop_finding', [False, True], ids=['accounted-correction', 'rejected-omission'])
def test_generator_review_correction_preserves_findings_and_retry_bound(comparison, monkeypatch, drop_finding):
    from backend.util import draft_review
    a, b = start(comparison)
    markdown = '# Outline\n\nA requested outline.'
    monkeypatch.setattr(document_drafts, 'write_document', lambda **kwargs:
        document_drafts.MarkdownDraftResult(title='Outline', markdown=markdown, update_court_format=False))
    assert operation(a, monkeypatch, 'create_draft', {'instructions': 'Save the requested outline.',
        'material_ids': [], 'domain': 'general'}) == {'continued': True}
    calls = []
    def parse(prompt, schema, **kwargs):
        if schema is tasks.EditorWriteCheck:
            return schema(explicit_editor_write_requested=True, explicit_editor_change_prohibited=False,
                source_preservation_requested=False, reason='The user requests a summary.', supporting_wording='Write a summary.')
        calls.append(prompt)
        finding = {'previous_finding_id': None, 'issue': 'Outline scope', 'draft_excerpt': 'A requested outline.',
            'basis': 'draft_structure', 'assignment_excerpt': None,
            'evidence_ids': [], 'outcome': 'not_applicable',
            'explanation': 'The outline has no substantive source-based assertion.', 'missing_evidence': None}
        value = {'delivery': 'draft', 'summary': 'Checked the outline.', 'findings': [finding],
                 'correction_dispositions': []}
        if len(calls) == 1:
            value['findings'] = [{**finding, 'evidence_ids': ['not-supplied']},
                                {**finding, 'issue': 'Title scope'}]
            return draft_review.ReviewResult.model_validate(value)
        value['correction_dispositions'] = [{'rejected_finding_index': 0, 'outcome': 'corrected',
            'finding_index': 0, 'reason': 'Removed the invalid reference from this non-source-based check.'}]
        if not drop_finding:
            value['findings'].append({**finding, 'issue': 'Title scope'})
            value['correction_dispositions'].append({'rejected_finding_index': 1, 'outcome': 'retained',
                'finding_index': 1, 'reason': 'The finding is unchanged.'})
        return schema.model_validate(value)
    monkeypatch.setattr(base, 'chat_completion_parse', parse)
    review_args = {'mode': 'saved_draft_review', 'target_ids': ['working_draft'], 'material_ids': [],
                  'instructions': 'Review the outline.', 'domain': 'general'}
    for _ in range(2):
        assert operation(a, monkeypatch, 'analyze_material', review_args) == {'continued': True}
    review_step = tasks.steps(a).filter_by(name='analyze_material').order_by(None).order_by(AgentStep.sequence.desc()).first()
    result = json.loads(review_step.result_json)
    assert len(calls) == 2 and ConversationTurn.query.count() == 0
    if drop_finding:
        assert result['code'] == 'review_missing_correction_dispositions'
        assert not result['retryable']
        assert AgentArtifact.query.filter_by(run_id=a.id, kind='draft_review').count() == 0
        assert operation(a, monkeypatch, 'analyze_material', review_args) == {'continued': True}
        assert len(calls) == 2
    else:
        assert result['kind'] == 'draft_review' and len(result['correction_dispositions']) == 2
    assert operation(a, monkeypatch, 'complete_task', {'candidate_id': 'working_draft',
        'response': 'Saved the outline; optional review did not finish.' if drop_finding else 'Saved the reviewed outline.',
        'draft_review_id': None if drop_finding else result['artifact_id']}) == {'completed': True}
    finish(b, monkeypatch)
    assert comparisons.status(comparison.row)['status'] == 'completed'
    assert ConversationTurn.query.count() == 0
    assert tasks.steps(a).filter_by(name='create_draft').count() == 1
    assert tasks.steps(a).filter_by(name='complete_task').count() == 1


def test_starting_output_is_saved_before_workers_start(comparison):
    saved = json.loads(comparison.row.data_json)['_comparison_start']['state']['draft']
    document = workspace_store.document_for_chat(comparison.row.chat_thread_id)
    document.draft_json = json.dumps({'title': 'Changed later', 'sections': []})
    db.session.commit()
    a, b = start(comparison)
    assert json.loads(a.payload_json)['agent_context']['state']['draft'] == saved
    assert json.loads(b.payload_json)['agent_context']['state']['draft'] == saved


def test_completed_generator_files_and_research_are_not_readable_by_peer(comparison, monkeypatch):
    from backend.domains.legal import authority_research
    a, b = start(comparison)
    assert operation(a, monkeypatch, 'list_documents', {}) == {'continued': True}
    step = tasks.steps(a).filter_by(kind='tool').order_by(None).order_by(AgentStep.sequence.desc()).first()
    file = AgentArtifact(id='private-file', run_id=a.id, step_id=step.id, kind='derived_file',
        content_json=json.dumps({'filename': 'private.csv', 'file_size': 1, 'sha256': 'x'}), created_at=service.now())
    research = AgentArtifact(id='private-research', run_id=a.id, step_id=step.id, kind='authority_research',
        content_json=json.dumps({'kind': 'authority_research', 'sources': [], 'authorities': []}), created_at=service.now())
    db.session.add_all([file, research]);db.session.commit()
    finish(a, monkeypatch)
    assert agent_catalogue.generated_files(b) == []
    assert authority_research.catalogue(b) == []
    ops = agent_tools.Operations(b, tasks.add_step(b, 'tool', 'read_sources'), SimpleNamespace())
    assert ops._prior_generated_file(file.id) is None
    with pytest.raises(ValueError):
        authority_research.resolve_artifact(ops, research.id)
    assert a.id not in comparisons.visible_run_ids(b)
    assert a.id in comparisons.visible_run_ids(a)


def test_chosen_s1_and_s2_research_are_readable_in_s3_and_normal_tasks(comparison, monkeypatch):
    from backend.domains.legal import authority_research
    c = comparison
    a, b = start(c)
    finish(a, monkeypatch, 'S1 A')
    finish(b, monkeypatch, 'S1 B')
    step = tasks.steps(a).first()
    records = [AgentArtifact(id='chosen-s1-' + kind, run_id=a.id, step_id=step.id,
        kind=kind, content_json=json.dumps({'sources': [], 'authorities': []}),
        created_at=service.now()) for kind in ('authority_research', 'authority_source')]
    db.session.add_all(records); db.session.commit()
    assert c.client.post(f'/api/workspace/comparisons/{c.row.id}/select',
                         json={'generator_run_id': a.id}).status_code == 200

    def next_comparison(uid):
        response = c.client.post(c.url + '/comparisons', json={**c.data, 'run_id': uid})
        assert response.status_code == 202, response.json
        row = db.session.get(WorkspaceRun, response.json['run_id'])
        return row, start(SimpleNamespace(row=row))

    second, (d, e) = next_comparison('wf_second')
    finish(d, monkeypatch, 'S2 A')
    finish(e, monkeypatch, 'S2 B')
    assert c.client.post(f'/api/workspace/comparisons/{second.id}/select',
                         json={'generator_run_id': e.id}).status_code == 200
    third, (f, g) = next_comparison('wf_third')
    for reader in (f, g):
        assert {a.id, e.id} <= set(comparisons.details(reader)['prior_run_ids'])
        assert {a.id, e.id} <= set(comparisons.visible_run_ids(reader))
        assert all(comparisons.can_read_run(reader, chosen) for chosen in (a, e))
        assert all(not comparisons.can_read_run(reader, blocked) for blocked in (b, d, second, c.row))
        ops = SimpleNamespace(row=reader)
        for record in records:
            assert authority_research.resolve_artifact(ops, record.id) == json.loads(record.content_json)
        assert 'chosen-s1-authority_research' in json.dumps(authority_research.catalogue(reader))
        with monkeypatch.context() as patch:
            patch.setattr(authority_research, 'validate_snapshot',
                          lambda *args: (_ for _ in ()).throw(ValueError('Changed document version')))
            with pytest.raises(ValueError, match='Changed document version'):
                authority_research.resolve_artifact(ops, records[0].id)
    assert not comparisons.can_read_run(f, g)
    # A later adoption cannot expand an earlier generator's saved context.
    assert not comparisons.can_read_run(b, a)
    assert e.id not in comparisons.visible_run_ids(d)
    finish(f, monkeypatch)
    finish(g, monkeypatch)
    assert c.client.post(f'/api/workspace/comparisons/{third.id}/discard').status_code == 200
    normal = c.client.post(c.url + '/runs', json={'run_id': 'wf_normal_chosen', 'query': 'Continue normally'})
    assert normal.status_code == 202, normal.json
    reader = db.session.get(WorkspaceRun, normal.json['run_id'])
    assert {a.id, e.id} <= set(comparisons.visible_run_ids(reader))
    assert all(not comparisons.can_read_run(reader, blocked) for blocked in (b, d, f, g))
    assert not comparisons.can_read_run(SimpleNamespace(
        user_id=reader.user_id, chat_thread_id=reader.chat_thread_id + 1), a)
    assert not comparisons.can_read_run(SimpleNamespace(
        user_id=reader.user_id + 1, chat_thread_id=reader.chat_thread_id), a)
    monkeypatch.setattr(workspace_state, '_enqueue_brief_update', lambda *args, **kwargs: None)
    finish(reader, monkeypatch, 'Normal continuation')
    assert ConversationTurn.query.filter_by(chat_thread_id=reader.chat_thread_id).count() == 3


def test_independent_questions_reload_and_resume(comparison, monkeypatch):
    c = comparison
    a, b = start(c)
    assert operation(a, monkeypatch, 'request_user_input', {'question': 'A question?', 'options': ['Yes', 'No']}) == {'awaiting_confirmation': True}
    assert b.status == 'running'
    finish(b, monkeypatch)
    assert comparisons.status(c.row)['status'] == 'awaiting_user_confirmation'
    assert not comparisons.status(c.row)['successful']
    assert c.client.get(f'/api/workspace/comparisons/{c.row.id}').json['generators'][0]['status'] == 'awaiting_user_confirmation'
    response = c.client.post(f'/api/workspace/comparisons/{c.row.id}/generators/{a.id}/confirm', json={'decision': {'answer': 'Yes'}})
    assert response.status_code == 200, response.json
    assert a.status == 'running' and b.status == 'completed'
    assert tasks.steps(b).filter_by(name='request_user_input').count() == 0
    finish(a, monkeypatch)
    assert comparisons.status(c.row)['successful']


def test_failure_and_retry_preserve_completed_peer_and_successful_steps(comparison, monkeypatch):
    c = comparison
    a, b = start(c)
    finish(b, monkeypatch, 'Preserved B')
    original_b = b.result_json
    assert operation(a, monkeypatch, 'list_documents', {}) == {'continued': True}
    saved = tasks.steps(a).filter_by(kind='tool').first()
    interrupted = tasks.add_step(a, 'model', 'choose_next_action');interrupted.state = 'running'
    db.session.commit()
    service.stop(a, 'Interrupted')
    assert c.row.status == 'failed'
    response = c.client.post(f'/api/workspace/comparisons/{c.row.id}/generators/{a.id}/retry')
    assert response.status_code == 200, response.json
    assert saved.state == 'ready' and interrupted.state == 'queued'
    assert b.result_json == original_b and b.status == 'completed'
    assert c.row.active_chat_thread_id == a.chat_thread_id and a.active_chat_thread_id is None
    finish(a, monkeypatch)
    assert comparisons.status(c.row)['successful']


def test_whole_cancellation_retains_completed_work_and_rejects_late_writes(comparison, monkeypatch):
    c = comparison
    a, b = start(c)
    finish(a, monkeypatch, 'Saved A')
    token = tasks.claim_workflow(b.id, task_id=b.expected_task_id)
    assert token
    response = c.client.post(f'/api/workspace/comparisons/{c.row.id}/cancel')
    assert response.status_code == 200 and response.json['status'] == 'cancelled'
    assert a.status == 'completed' and json.loads(a.result_json)['response'] == 'Saved A'
    assert b.status == 'cancelled'
    with service.execution(b.id, token), pytest.raises(service.WorkflowStopped):
        service.validate_execution(lock=True)
    db.session.rollback()
    assert c.client.post(f'/api/workspace/comparisons/{c.row.id}/generators/{b.id}/retry').status_code == 400


def test_cancel_before_start_and_stale_start_delivery(comparison):
    c = comparison
    task_id = c.row.expected_task_id
    assert c.client.post(f'/api/workspace/comparisons/{c.row.id}/cancel').json['status'] == 'cancelled'
    comparisons.start.push_request(id=task_id)
    try:
        assert comparisons.start.run(c.row.id) == {'stale': True}
    finally:
        comparisons.start.pop_request()
    assert all(g.status == 'cancelled' for g in comparisons.generators(c.row))
    history = c.client.get(c.url).json['history']
    assert [(item['query'], item['status'], item['response']) for item in history] == [(c.data['query'], 'cancelled', None)]


def test_api_ownership_and_membership(comparison, monkeypatch):
    c = comparison
    a, _ = start(c)
    assert c.client.get(f'/api/workspace/comparisons/{c.row.id}/generators/wf_foreign/output').status_code == 404
    monkeypatch.setattr(routes, 'current_user', SimpleNamespace(id=2))
    assert c.client.get(f'/api/workspace/comparisons/{c.row.id}').status_code == 404
    assert c.client.get(f'/api/workspace/comparisons/{c.row.id}/generators/{a.id}/output').status_code == 404


def test_both_model_calls_can_be_in_progress_at_the_same_time(comparison, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    c = comparison
    app = c.client.application
    a, b = start(c)
    ids = [a.id, b.id]
    barrier = Barrier(2)

    def response(request):
        barrier.wait(timeout=15)
        return SimpleNamespace(model_dump=lambda **kwargs: {'output': [{
            'type': 'function_call', 'name': 'complete_task', 'call_id': 'parallel_call',
            'arguments': json.dumps({'response': request['model'], 'candidate_id': None})}]})

    monkeypatch.setattr(base, 'responses_completion', response)

    def advance(uid):
        with app.app_context():
            row = db.session.get(WorkspaceRun, uid)
            assert tick(row) == {'continued': True}
            assert tick(row) == {'completed': True}
            return row.status

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(advance, ids)) == ['completed', 'completed']
    db.session.expire_all()
    assert comparisons.status(c.row)['successful']
    assert ConversationTurn.query.count() == 0


def test_failed_preparation_can_be_retried_without_changing_starting_information(comparison, monkeypatch):
    c = comparison
    original = json.loads(c.row.data_json)['_comparison_start']
    service.stop(c.row, 'Preparation interrupted')
    assert c.row.status == 'failed'
    history = c.client.get(c.url).json['history']
    assert [(item['query'], item['status'], item['response']) for item in history] == [(c.data['query'], 'failed', None)]
    response = c.client.post(f'/api/workspace/comparisons/{c.row.id}/retry')
    assert response.status_code == 200, response.json
    a, b = start(c)
    assert json.loads(c.row.data_json)['_comparison_start'] == original
    assert json.loads(a.payload_json) == json.loads(b.payload_json)


def test_late_preparation_failure_does_not_stop_started_generators(comparison):
    task_id = comparison.row.expected_task_id
    a, b = start(comparison)
    assert comparison.row.expected_task_id is None
    assert service.fail_task(task_id, 'Old failure') is False
    assert a.status == b.status == 'running'


def test_both_questions_are_separate_and_answering_one_does_not_resume_other(comparison, monkeypatch):
    c = comparison
    a, b = start(c)
    for row, question in [(a, 'Question from A?'), (b, 'Question from B?')]:
        assert operation(row, monkeypatch, 'request_user_input', {'question': question, 'options': []}) == {'awaiting_confirmation': True}
    assert c.row.status == 'awaiting_user_confirmation'
    response = c.client.post(f'/api/workspace/comparisons/{c.row.id}/generators/{a.id}/confirm', json={'decision': {'answer': 'A only'}})
    assert response.status_code == 200
    assert a.status == 'running' and b.status == 'awaiting_user_confirmation'
    assert tasks.steps(b).filter_by(name='request_user_input').first().result_json is None


def test_retry_while_other_generator_is_running_does_not_interrupt_it(comparison):
    c = comparison
    a, b = start(c)
    token = tasks.claim_workflow(b.id, task_id=b.expected_task_id)
    assert token
    expected_task_id = b.expected_task_id
    service.stop(a, 'A failed')
    assert c.row.status == 'running'
    assert c.client.post(f'/api/workspace/comparisons/{c.row.id}/generators/{a.id}/retry').status_code == 200
    assert b.lease_token == token and b.expected_task_id == expected_task_id
    with service.execution(b.id, token):
        assert service.validate_execution().id == b.id


def test_cancelling_a_generator_via_existing_api_cancels_whole_comparison(comparison):
    c = comparison
    a, b = start(c)
    assert c.client.post(f'/api/workspace/runs/{a.id}/cancel').status_code == 200
    assert c.row.status == a.status == b.status == 'cancelled'


def test_context_capture_failure_rolls_back_all_new_run_records(comparison, monkeypatch):
    c = comparison
    c.client.post(f'/api/workspace/comparisons/{c.row.id}/cancel')
    before = WorkspaceRun.query.count()
    monkeypatch.setattr(agent_catalogue, 'document_sections', lambda row: (_ for _ in ()).throw(ValueError('Failed to capture input')))
    response = c.client.post(c.url + '/comparisons', json={**c.data, 'run_id': 'wf_atomic_failure'})
    assert response.status_code == 400
    assert WorkspaceRun.query.count() == before


def test_retry_rejects_changed_output_and_keeps_successful_result(comparison, monkeypatch):
    c = comparison
    a, b = start(c)
    finish(b, monkeypatch, 'Saved B')
    service.stop(a, 'Interrupted')
    document = workspace_store.document_for_chat(c.row.chat_thread_id)
    document.draft_version += 1
    db.session.commit()
    assert c.client.post(f'/api/workspace/comparisons/{c.row.id}/generators/{a.id}/retry').status_code == 409
    assert b.status == 'completed'


def test_normal_model_runs_still_work_and_cannot_see_comparison_files(comparison, monkeypatch):
    c = comparison
    a, b = start(c)
    finish(a, monkeypatch)
    finish(b, monkeypatch)
    assert c.client.post(f'/api/workspace/comparisons/{c.row.id}/discard').status_code == 200
    response = c.client.post(c.url + '/runs', json={'run_id': 'wf_normal_after', 'query': 'Answer normally.',
        '_comparison': {'kind': 'generator', 'comparison_id': c.row.id},
        '_comparison_start': {'state': 'not a server snapshot'}})
    assert response.status_code == 202, response.json
    row = db.session.get(WorkspaceRun, response.json['run_id'])
    assert not comparisons.details(row)
    assert '_comparison_start' not in json.loads(row.data_json)
    assert a.id not in comparisons.visible_run_ids(row)
    # Normal publication still appends exactly one visible conversation answer.
    monkeypatch.setattr(workspace_state, '_enqueue_brief_update', lambda *a, **k: None)
    finish(row, monkeypatch, 'Normal answer')
    assert ConversationTurn.query.count() == 1
    history = c.client.get(c.url).json['history']
    assert [item['response'] for item in history] == [None, 'Normal answer']


def test_generators_reject_changed_prepared_source_versions(comparison, monkeypatch):
    import io
    from werkzeug.datastructures import FileStorage
    from backend import document_preparation_tasks as preparation_tasks
    from backend.util import document_preparation as preparation, preparation_summary
    from backend.util.attachment_parser import manifest_from_blocks
    from backend.models import DocumentPreparation
    from tests.test_document_preparation import prepared_provider
    c = comparison
    comparisons.stop(c.row, cancelled=True)
    monkeypatch.setattr(preparation_tasks.prepare_document, 'apply_async', lambda **kw: None)
    monkeypatch.setattr(preparation_tasks, 'parse_attachment', lambda *a, **kw: manifest_from_blocks([{'text': 'Prepared source.'}]))
    monkeypatch.setattr(preparation_summary, '_call', prepared_provider)
    group = preparation.admit_group(1, 'chat', c.chat['id'], 'comparison-source', [
        {'client_upload_id': 'source', 'filename': 'source.txt', 'file_size': 4}])
    entry = preparation.stage_transfer(preparation.owned_group(group['group_id'], 1), 'source',
        FileStorage(stream=io.BytesIO(b'text'), filename='source.txt'))
    for _ in range(100):
        outcome = preparation_tasks.prepare_document.run(entry['document_id'], entry['generation'])
        if not outcome.get('continuing'):
            break
    assert outcome['ok']
    response = c.client.post(c.url + '/comparisons', json={**c.data, 'run_id': 'wf_with_source',
        'promptAttachments': [{'file_id': entry['document_id'], 'filename': 'source.txt'}]})
    assert response.status_code == 202, response.json
    c.row = db.session.get(WorkspaceRun, response.json['run_id'])
    assert json.loads(c.row.data_json)['document_snapshot']['files'][0]['file_id'] == entry['document_id']
    a, b = start(c)
    source = db.session.get(DocumentPreparation, entry['document_id'])
    source.generation += 1
    db.session.commit()
    choose(monkeypatch, 'complete_task', {'response': 'Must not finish', 'candidate_id': None})
    assert tick(a) == {'stopped': True}
    assert tick(b) == {'stopped': True}
    assert a.status == b.status == 'failed'
    assert c.row.status == 'failed' and ConversationTurn.query.count() == 0


@pytest.mark.parametrize('valid_cache', [True, False])
def test_generator_completion_checks_exact_workbook_bytes(comparison, monkeypatch, tmp_path, valid_cache):
    import hashlib
    import uuid
    from tests.test_output_readiness import workbook_bytes
    c = comparison
    a, b = start(c)
    c.client.application.config['AGENT_PYTHON_STORAGE_DIR'] = str(tmp_path)
    file_id = str(uuid.uuid4())
    body = workbook_bytes(cache='2' if valid_cache else None)
    path = tmp_path / 'result.xlsx'
    path.write_bytes(body)

    def python_result(ops, args):
        metadata = {'filename': path.name, 'file_size': len(body), 'sha256': hashlib.sha256(body).hexdigest(),
                    'storage_key': path.name}
        value = {'status': 'success', 'error': False, 'files': [{'id': file_id, **metadata}]}
        uid = ops.save('python_execution', value)
        ops.save('derived_file', metadata, artifact_id=file_id)
        return {**value, 'artifact_id': uid}

    monkeypatch.setattr(agent_tools.Operations, 'python_run', python_result)
    assert operation(a, monkeypatch, 'python_run', {'code': 'offline file generation', 'file_ids': [], 'artifact_ids': []}) == {'continued': True}
    result = operation(a, monkeypatch, 'complete_task', {'response': 'Workbook result', 'candidate_id': None, 'output_file_ids': [file_id]})
    if valid_cache:
        assert result == {'completed': True}
        value = json.loads(a.result_json)
        assert value['output_files'][0]['file_id'] == file_id
        assert value['file_verification'][0]['check'] == 'xlsx_readiness'
        assert value['file_verification'][0]['counts']['formula_cells'] == 1
    else:
        assert result == {'continued': True}
        tool = tasks.steps(a).filter_by(name='complete_task').first()
        assert 'missing formula result' in json.loads(tool.result_json)['message']
        assert a.status == 'running'
    assert b.status == 'running' and ConversationTurn.query.count() == 0


@pytest.mark.parametrize('selected', [[], ['openai-sol'], ['openai-sol', 'openai-sol'], ['openai-sol', 'unknown']])
def test_invalid_generator_selection_does_not_create_records(comparison, selected):
    c = comparison
    before = WorkspaceRun.query.count()
    response = c.client.post(c.url + '/comparisons', json={**c.data, 'run_id': 'wf_invalid', 'generator_models': selected})
    assert response.status_code == 400
    assert WorkspaceRun.query.count() == before
