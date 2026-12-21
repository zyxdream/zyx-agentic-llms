"""Real publication transactions for concise handoffs; all providers are mocked."""
import copy
import json

import pytest

from backend.ai import agent_tools, base
from backend.database import db
from backend.models import AgentArtifact, AgentStep, ConversationTurn, UploadedFiles
from backend.util import document_drafts, research_follow_up, workspace_service as service
from backend.util import passage_references as passages
from tests.test_agent_controller import agent, last_result, operation, state, tick
from tests.test_comparison_generators import comparison, start as start_comparison
from tests.test_document_preparation import app
from tests.test_workspace_api import client


FINDING = 'The supplied source concerns the middle event.'
LIMITATION = 'The supplied source gives no event date, so the timing remains unverified.'
HANDOFF = 'Saved the assessment in Output. Confirm the event date before relying on the timeline.'
TABLE = '| Check | Finding |\n|---|---|\n' + '\n'.join(
    f'| Requirement {number} | Supplied evidence for item {number} |' for number in range(1, 7))


@pytest.fixture
def handoff_agent(app, request):
    app.config.update(WORKSPACE_HANDOFF_PRESENTATION=True, WORKSPACE_RESEARCH_FOLLOW_UP=True)
    return request.getfixturevalue('agent')


@pytest.fixture
def legacy_agent(app, request):
    app.config.update(WORKSPACE_HANDOFF_PRESENTATION=False, WORKSPACE_RESEARCH_FOLLOW_UP=True)
    return request.getfixturevalue('agent')


@pytest.fixture
def handoff_comparison(client, request):
    client.application.config.update(WORKSPACE_HANDOFF_PRESENTATION=True, WORKSPACE_RESEARCH_FOLLOW_UP=True)
    return request.getfixturevalue('comparison')


def read_supplied_source(row, monkeypatch):
    file_id = json.loads(row.data_json)['document_snapshot']['files'][0]['file_id']
    text = UploadedFiles.query.filter_by(unique_id=file_id).one().content
    assert operation(row, monkeypatch, 'read_sources', {
        'artifact_id': None, 'start': 0, 'end': None,
        'ranges': [{'file_id': file_id, 'start': 0, 'end': len(text)}],
    }) == {'continued': True}
    return last_result(row)['artifact_id'], text


def source_question(row, monkeypatch, *, unresolved=False):
    artifact_id, quote = read_supplied_source(row, monkeypatch)
    assert operation(row, monkeypatch, 'save_research_follow_up', {
        'action': 'open', 'question': 'When did the supplied event occur?' if unresolved else 'Which event does the source identify?',
        'consequence': 'Ensure the saved assessment describes only what the record establishes.',
        'origin_artifact_id': artifact_id,
    }) == {'continued': True}
    question_id = last_result(row)['question_id']
    assert operation(row, monkeypatch, 'save_research_follow_up', {
        'action': 'resolve', 'question_id': question_id,
        'outcome': 'unresolved' if unresolved else 'answered',
        'reason': 'insufficient_evidence' if unresolved else None,
        'finding': LIMITATION if unresolved else FINDING,
        'evidence_artifact_id': artifact_id, 'quote': quote,
    }) == {'continued': True}
    result = last_result(row)
    assert not result.get('error'), result
    return result['question']


def unreadable_question(row, monkeypatch):
    url = 'https://example.test/confirmation-record'
    monkeypatch.setattr(base, 'web_search_completion', lambda *args, **kwargs: (
        'A possible confirmation record was located.', {'sources': [{'url': url}]}))
    assert operation(row, monkeypatch, 'web_search', {'query': 'Find the confirmation record.'}) == {'continued': True}
    search_id = last_result(row)['artifact_id']
    assert operation(row, monkeypatch, 'save_research_follow_up', {
        'action': 'open', 'question': 'Does the original record confirm the event date?',
        'consequence': 'Determine whether the event date may be treated as established.',
        'origin_artifact_id': search_id, 'source_artifact_id': search_id, 'source_id': url,
    }) == {'continued': True}
    question_id = last_result(row)['question_id']
    assert operation(row, monkeypatch, 'save_research_follow_up', {
        'action': 'resolve', 'question_id': question_id, 'outcome': 'unresolved',
        'reason': 'unsupported_source', 'finding': LIMITATION,
    }) == {'continued': True}
    result = last_result(row)
    assert not result.get('error'), result
    return result['question']


