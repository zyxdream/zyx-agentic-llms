"""Optional review, durable error feedback and bounded recovery in the real SQL loop."""
import json
from types import SimpleNamespace

import pytest

from backend import agent_tasks, workspace_runs
from backend.ai import base
from backend.database import db
from backend.models import AgentArtifact, AgentStep
from backend.util import agent_context, draft_review, workspace_service
from tests.test_agent_controller import agent, last_result, operation
from tests.test_document_preparation import app
from tests.test_saved_draft_review import SOURCE, REPORT, REVIEW, complete, source_draft


def install_reviewer(monkeypatch, behavior):
    prior = base.chat_completion_parse
    calls = []
    def parse(prompt, schema, **kwargs):
        if schema is agent_tasks.EditorWriteCheck:
            return prior(prompt, schema, **kwargs)
        evidence = json.loads(prompt.rsplit('Original evidence:\n', 1)[1])
        calls.append((prompt, schema, kwargs))
        original = next(item for item in evidence if SOURCE in item['text'])
        value = {'delivery': 'draft', 'summary': 'Checked the supplied record.', 'findings': [{
            'previous_finding_id': None, 'issue': 'Rollback timing', 'draft_excerpt': SOURCE,
            'evidence_ids': [original['artifact_id']], 'outcome': 'supported',
            'explanation': 'The source establishes the start time.', 'missing_evidence': None}], 'plan_dispositions': []}
        return behavior(len(calls), prompt, schema, value)
    monkeypatch.setattr(base, 'chat_completion_parse', parse)
    return calls


def disposition(source=0, target=0, outcome='corrected', reason='Corrected the invalid field using the supplied evidence.'):
    return {'rejected_finding_index': source, 'finding_index': target, 'outcome': outcome, 'reason': reason}


@pytest.mark.parametrize('legacy_flag', [False, True])
def test_publication_without_review_ignores_legacy_policy(source_draft, monkeypatch, legacy_flag):
    source_draft.data_json = json.dumps({**json.loads(source_draft.data_json), '_saved_draft_review': legacy_flag})
    db.session.commit()
    assert complete(source_draft, monkeypatch, None) == {'completed': True}
    assert not json.loads(source_draft.result_json).get('draft_review')


def test_invalid_reference_is_retained_and_corrective_review_gets_feedback(source_draft, app, monkeypatch):
    row = source_draft
    def behavior(count, prompt, schema, value):
        if count == 1:
            value['findings'][0].update(evidence_ids=['wrong-original-read-id'], explanation='REJECTED_OUTPUT_ONLY')
            # A misbehaving provider can bypass its schema; application validation must still work.
            return draft_review.ReviewResult.model_validate(value)
        assert 'Previous rejected attempt:' in prompt and 'wrong-original-read-id' in prompt
        value['correction_dispositions'] = [disposition()]
        return schema.model_validate(value)
    calls = install_reviewer(monkeypatch, behavior)
    assert operation(row, monkeypatch, 'analyze_material', REVIEW) == {'continued': True}
    error = last_result(row)
    assert error['code'] == 'review_invalid_evidence' and error['retryable']
    assert row.status == 'running' and error['has_error_details']
    assert AgentArtifact.query.filter_by(run_id=row.id, kind='draft_review').count() == 0
    step_id = error['diagnostic_step_id']
    response = app.test_client().get(f'/api/workspace/runs/{row.id}/steps/{step_id}/diagnostics')
    assert response.status_code == 200 and response.headers['Cache-Control'] == 'no-store'
    assert response.json['diagnostics']['attempts'][0]['rejected_output']['findings'][0]['evidence_ids'] == ['wrong-original-read-id']
    groups = agent_context._groups(row, -1)
    assert 'REJECTED_OUTPUT_ONLY' not in json.dumps([g.items for g in groups])
    assert 'REJECTED_OUTPUT_ONLY' not in agent_context._readable(groups)
    assert 'wrong-original-read-id' in json.dumps([g.items for g in groups])
    assert operation(row, monkeypatch, 'analyze_material', REVIEW) == {'continued': True}
    accepted = last_result(row)
    assert not accepted.get('error') and len(calls) == 2
    assert complete(row, monkeypatch, accepted['artifact_id']) == {'completed': True}
    assert AgentArtifact.query.filter_by(run_id=row.id, kind='draft').count() == 1


