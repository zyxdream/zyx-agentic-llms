"""Material omission planning through the saved Workspace controller loop."""

import json
from pathlib import Path

import pytest

from backend.ai import base
from backend.database import db
from backend.models import AgentArtifact, AgentStep
from backend.util import gap_plan, research_follow_up
from tests.test_agent_controller import agent, last_result, operation, state, tick
from tests.test_document_preparation import app
from tests.test_agent_spreadsheets import add_input
from tests.test_saved_draft_review import source_draft
from tests.test_workspace_api import client


LEGAL_TASK = 'Assess the motion for default judgment and recommend what relief the supplied record supports.'
RULE = 'Service on a represented party shall be made upon its attorney unless the court orders personal service.'
FINDING = 'Confirm counsel of record and the recipient of service before relying on notice compliance.'
LIVE_PACK = Path(__file__).parent / 'live'


def plan_arguments(*, domain='legal', gaps=None, supersedes=None):
    return {
        'objective': 'Assess whether the record supports the requested result.',
        'domain': domain,
        'framework': 'Check the conditions needed for the requested relief against the original record.',
        'scope_limits': [],
        'explicit_inputs': [{'item': 'The user requests an assessment of the proposed action.',
                             'source': 'assignment'}],
        'jurisdiction_forum': 'Delaware Superior Court' if domain == 'legal' else None,
        'posture': 'Application for default judgment' if domain == 'legal' else None,
        'requested_relief': 'Default judgment' if domain == 'legal' else None,
        'gaps': [] if gaps is None else gaps,
        'coverage_limits': ['The assessment covers the supplied assignment and the original material read so far.'],
        'track_a': [],
        'supersedes': supersedes,
    }


def service_question():
    return {'gap_id': None, 'question': 'Who must receive service while counsel remains of record?',
            'consequence': 'The requested relief depends on notice compliance.',
            'category': 'Procedural prerequisite', 'next_action': 'Read the supplied service provision and counsel-status record.',
            'material': True, 'exclusion_reason': None}


def configure_legal(row, monkeypatch, *, query=LEGAL_TASK):
    from flask import current_app

    monkeypatch.setitem(current_app.config, 'WORKSPACE_GAP_PLAN', True)
    data = json.loads(row.data_json)
    data['query'] = query
    data.update(gap_plan.admission(data))
    data['_saved_draft_review'] = data['_research_follow_up'] = True
    row.data_json = json.dumps(data)
    db.session.commit()
    return row


def save_plan(row, monkeypatch, **kwargs):
    assert operation(row, monkeypatch, 'save_gap_plan', plan_arguments(**kwargs)) == {'continued': True}
    result = last_result(row)
    assert not result.get('error'), result
    return result


def publish(row, monkeypatch, response='The supplied record has been reviewed.'):
    return operation(row, monkeypatch, 'complete_task', {'candidate_id': None, 'response': response})


@pytest.mark.parametrize(('query', 'domain', 'scope'), [
    ('Assess the motion and recommend corrections to the requested relief.', 'legal', 'substantive'),
    ('Check citations and assess whether the requested relief is supported.', 'legal', 'substantive'),
    ('Draft a motion for default judgment.', 'legal', 'substantive'),
    ('Write a complaint for breach of contract.', 'legal', 'substantive'),
    ('Create a legal filing requesting dismissal.', 'legal', 'substantive'),
    ('Verify these Delaware case citations only.', 'legal', 'narrow'),
    ('Check the quotations in this court opinion only.', 'legal', 'narrow'),
    ('Summarize this court order.', 'legal', 'narrow'),
    ('Explain the wording of this contract clause.', 'legal', 'narrow'),
    ('Can we enforce this contract clause?', 'legal', 'substantive'),
    ('Format this motion without changing its wording.', 'legal', 'narrow'),
    ('Investigate the incident and recommend the next action.', 'general', 'substantive'),
    ('Review the benchmark claims and recommend how to assess performance.', 'general', 'substantive'),
    ('Give me an assessment of the proposed customer update.', 'general', 'substantive'),
    ('Give me an analysis of the proposed operating change.', 'general', 'substantive'),
    ('I need an evaluation of the proposed contract termination.', 'legal', 'substantive'),
])
def test_admission_uses_requested_task_before_legal_subject(app, monkeypatch, query, domain, scope):
    monkeypatch.setitem(app.config, 'WORKSPACE_GAP_PLAN', True)
    monkeypatch.setattr(base, 'chat_completion_parse', lambda *args, **kwargs: pytest.fail('Admission called a model.'))
    result = gap_plan.admission({'query': query, 'document_snapshot': {'files': []}})['_gap_plan']
    assert result['domain'] == domain
    assert result['scope'] == scope
    assert result['reason'] and result['version']