def save_candidate(row, monkeypatch, markdown):
    monkeypatch.setattr(document_drafts, 'write_document', lambda **kwargs: document_drafts.MarkdownDraftResult(
        title='Record assessment', markdown=markdown, update_court_format=False))
    monkeypatch.setattr(document_drafts, 'resolve_court_settings', lambda *args, **kwargs: {'structural': {}, 'layout': {}})
    monkeypatch.setattr(base, 'chat_completion_parse', lambda prompt, schema, **kwargs: schema(
        explicit_editor_write_requested=True, explicit_editor_change_prohibited=False,
        source_preservation_requested=False, reason='The assignment requests a saved summary.', supporting_wording='Write a summary.'))
    assert operation(row, monkeypatch, 'create_draft', {
        'instructions': 'Save the supplied record assessment.', 'material_ids': [], 'domain': 'general',
    }) == {'continued': True}
    result = last_result(row)
    assert not result.get('error'), result
    return result['artifact_id']


def application(question, *, target='draft', excerpt=FINDING, revision=None):
    return {'question_id': question['question_id'],
            'question_revision': question['revision'] if revision is None else revision,
            'target': target, 'excerpt': excerpt}


def complete(row, monkeypatch, *, response=HANDOFF, candidate_id=None, applications=None):
    return operation(row, monkeypatch, 'complete_task', {
        'response': response, 'candidate_id': candidate_id, 'research_application': applications or [],
    })


@pytest.mark.parametrize('selected', [False, True])
def test_answer_in_selected_output_publishes_short_reply_and_durable_application(handoff_agent, monkeypatch, selected):
    row = handoff_agent
    question = source_question(row, monkeypatch)
    markdown = '# Record assessment\n\n' + FINDING + '\n\nSource: agent.txt, original supplied passage.'
    candidate_id = save_candidate(row, monkeypatch, markdown)
    before = state(row)

    treatment = application(question)
    if selected:
        candidate = json.loads(db.session.get(AgentArtifact, candidate_id).content_json)['draft']
        treatment = {**treatment, 'excerpt': None, 'draft_passage_ids': [p['passage_id'] for p in
            passages.draft_catalogues(candidate, candidate_id)['markdown']['passages'] if FINDING in p['preview']]}
    assert complete(row, monkeypatch, candidate_id=candidate_id,
                    applications=[treatment]) == {'completed': True}

    saved = state(row)
    assert saved['draft']['markdown'] == markdown
    assert saved['draft_before'] == before['draft']
    assert saved['chat_history'][0][1] == HANDOFF
    assert FINDING not in saved['chat_history'][0][1]
    assert 'Research follow-up' not in saved['chat_history'][0][1]
    metadata = saved['chat_history_meta'][0]['research_application']
    assert metadata == json.loads(row.result_json)['research_application'] == last_result(row)['research_application']
    assert metadata['candidate_id'] == candidate_id
    assert metadata['research_application'][0]['question_revision'] == question['revision']
    assert metadata['research_application'][0]['evidence_artifact_id'] == question['evidence']['artifact_id']
    assert metadata['published_response_digest'] == service.fingerprint(HANDOFF)
    assert ConversationTurn.query.filter_by(run_id=row.id).count() == 1
    assert tick(row) == {'stale': True}
    assert len(state(row)['chat_history']) == 1