def test_two_bad_reviews_do_not_strand_assignment_or_repeat_provider(source_draft, monkeypatch):
    def bad(count, prompt, schema, value):
        value['findings'][0]['evidence_ids'] = ['not-supplied']
        return draft_review.ReviewResult.model_validate(value)
    calls = install_reviewer(monkeypatch, bad)
    for _ in range(3):
        assert operation(source_draft, monkeypatch, 'analyze_material', REVIEW) == {'continued': True}
    assert len(calls) == 2 and last_result(source_draft)['code'] == 'review_retry_limit'
    assert last_result(source_draft)['retryable'] is False
    assert complete(source_draft, monkeypatch, None, message='Saved the report; independent review did not complete.') == {'completed': True}
    assert not json.loads(source_draft.result_json).get('draft_review')


def test_retry_preserves_diagnostics_of_reused_step(source_draft, app, monkeypatch):
    def behavior(count, prompt, schema, value):
        if count == 1:
            value['findings'][0]['draft_excerpt'] = 'Absent draft text'
            return schema.model_validate(value)
        assert 'Previous rejected attempt:' in prompt
        value['correction_dispositions'] = [disposition()]
        return schema.model_validate(value)
    install_reviewer(monkeypatch, behavior)
    operation(source_draft, monkeypatch, 'analyze_material', REVIEW)
    step_id = last_result(source_draft)['diagnostic_step_id']
    step = db.session.get(AgentStep, step_id)
    step.state = 'failed'
    workspace_service.stop(source_draft, 'Simulated interrupted dispatch after saving feedback.')
    assert app.test_client().post(f'/api/workspace/runs/{source_draft.id}/retry').status_code == 200
    from tests.test_agent_controller import tick
    assert tick(source_draft) == {'continued': True}
    result = json.loads(db.session.get(AgentStep, step_id).result_json)
    assert len(result['diagnostics']['attempts']) == 2 and result['has_error_details']
    assert result['kind'] == 'draft_review'


def test_error_details_cannot_be_read_by_another_user(source_draft, app, monkeypatch):
    install_reviewer(monkeypatch, lambda n, p, schema, value: None)
    operation(source_draft, monkeypatch, 'analyze_material', REVIEW)
    step = last_result(source_draft)['diagnostic_step_id']
    monkeypatch.setattr(workspace_runs, 'current_user', SimpleNamespace(id=2))
    assert app.test_client().get(f'/api/workspace/runs/{source_draft.id}/steps/{step}/diagnostics').status_code == 404


def test_review_schema_rejects_nonselectable_identifiers_and_supports_empty_scope():
    schema, bounded = draft_review._response_model([{'artifact_id': 'upload-real'}])
    assert bounded and 'upload-real' in json.dumps(schema.model_json_schema())
    assert 'enum' not in json.dumps(draft_review._response_model([{'artifact_id': 'x' * 16000}])[0].model_json_schema()['$defs']['Finding']['properties']['evidence_ids'])
    empty, bounded = draft_review._response_model([])
    assert bounded and 'maxItems' in json.dumps(empty.model_json_schema())


def test_review_honors_focus_skill_and_material_purpose(source_draft, monkeypatch):
    from backend.ai.skills import GENERAL_REVIEW
    source = AgentArtifact.query.filter_by(run_id=source_draft.id, kind='source').first()
    calls = install_reviewer(monkeypatch, lambda count, prompt, schema, value: schema.model_validate(value))
    args = {**REVIEW, 'instructions': 'Check the event time without expanding the assignment.',
            'skill_ids': ['general-review'], 'material_ids': [source.id],
            'material_uses': [{'artifact_id': source.id, 'purpose': 'Evidence for the incident chronology.'}]}
    operation(source_draft, monkeypatch, 'analyze_material', args)
    assert not last_result(source_draft).get('error')
    prompt, _, kwargs = calls[0]
    assert args['instructions'] in prompt and 'Evidence for the incident chronology.' in prompt
    assert GENERAL_REVIEW.analysis in kwargs['sys_prompt']
    evidence = json.loads(prompt.rsplit('Original evidence:\n', 1)[1])
    assert all('original_artifact_ids' not in item and 'prepared_artifact_id' not in item for item in evidence)


