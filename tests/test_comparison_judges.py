"""Comparison judging on fresh SQL databases with provider and broker doubles."""
import copy
import json
from types import SimpleNamespace

import pytest

from backend.ai import base, comparison_judge
from backend.ai.token_budget import ContextBudgetExceeded
from backend.database import db
from backend.models import AgentArtifact, AgentStep, ConversationTurn, WorkspaceRun
from backend.util import document_drafts, workspace_service as service, workspace_store
from backend.workspace import comparison_judges, comparisons, routes, state as workspace_state
from tests.test_comparison_generators import finish, operation, start
from tests.test_workspace_api import client, new_chat


def admit(client, monkeypatch, judge_models=None, run_id='wf_judged_comparison'):
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'offline-placeholder')
    monkeypatch.setenv('ZYX_SUBQ_KEY', 'offline-placeholder')
    monkeypatch.setattr(comparisons.start, 'apply_async', lambda **kwargs: None)
    monkeypatch.setattr(comparison_judges.advance, 'apply_async', lambda **kwargs: None)
    monkeypatch.setattr(workspace_state, '_enqueue_brief_update',
                        lambda *args, **kwargs: pytest.fail('Unselected comparison updated the conversation brief'))
    chat = new_chat(client)
    data = {'query': 'Write a summary.', 'generator_models': ['openai-sol', 'deepseek-flash'],
            'judge_models': ['subq-snap'] if judge_models is None else judge_models,
            'run_id': run_id}
    url = '/api/workspace/conversations/' + chat['id']
    if isinstance(data['judge_models'], list) and 'subq-snap' in data['judge_models']:
        # Historical Snap fixtures remain testable after removal from new choices.
        # Only fixture admission uses this override; real API calls below do not.
        selections = comparison_judge.selections
        with monkeypatch.context() as legacy:
            legacy.setattr(comparison_judge, 'selections', lambda keys: [
                comparison_judge.judge_entry(key) if key == 'subq-snap'
                else selections([key])[0] for key in keys])
            response = client.post(url + '/comparisons', json=data)
    else:
        response = client.post(url + '/comparisons', json=data)
    assert response.status_code == 202, response.json
    row = db.session.get(WorkspaceRun, response.json['run_id'])
    return SimpleNamespace(client=client, row=row, chat=chat, url=url, data=data)


@pytest.fixture
def judged(client, monkeypatch):
    return admit(client, monkeypatch)


def test_withheld_workspace_draft_preserves_peer_without_starting_judge(client, monkeypatch):
    from backend.util import draft_review

    monkeypatch.setitem(client.application.config, 'WORKSPACE_SAVED_DRAFT_REVIEW', True)
    comparison = admit(client, monkeypatch)
    a, b = start(comparison)
    assert all(not json.loads(row.data_json).get('_saved_draft_review') for row in (comparison.row, a, b))
    monkeypatch.setitem(client.application.config, 'WORKSPACE_SAVED_DRAFT_REVIEW', False)
    finish(b, monkeypatch, 'Saved peer result')
    peer = b.result_json
    review = {'review_id': 'review-a', 'candidate_id': 'candidate-a', 'candidate_digest': 'digest-a',
              'withheld': True, 'summary': 'The request needs the signed order.'}

    def preflight(row, step, candidate_id, review_id):
        assert row.id == a.id and step.name == 'complete_task'
        assert candidate_id is None and review_id == 'review-a'
        return review

    monkeypatch.setattr(draft_review, 'preflight', preflight)
    assert operation(a, monkeypatch, 'complete_task', {'response': 'Please provide the signed order.',
                     'candidate_id': None, 'draft_review_id': 'review-a'}) == {'withheld': True}
    assert a.status == comparison.row.status == 'failed'
    assert b.status == 'completed' and b.result_json == peer
    result = json.loads(a.result_json)
    assert result['error_code'] == 'draft_withheld' and result['draft_review'] == review
    assert result['response'] == 'Please provide the signed order.' and result['text'] is None
    assert comparison_judges.judges(comparison.row)[0].status == 'pending'
    assert ConversationTurn.query.count() == 0
    endpoint = f'/api/workspace/comparisons/{comparison.row.id}/generators/{a.id}/retry'
    assert client.post(endpoint).status_code == 400


def test_repeated_draft_review_rejection_preserves_observation_and_retries_fresh(judged, monkeypatch):
    from backend.util import draft_review

    a, b = start(judged)
    finish(b, monkeypatch, 'Preserved peer')
    initial = draft_review.preflight

    def preflight(row, step, candidate_id, review_id):
        raise draft_review.DraftReviewValidationError(
            'review_missing', 'candidate-a', 'Review the current draft before publication.')

    monkeypatch.setattr(draft_review, 'preflight', preflight)
    arguments = {'response': 'Attempted result', 'candidate_id': None}
    assert operation(a, monkeypatch, 'complete_task', arguments) == {'continued': True}
    assert operation(a, monkeypatch, 'complete_task', arguments) == {'stopped': True}
    assert a.status == judged.row.status == 'failed'
    rejected = AgentStep.query.filter_by(run_id=a.id, name='complete_task').all()
    assert len(rejected) == 2 and all(step.state == 'ready' for step in rejected)
    assert all(json.loads(step.result_json)['code'] == 'review_missing' for step in rejected)
    assert comparison_judges.judges(judged.row)[0].status == 'pending'
    endpoint = f'/api/workspace/comparisons/{judged.row.id}/generators/{a.id}/retry'
    assert judged.client.post(endpoint).status_code == 200
    assert 'draft_review_rejection' not in json.loads(a.payload_json)
    assert all(step.state == 'ready' for step in rejected)
    monkeypatch.setattr(draft_review, 'preflight', initial)
    finish(a, monkeypatch, 'Fresh final decision')
    assert a.status == 'completed' and json.loads(a.result_json)['response'] == 'Fresh final decision'