@pytest.mark.parametrize('invalid', ['missing', 'stale'])
def test_mapping_rejection_leaves_output_unchanged_and_correction_publishes_once(handoff_agent, monkeypatch, invalid):
    row = handoff_agent
    question = source_question(row, monkeypatch)
    candidate_id = save_candidate(row, monkeypatch, '# Record assessment\n\n' + FINDING)
    before = copy.deepcopy(state(row))
    bad = [] if invalid == 'missing' else [application(question, revision=question['revision'] - 1)]

    assert complete(row, monkeypatch, candidate_id=candidate_id, applications=bad) == {'continued': True}
    assert last_result(row)['code'] == 'invalid_research_application'
    assert row.status == 'running'
    assert state(row)['draft'] == before['draft']
    assert state(row)['draft_version'] == before['draft_version']
    assert not state(row)['chat_history']
    assert ConversationTurn.query.filter_by(run_id=row.id).count() == 0

    assert complete(row, monkeypatch, candidate_id=candidate_id,
                    applications=[application(question)]) == {'completed': True}
    assert ConversationTurn.query.filter_by(run_id=row.id).count() == 1
    assert state(row)['draft_version'] == before['draft_version'] + 1
    completions = AgentStep.query.filter_by(run_id=row.id, name='complete_task', state='ready').all()
    assert sum(bool(json.loads(item.result_json).get('published')) for item in completions) == 1


def test_unresolved_finding_in_output_still_requires_qualification_in_chat(handoff_agent, monkeypatch):
    row = handoff_agent
    question = source_question(row, monkeypatch, unresolved=True)
    candidate_id = save_candidate(row, monkeypatch, '# Record assessment\n\n' + LIMITATION)

    assert complete(row, monkeypatch, candidate_id=candidate_id,
                    applications=[application(question, excerpt=LIMITATION)]) == {'continued': True}
    assert last_result(row)['code'] == 'invalid_research_application'
    assert not state(row)['chat_history']

    response = 'Saved the assessment in Output. ' + LIMITATION + ' Obtain a dated confirmation record next.'
    assert complete(row, monkeypatch, candidate_id=candidate_id, response=response,
                    applications=[application(question, target='response', excerpt=LIMITATION)]) == {'completed': True}
    assert state(row)['chat_history'][0][1] == response
    assert response.count(LIMITATION) == 1
    assert 'Research follow-up' not in response


def test_duplicate_large_table_recovery_changes_reply_without_mutating_saved_candidate(handoff_agent, monkeypatch):
    row = handoff_agent
    read_supplied_source(row, monkeypatch)
    markdown = '# Record assessment\n\n' + TABLE
    candidate_id = save_candidate(row, monkeypatch, markdown)
    candidate = db.session.get(AgentArtifact, candidate_id)
    original_artifact = candidate.content_json
    before = copy.deepcopy(state(row))

    assert complete(row, monkeypatch, candidate_id=candidate_id, response='Saved the assessment.\n\n' + TABLE) == {'continued': True}
    rejected = last_result(row)
    assert rejected['code'] == 'duplicate_output_table'
    assert TABLE not in json.dumps(rejected)
    assert state(row)['draft'] == before['draft']
    assert not state(row)['chat_history']
    assert db.session.get(AgentArtifact, candidate_id).content_json == original_artifact

    assert complete(row, monkeypatch, candidate_id=candidate_id) == {'completed': True}
    assert state(row)['draft']['markdown'] == markdown
    assert TABLE not in state(row)['chat_history'][0][1]
    assert db.session.get(AgentArtifact, candidate_id).content_json == original_artifact
    assert ConversationTurn.query.filter_by(run_id=row.id).count() == 1


def test_legacy_run_keeps_research_appendix_even_after_switch_is_enabled(legacy_agent, app, monkeypatch):
    row = legacy_agent
    question = source_question(row, monkeypatch)
    assert question['status'] == 'answered'
    app.config['WORKSPACE_HANDOFF_PRESENTATION'] = True

    assert complete(row, monkeypatch, response='Review complete.') == {'completed': True}

    response = state(row)['chat_history'][0][1]
    assert response.startswith('Review complete.')
    assert '### Research follow-up' in response and FINDING in response
    assert 'research_application' not in json.loads(row.result_json)
    assert 'research_application' not in state(row)['chat_history_meta'][0]