def test_follow_up_error_has_choices_and_can_be_corrected(source_draft, monkeypatch):
    from backend.util import research_follow_up
    source_draft.data_json = json.dumps({**json.loads(source_draft.data_json), '_research_follow_up': True})
    db.session.commit()
    source = AgentArtifact.query.filter_by(run_id=source_draft.id, kind='source').first()
    operation(source_draft, monkeypatch, 'save_research_follow_up', {
        'action': 'open', 'question': 'When did rollback start?', 'consequence': 'The report must give the correct start time.',
        'source_artifact_id': source.id})
    question_id = last_result(source_draft)['question_id']
    resolve = {'action': 'resolve', 'question_id': question_id, 'outcome': 'answered',
               'finding': 'The report uses the source start time.', 'evidence_artifact_id': source.id,
               'quote': 'An invented source quotation.'}
    operation(source_draft, monkeypatch, 'save_research_follow_up', resolve)
    error = last_result(source_draft)
    assert error['code'] == 'research_quote_mismatch' and error['has_error_details']
    assert error['issues'][0]['path'] == ['quote']
    assert source.id in [item['evidence_artifact_id'] for item in error['available_choices']['original_reads']]
    assert research_follow_up.pending(source_draft)[0]['question_id'] == question_id
    operation(source_draft, monkeypatch, 'save_research_follow_up', {**resolve, 'quote': SOURCE})
    assert not last_result(source_draft).get('error') and not research_follow_up.pending(source_draft)


@pytest.mark.parametrize('name', ['revise_draft', 'analyze_material'])
def test_provider_deadline_is_not_invalid_input_and_keeps_completed_work(source_draft, monkeypatch, name):
    from backend.util import document_drafts
    from tests.test_agent_controller import state

    before = state(source_draft)
    artifacts = {item.id: item.content_json for item in AgentArtifact.query.filter_by(run_id=source_draft.id)}
    calls = []

    def timeout(*args, **kwargs):
        calls.append(1)
        raise base.ProviderDeadlineExceeded('The operation cannot fit another attempt in its 600s budget.',
            operation='chat_completion_parse' if name == 'revise_draft' else 'chat_completion',
            elapsed=364.0, attempts=2, diagnostics={
                'request_id': 'request-deadline', 'headers': {'Authorization': 'PRIVATE_HEADER'},
                'provider_attempts': [{'response_id': 'response-partial', 'output_text': 'PARTIAL_VISIBLE_OUTPUT',
                                       'output_availability': 'partial', 'request': 'PRIVATE_REQUEST'}]})

    monkeypatch.setattr(document_drafts, 'write_document', timeout)
    monkeypatch.setattr(base, 'chat_completion', timeout)
    args = {'instructions': 'Use the existing evidence.', 'material_ids': [], 'domain': 'general'}
    if name == 'analyze_material':
        args['target_ids'] = ['working_draft']
    else:
        args.update(target='working_draft', revision_mode='general_revision')
    assert operation(source_draft, monkeypatch, name, args) == {'continued': True}
    result = last_result(source_draft)
    assert result['code'] == 'provider_deadline_exceeded' and result['retryable'], result
    assert result['issues'] == [] and 'time budget' in result['message']
    assert 'retry is not automatic' in result['next_action']
    receipt, = result['diagnostics']['attempts']
    assert receipt['stage'] == 'provider_execution' and receipt['exception_type'] == 'ProviderDeadlineExceeded'
    assert receipt['elapsed_seconds'] == 364.0 and receipt['provider_attempt_count'] == 2
    assert receipt['provider']['request_id'] == 'request-deadline'
    assert receipt['provider']['provider_attempts'][0]['output_text'] == 'PARTIAL_VISIBLE_OUTPUT'
    assert 'PRIVATE_HEADER' not in json.dumps(result) and 'PRIVATE_REQUEST' not in json.dumps(result)
    replay = json.dumps([group.items for group in agent_context._groups(source_draft, -1)])
    assert 'provider_deadline_exceeded' in replay and 'PARTIAL_VISIBLE_OUTPUT' not in replay
    assert len(calls) == 1 and source_draft.status == 'running' and state(source_draft) == before
    assert {item.id: item.content_json for item in AgentArtifact.query.filter_by(run_id=source_draft.id)} == artifacts
    assert complete(source_draft, monkeypatch, None,
        message='Saved the existing report; the additional check did not complete.') == {'completed': True}
    assert state(source_draft)['draft']['markdown'] == REPORT