@pytest.mark.parametrize('case', ['general', 'legal'])
def test_completed_live_prompt_is_substantive_and_supplied_only(app, monkeypatch, case):
    monkeypatch.setitem(app.config, 'WORKSPACE_GAP_PLAN', True)
    query = (LIVE_PACK / 'execution-reliability' / 'prompts' / (case + '.txt')).read_text()
    data = {'query': query, 'document_snapshot': {'files': []}}
    data.update(gap_plan.admission(data))
    assert data['_gap_plan']['domain'] == case
    assert data['_gap_plan']['scope'] == 'substantive'
    assert data['_gap_plan']['packet_only']
    assert gap_plan.packet_only(data)


@pytest.mark.parametrize(('case', 'turn', 'restricted'), [('legal', 'L1', False), ('general', 'G1', True)])
def test_substantive_coverage_prompts_keep_depth_separate_from_source_permission(app, monkeypatch, case, turn, restricted):
    monkeypatch.setitem(app.config, 'WORKSPACE_GAP_PLAN', True)
    query = (LIVE_PACK / 'substantive-coverage' / 'prompts' / (turn + '.txt')).read_text()
    data = {'query': query, 'document_snapshot': {'files': []}}
    data.update(gap_plan.admission(data))
    assert data['_gap_plan']['domain'] == case
    assert data['_gap_plan']['scope'] == 'substantive'
    assert gap_plan.packet_only(data) is restricted


@pytest.mark.parametrize(('query', 'restricted'), [
    ('Assess the proposed action using only these documents.', True),
    ('Using only the 12 attached files, give an assessment.', True),
    ('Use only those materials. Assess the proposed action.', True),
    ('Assess the agreement. Do not research outside law.', True),
    ('Assess the agreement. Research outside sources.', False),
    ('Use only these materials. Research outside sources.', False),
    ('Research outside sources. Use only these materials.', True),
    ('Use the supplied documents as the factual record. Research applicable law using public sources.', False),
    ('Verify these citations using publicly accessible opinions.', False),
    ('Prepare a customer update for these two products using public sources.', False),
])
def test_supplied_only_restriction_is_distinct_from_task_depth(app, monkeypatch, query, restricted):
    monkeypatch.setitem(app.config, 'WORKSPACE_GAP_PLAN', True)
    data = {'query': query, 'document_snapshot': {'files': []}}
    data.update(gap_plan.admission(data))
    assert data['_gap_plan']['packet_only'] is restricted
    assert gap_plan.packet_only(data) is restricted


def test_legal_plan_precedes_external_lookup_and_can_have_no_omissions(agent, monkeypatch):
    configure_legal(agent, monkeypatch)
    from backend.domains.legal import authority_research

    monkeypatch.setattr(authority_research, 'lookup', lambda *args: pytest.fail('Lookup ran before the plan.'))
    assert operation(agent, monkeypatch, 'lookup_courtlistener_citations', {
        'targets': [{'file_id': None, 'draft_id': None, 'text': 'Which rules govern the requested relief?',
                     'start': None, 'end': None}],
        'research_id': None, 'mode': 'overview', 'purpose': 'Check prerequisites.',
    }) == {'continued': True}
    assert last_result(agent)['error'] and 'plan' in last_result(agent)['message'].lower()
    assert not state(agent)['chat_history']
    saved = save_plan(agent, monkeypatch)
    assert saved['plan']['gaps'] == []
    assert publish(agent, monkeypatch) == {'completed': True}
    assert len(state(agent)['chat_history']) == 1