def test_open_research_question_blocks_generator_publication_and_judge_dispatch(client, monkeypatch):
    monkeypatch.setitem(client.application.config, 'WORKSPACE_RESEARCH_FOLLOW_UP', True)
    comparison = admit(client, monkeypatch)
    monkeypatch.setattr(comparison_judges.advance, 'apply_async',
                        lambda **kwargs: pytest.fail('A judge was dispatched with an incomplete generator.'))
    first, peer = start(comparison)
    assert all(json.loads(row.data_json)['_research_follow_up'] for row in (comparison.row, first, peer))
    finish(peer, monkeypatch, 'Saved peer result')
    peer_result = peer.result_json

    assert operation(first, monkeypatch, 'save_research_follow_up', {'action': 'open',
        'question': 'When did recovery end?', 'consequence': 'Confirm the timeline in the summary.'}) == {'continued': True}
    completion = {'response': 'The summary is ready.', 'candidate_id': None}
    assert operation(first, monkeypatch, 'complete_task', completion) == {'continued': True}
    assert operation(first, monkeypatch, 'complete_task', completion) == {'stopped': True}
    rejected = AgentStep.query.filter_by(run_id=first.id, name='complete_task').all()
    assert len(rejected) == 2 and all(step.state == 'ready' for step in rejected)
    assert all(json.loads(step.result_json)['code'] == 'research_follow_up_pending' for step in rejected)
    assert first.status == comparison.row.status == 'failed'
    assert peer.status == 'completed' and peer.result_json == peer_result
    assert comparison_judges.judges(comparison.row)[0].status == 'pending'
    assert ConversationTurn.query.count() == 0


def status(c):
    response = c.client.get('/api/workspace/comparisons/' + c.row.id)
    assert response.status_code == 200, response.json
    return response.json


def judge_view(c, judge):
    return next(value for value in status(c)['judges'] if value['run_id'] == judge.id)


def advance(judge, task_id=None):
    comparison_judges.advance.push_request(id=task_id or judge.expected_task_id)
    try:
        result = comparison_judges.advance.run(judge.id)
    finally:
        comparison_judges.advance.pop_request()
    db.session.expire_all()
    return result


def drain(judge, limit=20):
    for _ in range(limit):
        db.session.refresh(judge)
        if judge.status in ('completed', 'failed', 'cancelled'):
            return
        assert judge.expected_task_id, 'Judge has unfinished work but no saved task identity'
        advance(judge)
    pytest.fail('Judge did not reach a terminal status within its finite saved calls')


def fake_provider(monkeypatch, *, size=None, result=None, failure=None, close=False):
    prepared, invoked = [], []

    def prepare(evidence, selection, scope='combined', reverse=False):
        ids = [entry['generator_run_id'] for entry in evidence['results']]
        if reverse:
            ids.reverse()
        metadata = {'scope': scope, 'reverse': reverse}
        value = {'prompt': {'model': selection['model'], 'input': [
            {'role': 'user', 'content': json.dumps(metadata)}]},
            'tokens': size(scope, reverse) if size else 100, 'budget': 1000,
            'mapping': dict(zip(('A', 'B'), ids))}
        prepared.append({'evidence': copy.deepcopy(evidence), 'selection': copy.deepcopy(selection),
                         **metadata, 'prepared': copy.deepcopy(value)})
        return value

    def invoke(value, selection):
        metadata = json.loads(value['prompt']['input'][0]['content'])
        record = {**metadata, 'prepared': copy.deepcopy(value), 'selection': copy.deepcopy(selection)}
        invoked.append(record)
        if failure:
            failure(record)
        return result(record) if result else {'choice': 'tie' if close else 'A',
            'difference_tier': 'very_similar' if close else 'moderately_different',
            'explanation': 'Both answers cover the request.', 'remaining_issues': []}

    monkeypatch.setattr(comparison_judge, 'prepare', prepare)
    monkeypatch.setattr(comparison_judge, 'invoke', invoke)
    return SimpleNamespace(prepared=prepared, invoked=invoked)


def finish_generators(c, monkeypatch, *, with_output=False):
    generators = start(c)
    if with_output:
        monkeypatch.setattr(base, 'chat_completion_parse', lambda prompt, schema, **kwargs: schema(
            explicit_editor_write_requested=True, explicit_editor_change_prohibited=False,
            source_preservation_requested=False, reason='The user requested a draft.',
            supporting_wording='Write a summary.'))
        monkeypatch.setattr(document_drafts, 'write_document', lambda **kwargs:
            document_drafts.MarkdownDraftResult(title='Summary', markdown='Draft from ' + kwargs['model'],
                                              update_court_format=False))
    for index, generator in enumerate(generators):
        if with_output:
            assert operation(generator, monkeypatch, 'create_draft', {
                'instructions': 'Write the summary.', 'material_ids': [], 'domain': 'general'}) == {'continued': True}
            assert operation(generator, monkeypatch, 'complete_task', {
                'response': 'Answer ' + str(index), 'candidate_id': 'working_draft'}) == {'completed': True}
        else:
            finish(generator, monkeypatch, 'Answer ' + str(index))
    return generators


def test_judge_admission_is_idempotent_and_freezes_the_selection(judged):
    c = judged
    judges = comparison_judges.judges(c.row)
    assert len(judges) == 1 and judges[0].status == 'pending'
    assert judges[0].active_chat_thread_id is None
    assert json.loads(judges[0].data_json)['_comparison']['reverse_policy'] == 'close_results'
    assert len(status(c)['judges']) == 1
    before = WorkspaceRun.query.count()
    assert c.client.post(c.url + '/comparisons', json=c.data).status_code == 202
    assert WorkspaceRun.query.count() == before
    changed = {**c.data, 'judge_models': ['deepseek-flash']}
    assert c.client.post(c.url + '/comparisons', json=changed).status_code == 400
    assert WorkspaceRun.query.count() == before