def test_nonprovider_value_error_remains_a_validation_failure(source_draft, monkeypatch):
    from backend.util import document_drafts

    def invalid(**kwargs):
        raise ValueError('The requested change is invalid.')

    monkeypatch.setattr(document_drafts, 'write_document', invalid)
    operation(source_draft, monkeypatch, 'revise_draft', {
        'instructions': 'Draft.', 'material_ids': [], 'domain': 'general',
        'target': 'working_draft', 'revision_mode': 'general_revision'})
    result = last_result(source_draft)
    assert result['code'] == 'tool_validation_failed'
    assert result['diagnostics']['attempts'][0]['stage'] == 'tool_validation'


def test_optional_reviewer_deadlines_do_not_reset_retry_allowance(source_draft, monkeypatch):
    def timeout(count, prompt, schema, value):
        raise base.ProviderDeadlineExceeded('Reviewer operation exhausted its budget.',
            operation='chat_completion_parse', elapsed=300.0, attempts=1,
            diagnostics={'request_id': f'review-request-{count}'})

    calls = install_reviewer(monkeypatch, timeout)
    receipts = []
    for expected_retryable in (True, False):
        operation(source_draft, monkeypatch, 'analyze_material', REVIEW)
        result = last_result(source_draft)
        assert result['code'] == 'provider_deadline_exceeded'
        assert result['retryable'] is expected_retryable
        receipt, = result['diagnostics']['attempts']
        assert receipt['stage'] == 'provider_execution' and receipt['review_invoked']
        assert receipt['provider_attempt_count'] == 1
        assert 'validation_message' not in receipt
        receipts.append(receipt)
    assert receipts[0]['review_state_key'] == receipts[1]['review_state_key']
    operation(source_draft, monkeypatch, 'analyze_material', REVIEW)
    assert last_result(source_draft)['code'] == 'review_retry_limit' and len(calls) == 2
    assert AgentArtifact.query.filter_by(run_id=source_draft.id, kind='draft_review').count() == 0
    assert complete(source_draft, monkeypatch, None,
        message='Saved the report; the optional review timed out.') == {'completed': True}


def test_legacy_tool_replay_bytes_are_unchanged_without_diagnostics():
    from backend.util.tool_errors import controller_output
    legacy = '{"z": 1, "a": [2, 3]}'
    assert controller_output(legacy) == legacy
    result = json.loads(controller_output('{"error":true,"diagnostics":{"attempts":[{"rejected_output":"PRIVATE_BODY"}]}}'))
    assert result == {'error': True}


def test_issue_plan_source_error_identifies_field_and_available_choices(source_draft, monkeypatch):
    from tests.test_gap_plan import plan_arguments
    data = json.loads(source_draft.data_json)
    data.update(_research_follow_up=True, _gap_plan={'enabled': True, 'domain': 'general',
        'scope': 'substantive', 'reason': 'Substantive supplied-record exercise.'})
    source_draft.data_json = json.dumps(data)
    db.session.commit()
    source = AgentArtifact.query.filter_by(run_id=source_draft.id, kind='source').first()
    args = plan_arguments(domain='general')
    args['explicit_inputs'] = [{'item': 'The incident chronology is supplied.', 'source': source.id + ', Section 1'}]
    operation(source_draft, monkeypatch, 'save_gap_plan', args)
    error = last_result(source_draft)
    assert error['error'] and error['has_error_details']
    assert error['code'] == 'research_invalid_artifact'
    assert error['issues'][0]['path'] == ['explicit_inputs', 0, 'source']
    assert 'assignment' in error['available_choices']['explicit_input_sources']
    assert source.id in [item['evidence_artifact_id'] for item in error['available_choices']['original_reads']]
    assert 'not source' in error['next_action']
    groups = error['available_choices']['explicit_input_source_groups']
    assert groups['assignment'] == ['assignment', 'user request']
    assert {'file_id', 'filename'} <= set(groups['uploaded_sources'][0])
    assert {'artifact_id', 'kind'} <= set(groups['original_reads'][0])
    args['explicit_inputs'][0]['source'] = source.id
    operation(source_draft, monkeypatch, 'save_gap_plan', args)
    assert last_result(source_draft)['kind'] == 'gap_plan'