def test_saved_plan_registers_material_question_and_rejects_erasure(agent, monkeypatch):
    configure_legal(agent, monkeypatch)
    saved = save_plan(agent, monkeypatch, gaps=[service_question()])
    issue, = saved['plan']['gaps']
    question, = research_follow_up.pending(agent)
    assert question['question_id'] == issue['question_id']
    assert question['question'] == issue['question']
    assert operation(agent, monkeypatch, 'save_gap_plan', plan_arguments(supersedes=saved['artifact_id'])) == {'continued': True}
    assert last_result(agent)['error']
    assert research_follow_up.pending(agent)[0]['question_id'] == question['question_id']
    assert publish(agent, monkeypatch) == {'continued': True}
    assert not state(agent)['chat_history']


def test_local_reads_advance_plan_but_clarification_requires_revision(agent, app, monkeypatch):
    configure_legal(agent, monkeypatch)
    file_id = json.loads(agent.data_json)['document_snapshot']['files'][0]['file_id']
    saved = save_plan(agent, monkeypatch)
    assert operation(agent, monkeypatch, 'read_sources', {'artifact_id': None, 'start': 0, 'end': None,
        'ranges': [{'file_id': file_id, 'start': 0, 'end': 10}]}) == {'continued': True}
    assert not last_result(agent).get('error')
    assert gap_plan.require_current(agent, 10000)['artifact_id'] == saved['artifact_id']
    assert operation(agent, monkeypatch, 'request_user_input', {
        'question': 'Does the assignment include counterclaim dismissal?', 'options': [],
    }) == {'awaiting_confirmation': True}
    response = app.test_client().post(f'/api/workspace/runs/{agent.id}/confirm',
                                     json={'decision': {'answer': 'Include counterclaim dismissal.'}})
    assert response.status_code == 200
    assert publish(agent, monkeypatch) == {'continued': True}
    assert last_result(agent)['code'] == 'stale_gap_plan'
    assert not state(agent)['chat_history']


@pytest.mark.parametrize('query', [
    LEGAL_TASK + ' Use only the supplied documents. No outside research.',
    (LIVE_PACK / 'execution-reliability/prompts/legal.txt').read_text(),
])
def test_packet_only_plan_cannot_trigger_external_research(agent, monkeypatch, query):
    configure_legal(agent, monkeypatch, query=query)
    save_plan(agent, monkeypatch)
    monkeypatch.setattr(base, 'web_search_completion', lambda *args, **kwargs: pytest.fail('Packet-only run searched externally.'))
    assert operation(agent, monkeypatch, 'web_search', {'query': 'Find the service rules.'}) == {'continued': True}
    assert last_result(agent)['error']
    assert 'supplied' in last_result(agent)['message'].lower() or 'scope' in last_result(agent)['message'].lower()


@pytest.mark.parametrize('query', [
    LEGAL_TASK,
    'Assess the agreement using the supplied documents as the factual record. Research outside law using primary sources.',
    (LIVE_PACK / 'model-benchmark/prompts/umi-research-U1.txt').read_text(),
])
def test_issue_search_can_start_without_a_document_citation(agent, monkeypatch, query):
    configure_legal(agent, monkeypatch, query=query)
    save_plan(agent, monkeypatch)
    monkeypatch.setattr(base, 'web_search_completion', lambda *args, **kwargs: (
        'The search found an original service provision.', {'sources': [{'url': 'https://example.test/service-rule'}]}))
    assert operation(agent, monkeypatch, 'search_legal_sources', {
        'research_id': None, 'authority_ids': [], 'query': 'Delaware Superior Court service on represented party',
        'provider': 'web',
    }) == {'continued': True}
    result = last_result(agent)
    assert not result.get('error'), result
    assert result['research_id'] and result['sources']
    snapshot = AgentArtifact.query.filter_by(id=result['research_id'], run_id=agent.id).one()
    record = json.loads(snapshot.content_json)
    assert record['queries'][-1]['query'] == 'Delaware Superior Court service on represented party'