def test_new_snap_judge_is_rejected_and_absent_from_public_catalog(client, monkeypatch):
    c = admit(client, monkeypatch, judge_models=['openai-sol'])
    catalog = client.get('/api/workspace/models')
    assert catalog.status_code == 200
    assert 'subq-snap' not in {entry['key'] for entry in catalog.json['judge_models']}
    assert 'subq-savant' in {entry['key'] for entry in catalog.json['models']}
    before = WorkspaceRun.query.count()
    response = client.post(c.url + '/comparisons', json={**c.data, 'run_id': 'wf_removed_snap',
                                                       'judge_models': ['subq-snap']})
    assert response.status_code == 400 and 'no longer selectable' in response.json['msg']
    assert WorkspaceRun.query.count() == before


def test_saved_comparison_replay_survives_removed_judge_credential(judged, monkeypatch):
    c = judged
    before = WorkspaceRun.query.count()
    original = c.row.data_json
    monkeypatch.delenv('ZYX_SUBQ_KEY')
    replay = c.client.post(c.url + '/comparisons', json=c.data)
    assert replay.status_code == 202, replay.json
    assert replay.json['run_id'] == c.row.id
    assert c.row.data_json == original and WorkspaceRun.query.count() == before
    fresh = c.client.post(c.url + '/comparisons', json={**c.data, 'run_id': 'wf_unavailable_judge'})
    assert fresh.status_code == 400
    assert WorkspaceRun.query.count() == before


@pytest.mark.parametrize('selected', [['unknown'], ['subq-snap', 'subq-snap'], 'subq-snap'])
def test_invalid_judge_selection_is_atomic(client, monkeypatch, selected):
    c = admit(client, monkeypatch)
    before = WorkspaceRun.query.count()
    response = c.client.post(c.url + '/comparisons', json={**c.data, 'run_id': 'wf_invalid_judges',
                                                         'judge_models': selected})
    assert response.status_code == 400
    assert WorkspaceRun.query.count() == before


def test_only_the_asking_generator_pauses_and_judges_wait_for_both(judged, monkeypatch):
    c = judged
    provider = fake_provider(monkeypatch)
    a, b = start(c)
    assert operation(a, monkeypatch, 'request_user_input', {'question': 'Which scope?', 'options': []}) == {'awaiting_confirmation': True}
    finish(b, monkeypatch)
    assert a.status == 'awaiting_user_confirmation' and b.status == 'completed'
    assert all(row.status == 'pending' for row in comparison_judges.judges(c.row))
    assert provider.invoked == []
    assert not status(c)['successful']
    response = c.client.post(f'/api/workspace/comparisons/{c.row.id}/generators/{a.id}/confirm',
                             json={'decision': {'answer': 'Summarize everything.'}})
    assert response.status_code == 200
    finish(a, monkeypatch)
    judge = comparison_judges.judges(c.row)[0]
    assert c.row.active_chat_thread_id == c.row.chat_thread_id
    drain(judge)
    assert judge.status == 'completed' and status(c)['successful']
    assert len(provider.invoked) == 1


def test_completed_judgment_freezes_input_and_does_not_publish(judged, monkeypatch):
    c = judged
    provider = fake_provider(monkeypatch)
    original = copy.deepcopy(workspace_store.load(c.row.chat_thread_id)['draft'])
    a, b = finish_generators(c, monkeypatch, with_output=True)
    judge = comparison_judges.judges(c.row)[0]
    drain(judge)
    assert judge.status == 'completed'
    assert [(x['scope'], x['reverse']) for x in provider.invoked] == [('combined', False)]
    evidence = provider.prepared[0]['evidence']
    assert evidence['user_request'] == c.data['query']
    assert [entry['generator_run_id'] for entry in evidence['results']] == [a.id, b.id]
    assert all(entry['final_response'] and entry['output']['markdown'] for entry in evidence['results'])
    saved = AgentArtifact.query.filter_by(kind='judge_input').all()
    assert saved, 'The complete judge input must survive reload independently of mutable UI state'
    before = [(item.id, item.content_json) for item in saved]
    status(c)
    assert [(item.id, item.content_json) for item in AgentArtifact.query.filter_by(kind='judge_input')] == before
    assert ConversationTurn.query.count() == 0
    assert workspace_store.load(c.row.chat_thread_id)['draft'] == original
    assert c.row.active_chat_thread_id is None


@pytest.mark.parametrize('difference,call_count', [('moderately_different', 1), ('very_similar', 2)])
def test_last_prompt_comparison_end_to_end_with_real_assembly_and_provider_boundary(judged, monkeypatch, difference, call_count):
    from backend.ai.providers import subq_decisions
    from backend.workspace import comparison_judge_input
    c = judged
    requests = []
    monkeypatch.setattr(comparison_judge_input, '_step_materials',
                        lambda *a: pytest.fail('New comparison collected all step materials'))
    def decide(state, questions, **kwargs):
        requests.append(state)
        return {'answers': {'choice': {'type': 'choice', 'choice': 'A'},
                            'difference_tier': {'type': 'choice', 'choice': difference}}}
    monkeypatch.setattr(subq_decisions, 'decide', decide)
    generators = finish_generators(c, monkeypatch, with_output=True)
    before = [row.result_json for row in generators]
    judge = comparison_judges.judges(c.row)[0]
    drain(judge)
    assert judge.status == 'completed', judge.error_message
    assert status(c)['successful']
    assert judge_view(c, judge)['results'][0]['preferred_generator_run_id'] == generators[0].id
    assert len(requests) == call_count and 'could affect your preference' in requests[0]
    call = judge_view(c, judge)['calls'][0]
    assert sum(call['input_token_breakdown'].values()) == call['tokens']
    assert 'Answer 0' in requests[0] and 'Answer 1' in requests[0]
    frozen = json.loads(AgentArtifact.query.filter_by(run_id=judge.id, kind='judge_input').one().content_json)
    for reverse, request in zip((False, True), requests):
        state, mapping = comparison_judge._state(frozen, 'combined', reverse)
        assert request == comparison_judge.LAST_PROMPT_INSTRUCTIONS + '\n\n' + state
        expected = list(reversed(generators)) if reverse else generators
        assert mapping == {'A': expected[0].id, 'B': expected[1].id}
    if call_count == 2:
        assert judge_view(c, judge)['order_disagreement'] == ['combined']
    assert frozen['format_version'] == 3 and frozen['shared_materials']
    assert all(item['last_prompt'] for item in frozen['results'])
    assert AgentArtifact.query.filter_by(kind='completion_prompt').count() == 2
    assert [row.result_json for row in generators] == before
    assert ConversationTurn.query.count() == 0