def test_manual_open_reuses_the_question_already_created_by_a_plan(agent, monkeypatch):
    from backend.util import research_follow_up
    from tests.test_gap_plan import plan_arguments
    data = json.loads(agent.data_json)
    data.update(_research_follow_up=True, _gap_plan={'enabled': True, 'domain': 'general', 'scope': 'substantive', 'reason': 'Substantive supplied-record exercise.'})
    agent.data_json = json.dumps(data)
    db.session.commit()
    question = 'Does the source establish recovery?'
    consequence = 'The completion claim depends on a confirmed recovery time.'
    args = plan_arguments(domain='general', gaps=[{'question': question, 'consequence': consequence,
        'category': 'Evidence', 'next_action': 'Read the event record.', 'material': True}])
    operation(agent, monkeypatch, 'save_gap_plan', args)
    existing = last_result(agent)['plan']['gaps'][0]['question_id']
    operation(agent, monkeypatch, 'save_research_follow_up', {
        'action': 'open', 'question': question.upper(), 'consequence': consequence})
    assert last_result(agent)['question_id'] == existing
    assert len(research_follow_up.context(agent)) == 1


def test_failed_review_requires_a_fresh_decision_before_queued_publication(source_draft, monkeypatch):
    from tests.test_agent_controller import call, tick, state
    install_reviewer(monkeypatch, lambda count, prompt, schema, value: None)
    review_call = call('analyze_material', REVIEW, call_id='review')
    publish_call = call('complete_task', {'candidate_id': 'working_draft', 'response': 'Everything was verified.'}, call_id='publish')
    decision = {**review_call, 'output': [*review_call['output'], publish_call['output'][-1]]}
    monkeypatch.setattr(base, 'responses_completion', lambda request: decision)
    assert tick(source_draft) == {'continued': True}
    assert tick(source_draft) == {'continued': True}
    skipped = last_result(source_draft)
    assert skipped['code'] == 'skipped_after_tool_error'
    assert source_draft.status == 'running' and not state(source_draft)['chat_history']
    assert complete(source_draft, monkeypatch, None, message='Saved the report; the optional independent review did not complete.') == {'completed': True}


def test_new_original_evidence_allows_a_new_review_attempt(source_draft, monkeypatch):
    from tests.test_saved_draft_review import read_source, LATE_SOURCE
    def bad(count, prompt, schema, value):
        value['findings'][0]['evidence_ids'] = ['not-supplied']
        return draft_review.ReviewResult.model_validate(value)
    calls = install_reviewer(monkeypatch, bad)
    for _ in range(2):
        operation(source_draft, monkeypatch, 'analyze_material', REVIEW)
    assert len(calls) == 2 and last_result(source_draft)['retryable'] is False
    read_source(source_draft, monkeypatch, 'new-evidence.txt', LATE_SOURCE)
    operation(source_draft, monkeypatch, 'analyze_material', REVIEW)
    assert len(calls) == 3 and last_result(source_draft)['retryable'] is True
    assert 'Previous rejected attempt:' not in calls[-1][0]


def test_expired_worker_cannot_append_error_diagnostics(agent, monkeypatch):
    from datetime import timedelta
    from tests.test_agent_controller import choose, tick
    from backend.workspace.execution import stop_owned_workflow
    choose(monkeypatch, 'list_documents', {})
    assert tick(agent) == {'continued': True}
    step = AgentStep.query.filter_by(run_id=agent.id, state='queued', kind='tool').one()
    step.state = 'running'
    agent.lease_token = 'expired-token'
    agent.lease_until = workspace_service.now() - timedelta(seconds=1)
    db.session.commit()
    stop_owned_workflow(agent.id, 'expired-token', 'The prior worker expired.', step_id=step.id, error_type='LateFailure')
    assert db.session.get(AgentStep, step.id).result_json is None