def test_answered_plan_question_is_reflected_in_final_reply(agent, monkeypatch):
    configure_legal(agent, monkeypatch)
    file_id = add_input(agent, monkeypatch, 'service-rule.txt', RULE.encode())
    saved = save_plan(agent, monkeypatch, gaps=[service_question()])
    question_id = saved['plan']['gaps'][0]['question_id']
    assert operation(agent, monkeypatch, 'read_sources', {'artifact_id': None, 'start': 0, 'end': None,
        'ranges': [{'file_id': file_id, 'start': 0, 'end': len(RULE)}]}) == {'continued': True}
    source = last_result(agent)['artifact_id']
    assert operation(agent, monkeypatch, 'save_research_follow_up', {
        'action': 'resolve', 'question_id': question_id, 'outcome': 'answered', 'finding': FINDING,
        'evidence_artifact_id': source, 'quote': RULE,
    }) == {'continued': True}
    assert not last_result(agent).get('error'), last_result(agent)
    assert publish(agent, monkeypatch, FINDING) == {'completed': True}
    assert FINDING in state(agent)['chat_history'][0][1]
    assert 'service-rule.txt' in state(agent)['chat_history'][0][1]


@pytest.mark.parametrize('query', ['Incorporate this update.', 'Now draft it.', 'Make these changes.', 'Continue.'])
def test_admission_preserves_ongoing_legal_assignment(app, monkeypatch, query):
    monkeypatch.setitem(app.config, 'WORKSPACE_GAP_PLAN', True)
    prior = {'query': LEGAL_TASK + ' Use only the supplied documents.', 'document_snapshot': {'files': []}}
    prior.update(gap_plan.admission(prior))
    result = gap_plan.admission({'query': query, 'document_snapshot': {'files': []}}, prior=prior)
    assert result['_gap_plan']['domain'] == 'legal'
    assert result['_gap_plan']['scope'] == 'substantive'
    assert result['_gap_plan']['packet_only']


def test_new_general_task_does_not_inherit_previous_legal_scope(app, monkeypatch):
    monkeypatch.setitem(app.config, 'WORKSPACE_GAP_PLAN', True)
    prior = {'query': LEGAL_TASK + ' Use only the supplied documents.', 'document_snapshot': {'files': []}}
    prior.update(gap_plan.admission(prior))
    result = gap_plan.admission({'query': 'Design a new architecture for the metrics service.',
                                'document_snapshot': {'files': []}}, prior=prior)
    assert result['_gap_plan']['domain'] == 'general'
    assert result['_gap_plan']['scope'] == 'substantive'
    assert not result['_gap_plan']['packet_only']


def test_legal_admission_activates_required_reviews_and_freezes_override(agent, app, monkeypatch):
    from backend.util import workspace_service

    monkeypatch.setitem(app.config, 'WORKSPACE_GAP_PLAN', True)
    monkeypatch.setitem(app.config, 'WORKSPACE_SAVED_DRAFT_REVIEW', False)
    monkeypatch.setitem(app.config, 'WORKSPACE_RESEARCH_FOLLOW_UP', False)
    snapshot = json.loads(agent.data_json)['document_snapshot']
    workspace_service.cancel(agent)
    arguments = {'conversation_id': 'draft-1', 'query': LEGAL_TASK,
                 'document_snapshot': snapshot, 'run_id': 'wf_gap_admission'}
    row = workspace_service.submit(1, arguments)
    data = json.loads(row.data_json)
    assert data['_gap_plan']['scope'] == 'substantive'
    assert not data.get('_saved_draft_review') and data['_research_follow_up']
    assert workspace_service.submit(1, arguments).id == row.id
    with pytest.raises(ValueError):
        workspace_service.submit(1, {**arguments, 'gap_plan_scope': 'narrow'})