def test_legacy_failed_judge_retry_keeps_exact_request_and_input(judged, monkeypatch):
    from backend.ai.providers import subq_decisions
    from backend.workspace import comparison_judge_input
    c = judged
    data = json.loads(c.row.data_json)
    data['_comparison'].pop('judge_input_version')
    c.row.data_json = json.dumps(data)
    judge = comparison_judges.judges(c.row)[0]
    data = json.loads(judge.data_json)
    data['_comparison'].pop('reverse_policy')
    judge.data_json = json.dumps(data)
    db.session.commit()
    requests = []
    def decide(state, questions, **kwargs):
        requests.append(state)
        if len(requests) == 1:
            raise ValueError('Offline transient failure')
        return {'answers': {'choice': {'type': 'choice', 'choice': 'tie'},
                            'difference_tier': {'type': 'choice', 'choice': 'very_similar'}}}
    monkeypatch.setattr(subq_decisions, 'decide', decide)
    generators = finish_generators(c, monkeypatch)
    before = [row.result_json for row in generators]
    judge = comparison_judges.judges(c.row)[0]
    drain(judge)
    assert judge.status == 'failed'
    saved = AgentArtifact.query.filter_by(run_id=judge.id, kind='judge_input').one()
    frozen = saved.content_json
    assert 'format_version' not in json.loads(frozen)
    monkeypatch.setattr(comparison_judge_input, 'build', lambda *a: pytest.fail('Rebuilt legacy input'))
    response = c.client.post(f'/api/workspace/comparisons/{c.row.id}/judges/{judge.id}/retry')
    assert response.status_code == 200, response.json
    drain(judge)
    assert judge.status == 'completed', judge.error_message
    assert requests == [requests[0], requests[0]] and saved.content_json == frozen
    assert [row.result_json for row in generators] == before


def test_duplicate_refresh_and_task_delivery_do_not_duplicate_judging(judged, monkeypatch):
    c = judged
    provider = fake_provider(monkeypatch, close=True)
    finish_generators(c, monkeypatch)
    judge = comparison_judges.judges(c.row)[0]
    task_id = judge.expected_task_id
    count = WorkspaceRun.query.count()
    for _ in range(3):
        comparisons.refresh(c.row)
    assert WorkspaceRun.query.count() == count
    advance(judge)
    invoked = len(provider.invoked)
    assert advance(judge, task_id=task_id) == {'stale': True}
    assert len(provider.invoked) == invoked
    drain(judge)
    assert len(provider.invoked) == 2
    assert len(comparison_judges.calls(judge)) == 2
    assert advance(judge, task_id=task_id) == {'stale': True}
    assert len(provider.invoked) == 2