def test_optional_review_with_findings_is_not_an_approval_gate(source_draft, monkeypatch):
    def review_with_issue(count, prompt, schema, value):
        value['findings'][0].update(outcome='needs_revision', explanation='The recovery status needs qualification.')
        return schema.model_validate(value)
    install_reviewer(monkeypatch, review_with_issue)
    operation(source_draft, monkeypatch, 'analyze_material', REVIEW)
    result = last_result(source_draft)
    assert result['findings'][0]['outcome'] == 'needs_revision'
    assert complete(source_draft, monkeypatch, result['artifact_id'],
        message='Saved the report with the recorded review findings; recovery status remains unverified.') == {'completed': True}
    saved = json.loads(source_draft.result_json)['draft_review']
    assert saved['review_id'] == result['artifact_id'] and not saved['withheld']


@pytest.mark.parametrize('treatment', ['retained', 'withdrawn', 'omitted'])
def test_correction_accounts_for_both_rejected_findings(source_draft, monkeypatch, treatment):
    def behavior(count, prompt, schema, value):
        second = {**value['findings'][0], 'issue': 'Support update',
                  'draft_excerpt': 'Customer support sent an update.',
                  'explanation': 'The supplied record includes the support update.'}
        if count == 1:
            value['findings'].append(second)
            value['findings'][0]['evidence_ids'] = ['wrong-reference']
            return draft_review.ReviewResult.model_validate(value)
        assert '"rejected_finding_indices": [0, 1]' in prompt
        value['correction_dispositions'] = [disposition()]
        if treatment == 'retained':
            value['findings'].append(second)
            value['correction_dispositions'].append(disposition(1, 1, 'retained', 'The finding is unchanged.'))
        elif treatment == 'withdrawn':
            value['correction_dispositions'].append(disposition(1, None, 'withdrawn',
                'This supported detail duplicates the first source check; no additional defect is asserted.'))
        return schema.model_validate(value)
    calls = install_reviewer(monkeypatch, behavior)
    operation(source_draft, monkeypatch, 'analyze_material', REVIEW)
    first = last_result(source_draft)
    assert first['code'] == 'review_invalid_evidence'
    parent_id = first['diagnostics']['attempts'][0]['attempt_id']
    operation(source_draft, monkeypatch, 'analyze_material', REVIEW)
    result = last_result(source_draft)
    receipt = result['diagnostics']['attempts'][0]
    assert receipt['procedure_version'] == 2
    assert receipt['prior_attempt_id'] == parent_id and receipt['prior_finding_count'] == 2
    assert len(calls) == 2
    if treatment == 'omitted':
        assert result['code'] == 'review_missing_correction_dispositions' and not result['retryable']
        assert result['issues'][0]['missing_rejected_finding_indices'] == [1]
        assert AgentArtifact.query.filter_by(run_id=source_draft.id, kind='draft_review').count() == 0
        operation(source_draft, monkeypatch, 'analyze_material', REVIEW)
        assert len(calls) == 2 and last_result(source_draft)['code'] == 'review_retry_limit'
        assert complete(source_draft, monkeypatch, None,
            message='Saved the report; the optional review correction did not finish.') == {'completed': True}
    else:
        assert not result.get('error')
        saved = json.loads(db.session.get(AgentArtifact, result['artifact_id']).content_json)
        assert saved['prior_attempt_id'] == parent_id and saved['procedure_version'] == 2
        assert saved['correction_dispositions'] == result['correction_dispositions']
        assert len(saved['findings']) == (2 if treatment == 'retained' else 1)