def test_plan_and_follow_up_survive_retry_and_context_compaction(agent, app, monkeypatch):
    from backend.ai import token_budget
    from tests.test_agent_context import add_group, checkpoint, prepare, small_context_window, summary_provider

    configure_legal(agent, monkeypatch)
    saved = save_plan(agent, monkeypatch, gaps=[service_question()])
    question_id = saved['plan']['gaps'][0]['question_id']
    assert publish(agent, monkeypatch) == {'continued': True}
    assert publish(agent, monkeypatch) == {'stopped': True}
    assert app.test_client().post(f'/api/workspace/runs/{agent.id}/retry').status_code == 200
    assert gap_plan.current(agent)['artifact_id'] == saved['artifact_id']
    assert research_follow_up.pending(agent)[0]['question_id'] == question_id
    add_group(agent, [{'text': 'unrelated background ' * 9000}], names=['list_documents'])
    window = small_context_window(agent) - token_budget.DEFAULT_OUTPUT_RESERVE + 256
    monkeypatch.setitem(token_budget.CONTEXT_LIMITS, 'context-test', window)
    summaries = summary_provider(monkeypatch, 'The generated summary omitted the issue plan.')
    messages = prepare(agent)
    assert summaries and checkpoint(agent)
    pinned = '\n'.join(item.get('content', '') for item in messages if isinstance(item.get('content'), str))
    assert saved['artifact_id'] in pinned
    assert question_id in pinned
    assert service_question()['question'] in pinned


@pytest.fixture
def planned_source_draft(app, request, monkeypatch):
    from tests.test_saved_draft_review import SOURCE

    app.config['WORKSPACE_SAVED_DRAFT_REVIEW'] = True
    row = request.getfixturevalue('source_draft')
    configure_legal(row, monkeypatch)
    original = AgentArtifact.query.filter_by(run_id=row.id, kind='source').one()
    question = {'gap_id': None, 'question': 'Does the record identify rollback or completed recovery?',
                'consequence': 'The advice must accurately describe the factual timeline.', 'category': 'Record evidence',
                'next_action': 'Check the original incident passage.', 'material': True, 'exclusion_reason': None}
    saved = save_plan(row, monkeypatch, gaps=[question])
    issue = saved['plan']['gaps'][0]
    assert operation(row, monkeypatch, 'save_research_follow_up', {
        'action': 'resolve', 'question_id': issue['question_id'], 'outcome': 'answered',
        'finding': 'The record establishes when rollback started.', 'evidence_artifact_id': original.id, 'quote': SOURCE,
    }) == {'continued': True}
    assert not last_result(row).get('error')
    return row, saved