def test_concurrent_duplicate_judge_delivery_calls_provider_once(judged, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    c = judged
    entered, release = Event(), Event()
    provider = fake_provider(monkeypatch)
    original_invoke = comparison_judge.invoke

    def blocked(value, selection):
        entered.set()
        assert release.wait(timeout=15)
        return original_invoke(value, selection)

    monkeypatch.setattr(comparison_judge, 'invoke', blocked)
    finish_generators(c, monkeypatch)
    judge = comparison_judges.judges(c.row)[0]
    task_id, judge_id = judge.expected_task_id, judge.id
    app = c.client.application

    def delivered():
        with app.app_context():
            return advance(db.session.get(WorkspaceRun, judge_id), task_id=task_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(delivered)
        try:
            assert entered.wait(timeout=15)
            second = pool.submit(delivered)
            assert second.result(timeout=15) == {'stale': True}
        finally:
            release.set()
        first.result(timeout=15)
    db.session.expire_all()
    drain(judge)
    assert len(provider.invoked) == 1


def test_reconciliation_dispatches_judge_work_to_the_judge_task(judged, monkeypatch):
    from datetime import timedelta
    from backend import agent_tasks
    from backend.workspace.execution import reconcile_runs
    fake_provider(monkeypatch)
    finish_generators(judged, monkeypatch)
    judge = comparison_judges.judges(judged.row)[0]
    task_id = judge.expected_task_id
    judge.updated_at = service.now() - timedelta(seconds=31)
    db.session.commit()
    delivered = []
    monkeypatch.setattr(comparison_judges.advance, 'apply_async', lambda **kwargs: delivered.append(kwargs))
    monkeypatch.setattr(agent_tasks.advance, 'apply_async',
                        lambda **kwargs: pytest.fail('Judge recovery was dispatched into the generator loop'))
    reconcile_runs.run()
    assert len(delivered) == 1
    assert delivered[0]['args'] == [judge.id] and delivered[0]['task_id'] == task_id
    # Parent and child are both scanned; the SQL reservation prevents a duplicate
    # recovery delivery, including a second immediate reconciliation pass.
    reconcile_runs.run()
    assert len(delivered) == 1


def test_old_failure_callback_cannot_fail_the_next_or_retried_judge_call(judged, monkeypatch):
    provider = fake_provider(monkeypatch, close=True)
    finish_generators(judged, monkeypatch)
    judge = comparison_judges.judges(judged.row)[0]
    original_task = judge.expected_task_id
    advance(judge)
    assert judge.status == 'running' and judge.expected_task_id != original_task
    assert service.fail_task(original_task, 'Delayed prior-call failure') is False
    assert judge.status == 'running'
    retry_task = judge.expected_task_id
    service.stop(judge, 'Interrupted second call')
    response = judged.client.post(f'/api/workspace/comparisons/{judged.row.id}/judges/{judge.id}/retry')
    assert response.status_code == 200, response.json
    assert judge.expected_task_id != retry_task
    assert service.fail_task(retry_task, 'Delayed pre-retry failure') is False
    drain(judge)
    assert judge.status == 'completed' and len(provider.invoked) == 2


def test_lost_judge_lease_preserves_earlier_verdict_and_retries_only_unfinished_work(judged, monkeypatch):
    from datetime import timedelta
    from backend.workspace.execution import claim_workflow, stop_owned_workflow
    provider = fake_provider(monkeypatch, close=True)
    finish_generators(judged, monkeypatch)
    judge = comparison_judges.judges(judged.row)[0]
    advance(judge)
    saved = next(call for call in comparison_judges.calls(judge) if call.state == 'ready')
    saved_identity = (saved.id, saved.result_json, saved.arguments_json)
    task_id = judge.expected_task_id
    token = claim_workflow(judge.id, task_id=task_id)
    assert token
    pending = next(call for call in comparison_judges.calls(judge) if call.state == 'queued')
    pending.state = 'running'
    judge.lease_until = service.now() - timedelta(seconds=1)
    db.session.commit()
    service.check_failure(judge)
    assert judge.status == 'failed' and pending.state == 'failed'
    assert (saved.id, saved.result_json, saved.arguments_json) == saved_identity
    response = judged.client.post(f'/api/workspace/comparisons/{judged.row.id}/judges/{judge.id}/retry')
    assert response.status_code == 200, response.json
    assert service.fail_task(task_id, 'Late dead-worker callback') is False
    stop_owned_workflow(judge.id, token, 'Late worker result')
    assert judge.status == 'running'
    drain(judge)
    assert judge.status == 'completed' and len(provider.invoked) == 2
    assert (saved.id, saved.result_json, saved.arguments_json) == saved_identity


@pytest.mark.parametrize('choice,difference,expected', [
    ('A', 'identical', False), ('B', 'identical', False), ('tie', 'identical', False),
    ('insufficient_evidence', 'identical', False),
    ('A', 'very_similar', True), ('B', 'very_similar', True), ('tie', 'very_similar', True),
    ('insufficient_evidence', 'very_similar', False),
    ('A', 'moderately_different', False), ('B', 'moderately_different', False),
    ('tie', 'moderately_different', True), ('insufficient_evidence', 'moderately_different', False),
    ('A', 'significantly_different', False), ('B', 'significantly_different', False),
    ('tie', 'significantly_different', True), ('insufficient_evidence', 'significantly_different', False),
])
@pytest.mark.parametrize('tokens', [100, 950])
def test_close_result_trigger_ignores_input_size_and_never_repeats_reversal(choice, difference, expected, tokens):
    row = SimpleNamespace(data_json=json.dumps({'_comparison': {'reverse_policy': 'close_results'}}))
    args = {'reverse': False, 'prepared': {'tokens': tokens, 'budget': 1000}}
    result = {'choice': choice, 'difference_tier': difference}
    assert comparison_judges._should_reverse(row, args, result) is expected
    assert not comparison_judges._should_reverse(row, {**args, 'reverse': True}, result)


@pytest.mark.parametrize('tokens,expected_calls', [(100, 1), (800, 2)])
def test_saved_judge_without_policy_keeps_original_threshold(judged, monkeypatch, tokens, expected_calls):
    provider = fake_provider(monkeypatch, size=lambda scope, reverse: tokens)
    judge = comparison_judges.judges(judged.row)[0]
    data = json.loads(judge.data_json)
    data['_comparison'].pop('reverse_policy')
    judge.data_json = json.dumps(data)
    db.session.commit()
    finish_generators(judged, monkeypatch)
    drain(judge)
    assert judge.status == 'completed' and len(provider.invoked) == expected_calls
    assert 'reverse_policy' not in json.loads(judge.data_json)['_comparison']


def test_large_clear_preference_finishes_without_reversal_or_reopening(judged, monkeypatch):
    provider = fake_provider(monkeypatch, size=lambda scope, reverse: 950)
    finish_generators(judged, monkeypatch)
    judge = comparison_judges.judges(judged.row)[0]
    drain(judge)
    saved = [(step.id, step.arguments_json, step.result_json) for step in comparison_judges.calls(judge)]
    assert judge.status == 'completed' and len(provider.invoked) == 1
    chosen = comparisons.generators(judged.row)[0]
    assert judged.client.post(f'/api/workspace/comparisons/{judged.row.id}/select',
                              json={'generator_run_id': chosen.id}).status_code == 200
    assert judged.client.post(judged.url + '/comparisons', json=judged.data).status_code == 202
    comparisons.refresh(judged.row)
    assert [(step.id, step.arguments_json, step.result_json) for step in comparison_judges.calls(judge)] == saved
    assert len(provider.invoked) == 1


def test_close_call_reverses_order_and_normalizes_the_winner(judged, monkeypatch):
    c = judged
    ids = [row.id for row in comparisons.generators(c.row)]
    def result(record):
        choice = next(key for key, uid in record['prepared']['mapping'].items() if uid == ids[0])
        return {'choice': choice, 'difference_tier': 'very_similar',
                'explanation': 'The first generator is more complete.', 'remaining_issues': []}
    provider = fake_provider(monkeypatch, result=result)
    finish_generators(c, monkeypatch)
    judge = comparison_judges.judges(c.row)[0]
    drain(judge)
    view = judge_view(c, judge)
    assert [(x['scope'], x['reverse']) for x in provider.invoked] == [('response', False), ('response', True)]
    calls = [call for call in view['calls'] if call['state'] == 'ready']
    assert len(calls) == 2
    assert all(call['result']['preferred_generator_run_id'] == ids[0] for call in calls)
    assert not view['order_disagreement']


def test_reversed_winners_are_reported_as_order_disagreement(judged, monkeypatch):
    provider = fake_provider(monkeypatch, size=lambda scope, reverse: 900, result=lambda record: {
        'choice': 'A', 'difference_tier': 'very_similar', 'explanation': 'Prefer the first presentation.',
        'remaining_issues': []})
    finish_generators(judged, monkeypatch)
    judge = comparison_judges.judges(judged.row)[0]
    drain(judge)
    assert len(provider.invoked) == 2
    assert judge_view(judged, judge)['order_disagreement']


def test_combined_preflight_overflow_splits_without_sending_oversized_input(judged, monkeypatch):
    provider = fake_provider(monkeypatch, size=lambda scope, reverse: 1200 if scope == 'combined' else 100)
    finish_generators(judged, monkeypatch, with_output=True)
    judge = comparison_judges.judges(judged.row)[0]
    drain(judge)
    assert judge.status == 'completed'
    assert {(x['scope'], x['reverse']) for x in provider.invoked} == {('response', False), ('output', False)}
    assert all(x['prepared']['tokens'] <= x['prepared']['budget'] for x in provider.invoked)


def test_split_scopes_reverse_independently_and_execute_sequentially(judged, monkeypatch):
    provider = fake_provider(monkeypatch,
        size=lambda scope, reverse: 1200 if scope == 'combined' else 100,
        result=lambda record: {'choice': 'A',
            'difference_tier': 'very_similar' if record['scope'] == 'response' else 'moderately_different',
            'explanation': 'Scope-specific comparison.', 'remaining_issues': []})
    finish_generators(judged, monkeypatch, with_output=True)
    judge = comparison_judges.judges(judged.row)[0]
    advance(judge)
    assert [(item['scope'], item['reverse']) for item in provider.invoked] == [('response', False)]
    assert judge.status == 'running'
    drain(judge)
    assert [(item['scope'], item['reverse']) for item in provider.invoked] == [
        ('response', False), ('output', False), ('response', True)]
    assert judge.status == 'completed'


def test_reversed_failure_retry_preserves_first_verdict_and_frozen_request(judged, monkeypatch):
    fail = [True]
    def failure(record):
        if record['reverse'] and fail[0]:
            raise ValueError('Offline reversed-call failure')
    provider = fake_provider(monkeypatch, close=True, failure=failure)
    generators = finish_generators(judged, monkeypatch)
    results = [row.result_json for row in generators]
    judge = comparison_judges.judges(judged.row)[0]
    drain(judge)
    first, reverse = comparison_judges.calls(judge)
    saved = (first.id, first.arguments_json, first.result_json)
    reverse_request = reverse.arguments_json
    assert judge.status == 'failed' and judge_view(judged, judge)['partial']
    fail[0] = False
    response = judged.client.post(f'/api/workspace/comparisons/{judged.row.id}/judges/{judge.id}/retry')
    assert response.status_code == 200, response.json
    drain(judge)
    assert judge.status == 'completed' and len(comparison_judges.calls(judge)) == 2
    assert [item['reverse'] for item in provider.invoked] == [False, True, True]
    assert (first.id, first.arguments_json, first.result_json) == saved
    assert reverse.arguments_json == reverse_request
    assert [row.result_json for row in generators] == results


def test_cancellation_before_reversal_preserves_first_verdict(judged, monkeypatch):
    provider = fake_provider(monkeypatch, close=True)
    finish_generators(judged, monkeypatch)
    judge = comparison_judges.judges(judged.row)[0]
    advance(judge)
    first = comparison_judges.calls(judge)[0]
    saved = first.result_json
    task_id = judge.expected_task_id
    response = judged.client.post(f'/api/workspace/comparisons/{judged.row.id}/cancel')
    assert response.status_code == 200, response.json
    assert advance(judge, task_id=task_id) == {'stale': True}
    assert first.result_json == saved and len(provider.invoked) == 1


def test_provider_reported_combined_overflow_also_splits(judged, monkeypatch):
    def failure(record):
        if record['scope'] == 'combined':
            raise ContextBudgetExceeded('Provider input exceeded context', tokens=1200, budget=1000)
    provider = fake_provider(monkeypatch, failure=failure)
    finish_generators(judged, monkeypatch, with_output=True)
    judge = comparison_judges.judges(judged.row)[0]
    drain(judge)
    assert judge.status == 'completed'
    assert [x['scope'] for x in provider.invoked].count('combined') == 1
    assert {x['scope'] for x in provider.invoked} == {'combined', 'response', 'output'}
    assert not judge_view(judged, judge)['partial']


def test_split_response_and_output_preferences_are_not_merged_into_a_winner(judged, monkeypatch):
    provider = fake_provider(monkeypatch,
        size=lambda scope, reverse: 1200 if scope == 'combined' else 100,
        result=lambda record: {'choice': 'A' if record['scope'] == 'response' else 'B',
            'difference_tier': 'moderately_different', 'explanation': 'Scope-specific preference.',
            'remaining_issues': []})
    finish_generators(judged, monkeypatch, with_output=True)
    judge = comparison_judges.judges(judged.row)[0]
    drain(judge)
    view = judge_view(judged, judge)
    assert judge.status == 'completed' and view['response_output_disagreement']
    assert not view['order_disagreement']
    assert len(provider.invoked) == len(view['results']) == 2
    assert len({value['preferred_generator_run_id'] for value in view['results']}) == 2
    assert ConversationTurn.query.count() == 0


def test_one_oversized_split_scope_keeps_the_other_result(judged, monkeypatch):
    provider = fake_provider(monkeypatch, size=lambda scope, reverse: 1200 if scope != 'output' else 100)
    finish_generators(judged, monkeypatch, with_output=True)
    judge = comparison_judges.judges(judged.row)[0]
    drain(judge)
    view = judge_view(judged, judge)
    assert judge.status == 'failed' and view['partial']
    assert [x['scope'] for x in provider.invoked] == ['output']
    assert any(call['scope'] == 'output' and call['state'] == 'ready' for call in view['calls'])
    assert any(call['scope'] == 'response' and call['state'] == 'failed' for call in view['calls'])


def test_response_only_overflow_is_saved_without_calling_a_provider(judged, monkeypatch):
    provider = fake_provider(monkeypatch, size=lambda scope, reverse: 1200)
    finish_generators(judged, monkeypatch)
    judge = comparison_judges.judges(judged.row)[0]
    drain(judge)
    view = judge_view(judged, judge)
    assert judge.status == 'failed' and not view['partial']
    assert provider.invoked == []
    assert [(call['scope'], call['state']) for call in view['calls']] == [('response', 'failed')]


def test_shared_source_overflow_is_not_silently_truncated(judged, monkeypatch):
    from backend.workspace import comparison_judge_input
    original_build = comparison_judge_input.build
    source = 'Accepted source text. ' * 100

    def with_large_shared_source(row):
        evidence = original_build(row)
        evidence['user_uploaded_documents'] = [{'origin': 'user_uploaded_document',
            'filename': 'source.txt', 'text': source, 'prepared_artifact_id': 'offline-source'}]
        return evidence

    monkeypatch.setattr(comparison_judge_input, 'build', with_large_shared_source)
    provider = fake_provider(monkeypatch, size=lambda scope, reverse: len(source))
    finish_generators(judged, monkeypatch, with_output=True)
    judge = comparison_judges.judges(judged.row)[0]
    drain(judge)
    view = judge_view(judged, judge)
    assert judge.status == 'failed' and not view['partial']
    assert provider.invoked == []
    assert {call['scope'] for call in view['calls'] if call['state'] == 'failed'} == {'response', 'output'}
    frozen = AgentArtifact.query.filter_by(run_id=judge.id, kind='judge_input').one()
    assert json.loads(frozen.content_json)['user_uploaded_documents'][0]['text'] == source
    assert all(item['evidence']['user_uploaded_documents'][0]['text'] == source for item in provider.prepared)


def test_input_assembly_failure_is_independent_and_can_be_retried(client, monkeypatch):
    from backend.workspace import comparison_judge_input
    c = admit(client, monkeypatch, judge_models=['subq-snap', 'deepseek-flash'])
    provider = fake_provider(monkeypatch)
    original_build = comparison_judge_input.build
    fail_first = [True]

    def build(row):
        if fail_first[0]:
            fail_first[0] = False
            raise ValueError('Offline input extraction failure')
        return original_build(row)

    monkeypatch.setattr(comparison_judge_input, 'build', build)
    generators = finish_generators(c, monkeypatch)
    snapshots = [row.result_json for row in generators]
    failed, successful = comparison_judges.judges(c.row)
    drain(failed)
    assert failed.status == 'failed' and provider.invoked == []
    drain(successful)
    assert successful.status == 'completed'
    prior = successful.result_json
    response = c.client.post(f'/api/workspace/comparisons/{c.row.id}/judges/{failed.id}/retry')
    assert response.status_code == 200, response.json
    drain(failed)
    assert failed.status == 'completed' and successful.result_json == prior
    assert [row.result_json for row in generators] == snapshots
    assert len(provider.invoked) == 2


def test_failed_first_order_does_not_launch_reverse_and_retry_keeps_successful_judge(client, monkeypatch):
    c = admit(client, monkeypatch, judge_models=['subq-snap', 'deepseek-flash'])
    fail_snap = [True]
    def failure(record):
        if record['selection']['key'] == 'subq-snap' and fail_snap[0]:
            raise ValueError('Offline judge failure')
    provider = fake_provider(monkeypatch, close=True, failure=failure)
    finish_generators(c, monkeypatch)
    snap, other = comparison_judges.judges(c.row)
    drain(snap)
    assert snap.status == 'failed'
    assert [(x['scope'], x['reverse']) for x in provider.invoked] == [('response', False)]
    drain(other)
    other_result = other.result_json
    other_steps = [(s.id, s.result_json) for s in AgentStep.query.filter_by(run_id=other.id)]
    fail_snap[0] = False
    response = c.client.post(f'/api/workspace/comparisons/{c.row.id}/judges/{snap.id}/retry')
    assert response.status_code == 200, response.json
    drain(snap)
    assert snap.status == other.status == 'completed'
    assert other.result_json == other_result
    assert [(s.id, s.result_json) for s in AgentStep.query.filter_by(run_id=other.id)] == other_steps
    assert len([x for x in provider.invoked if x['selection']['key'] == 'subq-snap']) == 3
    assert status(c)['successful']


def test_partial_retry_preserves_successful_scope_and_generator_outputs(judged, monkeypatch):
    from backend.workspace import comparison_judge_input
    c = judged
    fail_output = [True]
    def failure(record):
        if record['scope'] == 'output' and fail_output[0]:
            raise ValueError('Offline output judge failure')
    provider = fake_provider(monkeypatch, size=lambda scope, reverse: 1200 if scope == 'combined' else 100,
                             failure=failure)
    generators = finish_generators(c, monkeypatch, with_output=True)
    generator_results = [row.result_json for row in generators]
    judge = comparison_judges.judges(c.row)[0]
    drain(judge)
    assert judge.status == 'failed' and judge_view(c, judge)['partial']
    saved = [(call['call_id'], call['result']) for call in judge_view(c, judge)['calls'] if call['state'] == 'ready']
    monkeypatch.setattr(comparison_judge_input, 'build', lambda row: pytest.fail('Retry rebuilt frozen judge input'))
    fail_output[0] = False
    response = c.client.post(f'/api/workspace/comparisons/{c.row.id}/judges/{judge.id}/retry')
    assert response.status_code == 200, response.json
    drain(judge)
    assert judge.status == 'completed'
    assert [row.result_json for row in generators] == generator_results
    assert [(call['call_id'], call['result']) for call in judge_view(c, judge)['calls'] if call['call_id'] in {uid for uid, _ in saved}] == saved
    assert [x['scope'] for x in provider.invoked].count('response') == 1
    assert [x['scope'] for x in provider.invoked].count('output') == 2


@pytest.mark.parametrize('changed', ['account', 'source'])
def test_authorization_changes_stop_pending_judge_calls(judged, monkeypatch, changed):
    from backend.models import User
    from backend.util import document_preparation
    provider = fake_provider(monkeypatch, close=True)
    finish_generators(judged, monkeypatch)
    judge = comparison_judges.judges(judged.row)[0]
    advance(judge)
    assert len(provider.invoked) == 1 and judge.status == 'running'
    if changed == 'account':
        db.session.get(User, judged.row.user_id).is_disabled = True
        db.session.commit()
    else:
        def changed_source(*args, **kwargs):
            raise document_preparation.PreparationError('source_changed', 'An accepted source version changed.')
        monkeypatch.setattr(document_preparation, 'validate_snapshot', changed_source)
    advance(judge)
    assert judge.status == 'failed'
    assert len(provider.invoked) == 1
    view = comparison_judges.status(judge)
    assert view['partial'] and len(view['results']) == 1
    assert ConversationTurn.query.count() == 0


def test_cancellation_fences_late_judge_delivery_and_keeps_completed_generators(judged, monkeypatch):
    c = judged
    provider = fake_provider(monkeypatch)
    generators = finish_generators(c, monkeypatch)
    results = [row.result_json for row in generators]
    judge = comparison_judges.judges(c.row)[0]
    task_id = judge.expected_task_id
    response = c.client.post(f'/api/workspace/comparisons/{c.row.id}/cancel')
    assert response.status_code == 200 and response.json['status'] == 'cancelled'
    assert judge.status == 'cancelled'
    assert advance(judge, task_id=task_id) == {'stale': True}
    assert provider.invoked == []
    assert [row.result_json for row in generators] == results
    assert c.client.post(f'/api/workspace/comparisons/{c.row.id}/judges/{judge.id}/retry').status_code == 400


def test_cancellation_during_provider_call_rejects_the_late_answer(judged, monkeypatch):
    c = judged

    def cancel_while_invoking(record):
        response = c.client.post(f'/api/workspace/comparisons/{c.row.id}/cancel')
        assert response.status_code == 200 and response.json['status'] == 'cancelled'

    provider = fake_provider(monkeypatch, failure=cancel_while_invoking)
    generators = finish_generators(c, monkeypatch)
    original = [row.result_json for row in generators]
    judge = comparison_judges.judges(c.row)[0]
    assert advance(judge) == {'stale': True}
    assert judge.status == 'cancelled' and len(provider.invoked) == 1
    view = comparison_judges.status(judge)
    assert view['results'] == []
    assert all(call['result'] is None for call in view['calls'])
    assert [row.result_json for row in generators] == original
    assert ConversationTurn.query.count() == 0


def test_judge_membership_and_ownership(judged, monkeypatch):
    c = judged
    assert c.client.post(f'/api/workspace/comparisons/{c.row.id}/judges/wf_unrelated/retry').status_code == 404
    monkeypatch.setattr(routes, 'current_user', SimpleNamespace(id=2))
    assert c.client.get(f'/api/workspace/comparisons/{c.row.id}').status_code == 404
    judge = comparison_judges.judges(c.row)[0]
    assert c.client.post(f'/api/workspace/comparisons/{c.row.id}/judges/{judge.id}/retry').status_code == 404


def test_explicit_judge_rerun_reuses_frozen_input_and_preserves_all_original_work(judged, monkeypatch):
    from backend.workspace import comparison_judge_input
    c = judged
    provider = fake_provider(monkeypatch)
    generators = finish_generators(c, monkeypatch, with_output=True)
    original = comparison_judges.judges(c.row)[0]
    drain(original)
    original_snapshot = (original.data_json, original.result_json, original.updated_at)
    generator_snapshots = [(row.result_json, row.updated_at) for row in generators]
    calls_before = [(row.id, row.arguments_json, row.result_json) for row in comparison_judges.calls(original)]
    frozen = AgentArtifact.query.filter_by(run_id=original.id, kind='judge_input').one().content_json
    output_before = copy.deepcopy(workspace_store.load(c.row.chat_thread_id)['draft'])
    monkeypatch.setattr(comparison_judge_input, 'build', lambda *args: pytest.fail('Rerun rebuilt saved input'))
    fresh = comparison_judges.rerun(original, 'wf_judge_rerun')
    assert fresh.id != original.id and comparisons.details(fresh)['rerun_of'] == original.id
    assert comparison_judges.rerun(original, fresh.id).id == fresh.id
    assert len(comparison_judges.judges(c.row)) == 2
    assert AgentArtifact.query.filter_by(run_id=fresh.id, kind='judge_input').one().content_json == frozen
    drain(fresh)
    assert fresh.status == original.status == 'completed'
    assert len(provider.invoked) == 2
    assert provider.prepared[0]['evidence'] == provider.prepared[1]['evidence']
    assert (original.data_json, original.result_json, original.updated_at) == original_snapshot
    assert [(row.result_json, row.updated_at) for row in generators] == generator_snapshots
    assert [(row.id, row.arguments_json, row.result_json) for row in comparison_judges.calls(original)] == calls_before
    assert workspace_store.load(c.row.chat_thread_id)['draft'] == output_before
    assert ConversationTurn.query.count() == 0
    assert judge_view(c, fresh)['rerun_of'] == original.id
    assert c.row.active_chat_thread_id is None


@pytest.mark.parametrize('problem', ['adopted', 'changed_output', 'missing_input', 'failed_judge', 'cancelled'])
def test_judge_rerun_rejects_unavailable_or_changed_comparison(judged, monkeypatch, problem):
    c = judged
    fake_provider(monkeypatch)
    generators = finish_generators(c, monkeypatch)
    original = comparison_judges.judges(c.row)[0]
    drain(original)
    if problem == 'adopted':
        assert c.client.post(f'/api/workspace/comparisons/{c.row.id}/select',
                             json={'generator_run_id': generators[0].id}).status_code == 200
    elif problem == 'changed_output':
        workspace_store.document_for_chat(c.row.chat_thread_id).draft_version += 1
    elif problem == 'missing_input':
        db.session.delete(AgentArtifact.query.filter_by(run_id=original.id, kind='judge_input').one())
    elif problem == 'failed_judge':
        original.status = 'failed'
    else:
        c.row.status = 'cancelled'
    db.session.commit()
    before = WorkspaceRun.query.count()
    with pytest.raises((ValueError, service.WorkflowStopped)):
        comparison_judges.rerun(original, 'wf_forbidden_judge_rerun')
    db.session.rollback()
    assert WorkspaceRun.query.count() == before