@pytest.mark.parametrize(('items', 'code', 'field'), [
    ([disposition(1)], 'review_invalid_rejected_finding_index', 'rejected_finding_index'),
    ([disposition(), disposition()], 'review_invalid_rejected_finding_index', 'rejected_finding_index'),
    ([disposition(target=2)], 'review_invalid_correction_target', 'finding_index'),
    ([disposition(target=None)], 'review_invalid_correction_target', 'finding_index'),
    ([disposition(outcome='withdrawn')], 'review_withdrawn_finding_has_target', 'finding_index'),
    ([disposition(outcome='retained')], 'review_changed_retained_finding', 'outcome'),
])
def test_correction_mapping_errors_identify_the_field(items, code, field):
    finding = {'previous_finding_id': None, 'issue': 'Timing', 'draft_excerpt': SOURCE,
        'evidence_ids': ['upload-original'], 'outcome': 'supported', 'explanation': 'The record confirms it.', 'missing_evidence': None}
    result = draft_review.ReviewResult.model_validate({'delivery': 'draft', 'summary': 'Checked.',
        'findings': [finding], 'correction_dispositions': items})
    prior = {'rejected_output': {'findings': [{**finding, 'explanation': 'The earlier explanation.'}]}}
    with pytest.raises(ValueError) as exc:
        draft_review._correction_dispositions(result, prior)
    assert exc.value.details['code'] == code
    assert exc.value.details['issues'][0]['path'][-1] == field


def test_correction_mapping_cannot_collapse_two_findings_into_one():
    finding = {'previous_finding_id': None, 'issue': 'Timing', 'draft_excerpt': SOURCE,
        'evidence_ids': ['upload-original'], 'outcome': 'supported', 'explanation': 'The record confirms it.', 'missing_evidence': None}
    result = draft_review.ReviewResult.model_validate({'delivery': 'draft', 'summary': 'Checked.',
        'findings': [finding], 'correction_dispositions': [disposition(), disposition(1)]})
    with pytest.raises(ValueError) as exc:
        draft_review._correction_dispositions(result, {'rejected_output': {'findings': [finding, finding]}})
    assert exc.value.details['code'] == 'review_invalid_correction_target'


def test_initial_review_cannot_claim_a_correction_and_malformed_candidate_can_be_withdrawn():
    finding = {'previous_finding_id': None, 'issue': 'Timing', 'draft_excerpt': SOURCE,
        'evidence_ids': ['upload-original'], 'outcome': 'supported', 'explanation': 'The record confirms it.', 'missing_evidence': None}
    result = draft_review.ReviewResult.model_validate({'delivery': 'draft', 'summary': 'Checked.',
        'findings': [finding], 'correction_dispositions': [disposition(0, None, 'withdrawn', 'The entry is not a structured finding.')]})
    with pytest.raises(ValueError) as exc:
        draft_review._correction_dispositions(result, None)
    assert exc.value.details['code'] == 'review_unexpected_correction_dispositions'
    assert draft_review._correction_dispositions(result, {'rejected_output': {'findings': ['unstructured entry']}})


@pytest.mark.parametrize('reason', ['', '   '])
def test_correction_requires_an_explanation(reason):
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        draft_review.CorrectionDisposition.model_validate(disposition(reason=reason))


@pytest.mark.parametrize('unavailable', [None, {'visible_text': '{"findings": [', 'availability': 'partial'}, {'summary': 'No array.'}])
def test_correction_does_not_invent_unobservable_findings(source_draft, monkeypatch, unavailable):
    def behavior(count, prompt, schema, value):
        if count == 1:
            if unavailable is not None:
                calls[-1][2]['diagnostics']['provider_attempts'] = [
                    {'output_text': json.dumps(unavailable), 'output_availability': 'partial'}]
            return None
        assert 'no extractable findings array' in prompt
        return schema.model_validate(value)
    calls = install_reviewer(monkeypatch, behavior)
    operation(source_draft, monkeypatch, 'analyze_material', REVIEW)
    operation(source_draft, monkeypatch, 'analyze_material', REVIEW)
    result = last_result(source_draft)
    assert not result.get('error') and result['correction_dispositions'] == []
    assert result['diagnostics']['attempts'][0]['prior_finding_count'] is None