def test_new_run_policy_and_tool_schema_survive_configuration_change_and_retry(handoff_agent, app, monkeypatch):
    row = handoff_agent
    question = source_question(row, monkeypatch)
    initial = json.loads(row.data_json)['_handoff_presentation']
    assert initial == {'version': 1}
    app.config['WORKSPACE_HANDOFF_PRESENTATION'] = False
    schema = next(item for item in agent_tools.definitions(row) if item['name'] == 'complete_task')['parameters']
    assert {'research_application', 'repeat_output_instruction'} <= set(schema['required'])
    legacy_schema = next(item for item in agent_tools.definitions() if item['name'] == 'complete_task')['parameters']
    assert 'research_application' not in legacy_schema['properties']

    assert complete(row, monkeypatch) == {'continued': True}
    assert complete(row, monkeypatch) == {'stopped': True}
    assert app.test_client().post(f'/api/workspace/runs/{row.id}/retry').status_code == 200
    assert json.loads(row.data_json)['_handoff_presentation'] == initial
    assert research_follow_up.outcomes(row)[0]['question_id'] == question['question_id']
    assert complete(row, monkeypatch, response=FINDING,
                    applications=[application(question, target='response')]) == {'completed': True}
    assert len(state(row)['chat_history']) == 1
    assert state(row)['draft']['title'] == 'Original'


@pytest.mark.parametrize('selected', [False, True])
def test_comparison_generator_saves_same_validated_handoff_for_adoption(handoff_comparison, monkeypatch, selected):
    c = handoff_comparison
    a, b = start_comparison(c)
    assert all(json.loads(row.data_json)['_handoff_presentation'] == {'version': 1} for row in (c.row, a, b))
    question = unreadable_question(a, monkeypatch)
    candidate_id = save_candidate(a, monkeypatch, '# Record assessment\n\n' + LIMITATION)
    response = 'Saved the assessment in Output. ' + LIMITATION + ' Obtain a readable confirmation record next.'
    before = c.client.get(c.url).json
    if selected:
        assert operation(a, monkeypatch, 'complete_task', {'response': None, 'candidate_id': candidate_id,
            'response_parts': [{'key': 'qualification', 'text': response}],
            'research_application': [{**application(question, target='response', excerpt=None),
                                       'response_part_ids': ['qualification']}]}) == {'completed': True}
    else:
        assert complete(a, monkeypatch, candidate_id=candidate_id, response=response,
                        applications=[application(question, target='response', excerpt=LIMITATION)]) == {'completed': True}
    result = json.loads(a.result_json)
    assert result['response'] == response and 'Research follow-up' not in result['response']
    assert result['research_application'] == last_result(a)['research_application']
    assert result['research_application']['candidate_id'] == candidate_id
    assert complete(b, monkeypatch, response='A second concise answer.') == {'completed': True}
    assert ConversationTurn.query.count() == 0
    assert c.client.get(c.url).json['document'] == before['document']

    selected = c.client.post(f'/api/workspace/comparisons/{c.row.id}/select', json={'generator_run_id': a.id})
    assert selected.status_code == 200, selected.json
    after = c.client.get(c.url).json
    assert after['history'][0]['response'] == response
    assert after['history'][0]['metadata']['research_application'] == result['research_application']
    assert after['document']['revision_id'] == candidate_id
    assert after['document_version'] == before['document_version'] + 1
    assert ConversationTurn.query.count() == 1
    assert c.client.post(f'/api/workspace/comparisons/{c.row.id}/select', json={'generator_run_id': a.id}).status_code == 200
    assert ConversationTurn.query.count() == 1


@pytest.mark.parametrize('damage', ['missing_metadata', 'changed_response'])
def test_comparison_adoption_rejects_missing_or_stale_presentation_metadata(handoff_comparison, monkeypatch, damage):
    c = handoff_comparison
    a, b = start_comparison(c)
    assert complete(a, monkeypatch, response='A concise answer.') == {'completed': True}
    assert complete(b, monkeypatch, response='Another concise answer.') == {'completed': True}
    before = c.client.get(c.url).json
    result = json.loads(a.result_json)
    if damage == 'missing_metadata':
        result.pop('research_application')
    else:
        result['response'] = 'A changed answer after completion.'
    a.result_json = service.encode(result)
    db.session.commit()

    selected = c.client.post(f'/api/workspace/comparisons/{c.row.id}/select', json={'generator_run_id': a.id})

    assert selected.status_code == 409, selected.json
    assert selected.json['code'] == 'invalid_completion_presentation'
    assert ConversationTurn.query.count() == 0
    after = c.client.get(c.url).json
    assert after['document'] == before['document']
    assert after['document_version'] == before['document_version']
    assert after['pending_comparison_id'] == c.row.id