def test_saved_draft_review_accounts_for_every_issue_and_tracks_plan_revision(planned_source_draft, app, monkeypatch):
    from backend import agent_tasks
    from tests.test_saved_draft_review import REPORT, SOURCE, REVIEW

    row, saved = planned_source_draft
    issue = saved['plan']['gaps'][0]
    previous_parse = base.chat_completion_parse
    include_disposition = False

    def parse(prompt, schema, **kwargs):
        if schema is agent_tasks.EditorWriteCheck:
            return previous_parse(prompt, schema, **kwargs)
        evidence = json.loads(prompt.rsplit('Original evidence:\n', 1)[1])
        original, = [entry for entry in evidence if SOURCE in entry['text']]
        data = {'delivery': 'draft', 'summary': 'Checked the saved draft against the original record.', 'findings': [{
            'previous_finding_id': None, 'issue': 'Timing', 'draft_excerpt': SOURCE,
            'basis': 'original_source', 'assignment_excerpt': None,
            'evidence_ids': [original['artifact_id']], 'outcome': 'supported',
            'explanation': 'The original record supports the statement.', 'missing_evidence': None,
        }], 'plan_dispositions': []}
        if include_disposition:
            data['plan_dispositions'] = [{'gap_id': issue['gap_id'], 'outcome': 'addressed',
                'basis': 'original_source', 'assignment_excerpt': None,
                'draft_excerpt': SOURCE, 'evidence_ids': [original['artifact_id']],
                'explanation': 'The draft distinguishes rollback from completed recovery.'}]
        if 'Previous rejected attempt:' in prompt:
            data['correction_dispositions'] = [{'rejected_finding_index': 0, 'outcome': 'retained',
                'finding_index': 0, 'reason': 'The finding is unchanged; the missing issue-plan treatment was added.'}]
        return schema.model_validate(data)

    monkeypatch.setattr(base, 'chat_completion_parse', parse)
    before = state(row)['draft']
    assert operation(row, monkeypatch, 'analyze_material', REVIEW) == {'continued': True}
    assert not state(row)['chat_history']
    assert state(row)['draft'] == before
    assert last_result(row)['error'] and row.status == 'running'
    include_disposition = True
    assert operation(row, monkeypatch, 'analyze_material', REVIEW) == {'continued': True}
    accepted = last_result(row)
    assert accepted['plan_dispositions'][0]['gap_id'] == issue['gap_id']
    revised_issue = {key: issue[key] for key in service_question()}
    update = {**plan_arguments(gaps=[revised_issue], supersedes=saved['artifact_id']),
              'objective': 'Assess the requested result and clearly distinguish the recovery stages.'}
    assert operation(row, monkeypatch, 'save_gap_plan', update) == {'continued': True}
    assert not last_result(row).get('error'), last_result(row)
    assert operation(row, monkeypatch, 'complete_task', {'candidate_id': 'working_draft',
        'draft_review_id': accepted['artifact_id'], 'response': 'The reviewed draft is ready.'}) == {'continued': True}
    assert last_result(row)['code'] == 'stale_draft_review'
    assert operation(row, monkeypatch, 'analyze_material', REVIEW) == {'continued': True}
    accepted = last_result(row)
    assert operation(row, monkeypatch, 'complete_task', {'candidate_id': 'working_draft',
        'draft_review_id': accepted['artifact_id'], 'response': 'The reviewed draft is ready.'}) == {'completed': True}
    assert state(row)['draft']['markdown'] == REPORT
    assert len(state(row)['chat_history']) == 1


def test_general_analyst_receives_omission_procedure(agent, monkeypatch):
    calls = []

    def analyze(prompt, **kwargs):
        calls.append(kwargs)
        return 'The single-region observation leaves the other region’s recovery unresolved.'

    monkeypatch.setattr(base, 'chat_completion', analyze)
    assert operation(agent, monkeypatch, 'analyze_material', {
        'mode': 'analysis', 'target_ids': [], 'material_ids': [], 'instructions': 'Assess the evidence coverage.',
        'domain': 'general',
    }) == {'continued': True}
    assert not last_result(agent).get('error')
    assert calls and gap_plan.GENERAL_GUIDANCE in calls[0]['sys_prompt']


def test_early_plan_receives_legal_guidance_before_a_skill_is_loaded(agent, monkeypatch):
    from backend.ai import agent_tools
    from backend.domains.legal.instructions import LEGAL_ISSUE_GUIDANCE

    configure_legal(agent, monkeypatch)
    description = next(tool['description'] for tool in agent_tools.definitions(agent)
                       if tool['name'] == 'save_gap_plan')
    assert gap_plan.GENERAL_PROCEDURE in description
    assert LEGAL_ISSUE_GUIDANCE in description
    data = json.loads(agent.data_json)
    data['_gap_plan']['domain'] = 'general'
    agent.data_json = json.dumps(data)
    description = next(tool['description'] for tool in agent_tools.definitions(agent)
                       if tool['name'] == 'save_gap_plan')
    assert gap_plan.GENERAL_PROCEDURE in description
    assert LEGAL_ISSUE_GUIDANCE not in description