@pytest.mark.parametrize('version', [None, 1, 2, 99])
def test_review_versions_preserve_old_records_and_reject_unknown_references(source_draft, monkeypatch, version):
    install_reviewer(monkeypatch, lambda count, prompt, schema, value: schema.model_validate(value))
    operation(source_draft, monkeypatch, 'analyze_material', REVIEW)
    accepted = last_result(source_draft)
    artifact = db.session.get(AgentArtifact, accepted['artifact_id'])
    value = json.loads(artifact.content_json)
    assert value['procedure_version'] == 2
    if version is None:
        value.pop('procedure_version')
    else:
        value['procedure_version'] = version
    artifact.content_json = json.dumps(value)
    db.session.commit()
    original = artifact.content_json
    outcome = complete(source_draft, monkeypatch, artifact.id)
    if version == 99:
        assert outcome == {'continued': True}
        assert last_result(source_draft)['code'] == 'unsupported_draft_review_version'
    else:
        assert outcome == {'completed': True}
    assert db.session.get(AgentArtifact, artifact.id).content_json == original


def test_version_change_does_not_reset_saved_review_allowance(source_draft, monkeypatch):
    def bad(count, prompt, schema, value):
        value['findings'][0]['evidence_ids'] = ['not-supplied']
        return draft_review.ReviewResult.model_validate(value)
    calls = install_reviewer(monkeypatch, bad)
    operation(source_draft, monkeypatch, 'analyze_material', REVIEW)
    step = AgentStep.query.filter_by(run_id=source_draft.id, name='analyze_material').one()
    value = json.loads(step.result_json)
    value['diagnostics']['attempts'][0]['procedure_version'] = 1
    step.result_json = json.dumps(value)
    db.session.commit()
    for _ in range(2):
        operation(source_draft, monkeypatch, 'analyze_material', REVIEW)
    assert len(calls) == 2 and last_result(source_draft)['code'] == 'review_retry_limit'


def test_edit_after_rejection_starts_new_review_without_old_correction_mappings(source_draft, monkeypatch):
    from backend.util import document_drafts
    def behavior(count, prompt, schema, value):
        if count == 1:
            value['findings'][0]['evidence_ids'] = ['wrong-reference']
            return draft_review.ReviewResult.model_validate(value)
        assert 'Previous rejected attempt:' not in prompt
        return schema.model_validate(value)
    install_reviewer(monkeypatch, behavior)
    operation(source_draft, monkeypatch, 'analyze_material', REVIEW)
    assert last_result(source_draft)['error']
    monkeypatch.setattr(document_drafts, 'write_document', lambda **kwargs: document_drafts.apply_revision(
        kwargs['target'], document_drafts.MarkdownRevisionResult(mode='patch', title=None, markdown=None,
            update_court_format=False, replacements=[{'old_text': 'Customer support sent an update.',
                                                     'new_text': 'Customer support sent an update. Recovery time remains unverified.'}])))
    operation(source_draft, monkeypatch, 'revise_draft', {'target': 'working_draft', 'revision_mode': 'general_revision',
        'instructions': 'Qualify the recovery-time limitation.', 'material_ids': [], 'domain': 'general'})
    assert not last_result(source_draft).get('error')
    operation(source_draft, monkeypatch, 'analyze_material', REVIEW)
    result = last_result(source_draft)
    assert result['kind'] == 'draft_review' and result['correction_dispositions'] == []
    assert result['diagnostics']['attempts'][0]['prior_attempt_id'] is None


@pytest.mark.parametrize(('update', 'field'), [
    ({'draft_excerpt': None}, 'draft_excerpt'),
    ({'evidence_ids': []}, 'evidence_ids'),
    ({'outcome': 'qualified', 'missing_evidence': None}, 'missing_evidence'),
])
def test_review_support_errors_have_precise_paths(update, field):
    value = {'delivery': 'draft', 'summary': 'Checked.', 'findings': [{
        'previous_finding_id': None, 'issue': 'Timing', 'draft_excerpt': SOURCE, 'evidence_ids': ['upload-original'],
        'outcome': 'supported', 'explanation': 'The record confirms it.', 'missing_evidence': None, **update}]}
    result = draft_review.ReviewResult.model_validate(value)
    with pytest.raises(ValueError) as exc:
        draft_review._findings(result, {'format_version': 2, 'source_format': 'markdown', 'markdown': SOURCE},
            {'materials': [{'artifact_id': 'upload-original'}], 'unavailable': []}, [])
    assert exc.value.details['issues'][0]['path'] == ['findings', 0, field]