def test_rejected_plan_leaves_no_partial_questions_or_plan_artifacts(agent, monkeypatch):
    configure_legal(agent, monkeypatch)
    first = service_question()
    invalid = {**first, 'gap_id': 'invented-gap-id', 'question': 'Does another source alter the result?'}
    assert operation(agent, monkeypatch, 'save_gap_plan', plan_arguments(gaps=[first, invalid])) == {'continued': True}
    assert last_result(agent)['error']
    assert research_follow_up.context(agent) == []
    assert AgentArtifact.query.filter_by(run_id=agent.id, kind='gap_plan').count() == 0
    assert AgentArtifact.query.filter_by(run_id=agent.id, kind='research_follow_up').count() == 0


def test_plan_source_draft_alias_has_actionable_guidance_and_recovers(agent, monkeypatch):
    configure_legal(agent, monkeypatch)
    args = plan_arguments()
    args['explicit_inputs'] = [{'item': 'Current draft already addresses the issue.', 'source': 'current_draft'}]
    assert operation(agent, monkeypatch, 'save_gap_plan', args) == {'continued': True}
    result = last_result(agent)
    assert result['error'] and result['code'] == 'research_invalid_artifact'
    assert result['issues'][0] == {'path': ['explicit_inputs', 0, 'source'],
                                   'code': 'draft_alias_not_source', 'received': 'current_draft'}
    assert 'editable working draft' in result['message']
    assert 'objective' in result['next_action'] and 'scope_limits' in result['next_action']
    assert 'not source' in result['next_action']
    groups = result['available_choices']['explicit_input_source_groups']
    assert groups['assignment'] == ['assignment', 'user request']
    file_id = json.loads(agent.data_json)['document_snapshot']['files'][0]['file_id']
    assert any(item['file_id'] == file_id and item['filename'] for item in groups['uploaded_sources'])
    assert isinstance(groups['original_reads'], list)
    assert AgentArtifact.query.filter_by(run_id=agent.id, kind='gap_plan').count() == 0
    assert research_follow_up.context(agent) == []
    args['explicit_inputs'][0]['source'] = 'assignment'
    assert operation(agent, monkeypatch, 'save_gap_plan', args) == {'continued': True}
    assert last_result(agent)['kind'] == 'gap_plan'


def test_plan_source_rejects_unknown_generated_and_unreturned_artifacts(agent, monkeypatch):
    from uuid import uuid4

    from backend.models import AgentStep
    from backend.util import workspace_service as service

    configure_legal(agent, monkeypatch)
    unknown = '00000000-0000-0000-0000-000000000000'
    args = plan_arguments()
    args['explicit_inputs'] = [{'item': 'Unknown record.', 'source': unknown}]
    assert operation(agent, monkeypatch, 'save_gap_plan', args) == {'continued': True}
    result = last_result(agent)
    assert result['issues'][0]['code'] == 'not_available'
    assert unknown in result['message'] and 'not an available original source/read artifact' in result['message']
    assert AgentArtifact.query.filter_by(run_id=agent.id, kind='gap_plan').count() == 0

    saved = save_plan(agent, monkeypatch, supersedes=None)
    args = plan_arguments(supersedes=saved['artifact_id'])
    args['explicit_inputs'] = [{'item': 'Prior saved plan.', 'source': saved['artifact_id']}]
    assert operation(agent, monkeypatch, 'save_gap_plan', args) == {'continued': True}
    result = last_result(agent)
    assert result['issues'][0]['code'] == 'non_original_artifact'
    assert 'saved gap_plan artifact' in result['message']
    assert AgentArtifact.query.filter_by(run_id=agent.id, kind='gap_plan').count() == 1

    step = AgentStep.query.filter_by(run_id=agent.id, state='ready').order_by(AgentStep.sequence.desc()).first()
    source_id = str(uuid4())
    db.session.add(AgentArtifact(id=source_id, run_id=agent.id, step_id=step.id, kind='source',
                                 content_json='{}', created_at=service.now()))
    db.session.commit()
    args['explicit_inputs'] = [{'item': 'Unreturned source artifact.', 'source': source_id}]
    assert operation(agent, monkeypatch, 'save_gap_plan', args) == {'continued': True}
    result = last_result(agent)
    assert result['issues'][0]['code'] == 'not_original_read'
    assert 'not returned by a successful original read' in result['message']


def test_plan_source_location_suffix_points_to_item(agent, monkeypatch):
    configure_legal(agent, monkeypatch)
    args = plan_arguments()
    args['explicit_inputs'] = [{'item': 'Assignment discussion.', 'source': 'assignment, Section 1'}]
    assert operation(agent, monkeypatch, 'save_gap_plan', args) == {'continued': True}
    result = last_result(agent)
    assert result['issues'][0]['code'] == 'location_in_source'
    assert 'put section/page locations in item, not source' in result['message']
    assert 'not source' in result['next_action']
    args['explicit_inputs'][0]['source'] = 'assignment'
    assert operation(agent, monkeypatch, 'save_gap_plan', args) == {'continued': True}
    assert last_result(agent)['kind'] == 'gap_plan'


def test_comparison_generators_inherit_legal_plan_requirement_and_block_judging(client, monkeypatch):
    from types import SimpleNamespace

    from backend.models import ConversationTurn, WorkspaceRun
    from backend.workspace import comparison_judges, comparisons
    from tests.test_comparison_generators import finish, operation as generator_operation, start
    from tests.test_workspace_api import new_chat

    monkeypatch.setitem(client.application.config, 'WORKSPACE_GAP_PLAN', True)
    monkeypatch.setitem(client.application.config, 'WORKSPACE_SAVED_DRAFT_REVIEW', False)
    monkeypatch.setitem(client.application.config, 'WORKSPACE_RESEARCH_FOLLOW_UP', False)
    monkeypatch.setenv('OPENAI_API_KEY', 'offline-placeholder')
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'offline-placeholder')
    monkeypatch.setattr(comparisons.start, 'apply_async', lambda **kwargs: None)
    monkeypatch.setattr(comparison_judges.advance, 'apply_async',
                        lambda **kwargs: pytest.fail('A judge was dispatched before both legal plans were satisfied.'))
    chat = new_chat(client)
    response = client.post('/api/workspace/conversations/' + chat['id'] + '/comparisons', json={
        'query': LEGAL_TASK, 'generator_models': ['openai-sol', 'deepseek-flash'],
        'judge_models': ['openai-sol'], 'run_id': 'wf_gap_comparison',
    })
    assert response.status_code == 202, response.json
    row = db.session.get(WorkspaceRun, response.json['run_id'])
    first, peer = start(SimpleNamespace(row=row))
    policies = [json.loads(run.data_json) for run in (row, first, peer)]
    assert all(data['_gap_plan'] == policies[0]['_gap_plan'] for data in policies)
    assert policies[0]['_gap_plan']['scope'] == 'substantive'
    assert all(not data.get('_saved_draft_review') and data['_research_follow_up'] for data in policies)
    assert generator_operation(peer, monkeypatch, 'save_gap_plan', plan_arguments()) == {'continued': True}
    finish(peer, monkeypatch, 'Saved peer legal review.')
    saved_peer = peer.result_json
    arguments = {'candidate_id': None, 'response': 'The legal review is complete.'}
    assert generator_operation(first, monkeypatch, 'complete_task', arguments) == {'continued': True}
    assert generator_operation(first, monkeypatch, 'complete_task', arguments) == {'stopped': True}
    rejected = AgentStep.query.filter_by(run_id=first.id, name='complete_task').all()
    assert len(rejected) == 2 and all(step.state == 'ready' for step in rejected)
    assert all(json.loads(step.result_json)['code'] == 'missing_gap_plan' for step in rejected)
    assert row.status == first.status == 'failed'
    assert peer.status == 'completed' and peer.result_json == saved_peer
    assert comparison_judges.judges(row)[0].status == 'pending'
    assert ConversationTurn.query.count() == 0
