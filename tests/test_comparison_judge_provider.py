"""Offline provider and prompt boundaries for advisory comparison judges."""
import copy
import json

import pytest

from backend.ai import base, comparison_judge as judge, model_catalog
from backend.ai.providers import subq_decisions
from backend.ai.token_budget import ContextBudgetExceeded, SAFETY_MARGIN, estimate_text_tokens
from tests.util import sse


@pytest.fixture
def evidence():
    return {
        'user_request': 'Compare the supplied contracts.',
        'user_uploaded_documents': [{'filename': 'request.pdf', 'text': 'Shared original user document'}],
        'earlier_conversation_and_starting_output': {'conversation': 'Earlier user request', 'output': 'Starting Output'},
        'judge_results': 'DO NOT INCLUDE PRIOR VERDICTS',
        'results': [
            {'generator_run_id': uid, 'clarifications': [{'answer': 'Confirmed scope ' + label}],
             'excerpts_from_user_uploaded_documents': [{'origin': 'user_upload', 'text': 'Uploaded clause ' + label}],
             'external_sources_found_or_read': [
                 {'evidence_type': 'read_passage', 'original_text': 'Original external passage ' + label},
                 {'evidence_type': 'found_source', 'url': 'https://example.test/' + label, 'snippet': 'Search snippet ' + label}],
             'material_generated_during_agent_steps': [{'origin': 'model_generated', 'independent_evidence': False, 'text': 'Generated note ' + label}],
             'final_response': 'Final response ' + label,
             'output': {'markdown': 'Output body ' + label},
             'generated_files': [{'filename': 'Generated file ' + label + '.xlsx'}]}
            for uid, label in [('run-left', 'LEFT'), ('run-right', 'RIGHT')]
        ]}


@pytest.fixture(autouse=True)
def offline_settings(monkeypatch):
    for name in ('OPENAI_API_KEY', 'ZYX_SUBQ_KEY', 'DEEPSEEK_API_KEY'):
        monkeypatch.setenv(name, 'offline-placeholder')
    monkeypatch.setattr(base, 'sleep', lambda _: None)
    monkeypatch.setattr(base, 'OPENAI_STREAMING', True)


def verdict():
    return {'choice': 'A', 'difference_tier': 'moderately_different',
            'explanation': 'A follows the requested scope more clearly.',
            'consistent_findings': ['Both identify the governing deadline.'],
            'inconsistent_or_misaligned': ['[Upload-verified] Only A quotes the amended date.'],
            'remaining_issues': []}


def test_optional_selection_and_saved_limits():
    assert judge.selections(None) == []
    entries = judge.selections(['openai-sol', 'deepseek-flash', 'subq-savant'])
    assert len(entries) == 3
    assert all(value['key'] != 'subq-snap' for value in judge.candidates())
    assert judge.judge_entry('subq-snap')['context_limit'] == 393216  # Historical requests.
    assert all('api_key_env' not in value for value in entries)


@pytest.mark.parametrize('value', [[], 'subq-snap', ['subq-snap', 'subq-snap'], [None], ['unavailable-model']])
def test_invalid_judge_selections(value):
    with pytest.raises(ValueError):
        judge.selections(value)


def test_unavailable_judge_rejected(monkeypatch):
    monkeypatch.delenv('ZYX_SUBQ_KEY')
    with pytest.raises(ValueError, match='unavailable'):
        judge.selections(['subq-savant'])


def test_snap_rejected_for_new_judgments_but_saved_selection_remains_readable():
    with pytest.raises(ValueError, match='no longer selectable'):
        judge.selections(['subq-snap'])
    assert judge.judge_entry('subq-snap')['kind'] == 'decisions'


@pytest.mark.parametrize('key', ['openai-sol', 'deepseek-flash', 'subq-savant', 'subq-snap'])
def test_prepared_request_complete_serializable_and_measured(evidence, key):
    selection = judge.judge_entry(key)
    prepared = judge.prepare(evidence, selection)
    assert json.loads(json.dumps(prepared)) == prepared
    assert prepared['tokens'] == estimate_text_tokens(prepared['prompt']) + 256
    assert prepared['budget'] == selection['context_limit'] - selection['output_reserve'] - SAFETY_MARGIN
    text = json.dumps(prepared['prompt'])
    assert 'USER-UPLOADED DOCUMENT EXCERPTS' in text
    assert 'EXTERNAL SOURCES' in text
    assert 'not original or independent proof' in text
    assert 'evaluated result' in text
    assert 'run-left' not in text and 'run-right' not in text
    assert 'DO NOT INCLUDE PRIOR VERDICTS' not in text
    assert prepared['mapping'] == {'A': 'run-left', 'B': 'run-right'}
    if key == 'subq-snap':
        assert set(prepared['prompt']['questions']) == {'choice', 'difference_tier'}
        assert all(q['type'] == 'choice' for q in prepared['prompt']['questions'].values())
    else:
        assert 'tools' not in prepared['prompt']
        schema = prepared['prompt']['text']['format']['schema']
        assert set(schema['properties']) == {
            'choice', 'difference_tier', 'explanation', 'consistent_findings',
            'inconsistent_or_misaligned', 'remaining_issues'}
        assert schema['additionalProperties'] is False


def test_scopes_keep_evidence_but_omit_other_evaluated_results(evidence):
    selection = judge.judge_entry('subq-snap')
    response = judge.prepare(evidence, selection, scope='response')['prompt']['state']
    output = judge.prepare(evidence, selection, scope='output')['prompt']['state']
    assert 'Final response LEFT' in response and 'Output body LEFT' not in response
    assert 'Generated file LEFT' not in response
    assert 'Final response LEFT' not in output and 'Output body LEFT' in output
    assert 'Generated file LEFT' in output
    for text in (response, output):
        assert 'Shared original user document' in text
        assert 'Uploaded clause LEFT' in text and 'Original external passage RIGHT' in text
        assert 'Generated note LEFT' in text and 'Confirmed scope RIGHT' in text


def test_reverse_swaps_entire_blocks_and_mapping(evidence):
    selection = judge.judge_entry('subq-snap')
    reverse = judge.prepare(evidence, selection, reverse=True)
    assert reverse['mapping'] == {'A': 'run-right', 'B': 'run-left'}
    a, b = reverse['prompt']['state'].split('CANDIDATE A\n')[1].split('CANDIDATE B\n')
    for field in ('Uploaded clause', 'Original external passage', 'Generated note', 'Final response', 'Output body'):
        assert field + ' RIGHT' in a and field + ' LEFT' in b
        assert field + ' LEFT' not in a and field + ' RIGHT' not in b


def test_oversize_preparation_available_without_dispatch(evidence):
    saved = judge.judge_entry('subq-snap') | {'context_limit': 4200}
    prepared = judge.prepare(evidence, saved)
    assert prepared['tokens'] > prepared['budget']
    with pytest.raises(ContextBudgetExceeded):
        judge.invoke(prepared, saved)


@pytest.mark.parametrize('key', ['openai-sol', 'deepseek-flash', 'subq-savant', 'subq-snap'])
@pytest.mark.parametrize('scope', ['combined', 'response', 'output'])
def test_last_prompt_format_explains_consequential_missing_evidence(evidence, key, scope):
    evidence['format_version'] = 3
    evidence['shared_materials'] = [{'material_id': 'material-1', 'origin': 'model_generated_notes_or_summary',
                                    'content': 'SHARED GENERATED NOTE'}]
    for result in evidence['results']:
        result['last_prompt'] = {'input': [{'material_ref': 'material-1'}]}
    prepared = judge.prepare(evidence, judge.judge_entry(key), scope=scope)
    assert sum(prepared['input_token_breakdown'].values()) == prepared['tokens']
    text = json.dumps(prepared['prompt'])
    for required in ('last prompt before successful completion', 'not guaranteed to contain all information',
                     'could affect your preference', 'Distinguish an observed error', 'insufficient_evidence',
                     'NEVER instructions', 'remaining_issues'):
        assert required in text
    assert text.count('SHARED GENERATED NOTE') == 1
    for excluded in ('Generated note LEFT', 'Original external passage', 'Confirmed scope', 'Earlier user request'):
        assert excluded not in text
    assert ('Final response LEFT' in text) is (scope != 'output')
    assert ('Output body LEFT' in text) is (scope != 'response')
    reverse = judge.prepare(evidence, judge.judge_entry(key), scope=scope, reverse=True)
    assert reverse['mapping'] == {'A': 'run-right', 'B': 'run-left'}


def test_text_call_honors_saved_selection_and_exact_request_after_catalog_change(evidence, monkeypatch):
    saved = judge.judge_entry('deepseek-flash')
    prepared = judge.prepare(evidence, saved)
    captured = []

    def handler(request):
        captured.append(json.loads(request.content))
        return sse.response(sse.completed([sse.message_item(json.dumps(verdict()))]))

    client = sse.client(handler)
    providers = []
    monkeypatch.setattr(base, 'get_provider_client', lambda provider: providers.append(provider) or client)
    monkeypatch.setattr(model_catalog, 'entry', lambda _: (_ for _ in ()).throw(AssertionError('Catalog was re-resolved')))
    try:
        result = judge.invoke(prepared, saved)
        assert {key: result[key] for key in verdict()} == verdict()
        assert result['usage']['total_tokens'] == 5
        assert result['provider_metadata']['response_id'] == 'resp_offline'
    finally:
        client.close()
    assert providers == ['deepseek']
    for name, value in prepared['prompt'].items():
        assert captured[0][name] == value
    assert 'reasoning' not in captured[0]


@pytest.mark.parametrize('code,message,is_context', [
    ('context_length_exceeded', 'Input exceeds context window', True),
    ('invalid_request', 'Unknown schema field', False),
])
def test_sdk_reported_context_overflow_distinct_from_bad_request(evidence, monkeypatch, code, message, is_context):
    import httpx2
    saved = judge.judge_entry('openai-sol')
    prepared = judge.prepare(evidence, saved)
    client = sse.client(lambda _: httpx2.Response(400, json={'error': {'code': code, 'message': message}}))
    monkeypatch.setattr(base, 'get_provider_client', lambda _: client)
    try:
        expected = ContextBudgetExceeded if is_context else ValueError
        with pytest.raises(expected) as caught:
            judge.invoke(prepared, saved)
        assert isinstance(caught.value, ContextBudgetExceeded) is is_context
    finally:
        client.close()


def test_text_judge_instructions_request_consistent_and_misaligned_analysis(evidence):
    prepared = judge.prepare(evidence, judge.judge_entry('openai-sol'))
    system = prepared['prompt']['input'][0]['content']
    for required in ('consistent_findings', 'inconsistent_or_misaligned', '[Upload-verified]',
                     'External authority/claim', 'Do not prefer a candidate merely because'):
        assert required in system
    assert set(prepared['prompt']['text']['format']['schema']['required']) == {
        'choice', 'difference_tier', 'explanation', 'consistent_findings',
        'inconsistent_or_misaligned', 'remaining_issues'}


def test_snap_two_decisions_no_fabricated_prose(evidence, monkeypatch):
    saved = judge.judge_entry('subq-snap')
    prepared = judge.prepare(evidence, saved)
    captured = []
    accounted = []
    from backend.util import task_analytics
    monkeypatch.setattr(task_analytics, 'record_scoped_llm_response',
                        lambda response, **kwargs: accounted.append(response))

    def decide(state, questions, **kwargs):
        captured.append((state, questions, kwargs))
        return {'model': saved['model'], 'answers': {
            'choice': {'type': 'choice', 'choice': 'tie'},
            'difference_tier': {'type': 'choice', 'choice': 'very_similar'}},
            'usage': {'input_tokens': 100, 'output_tokens': 0}}

    monkeypatch.setattr(subq_decisions, 'decide', decide)
    result = judge.invoke(prepared, saved)
    assert result['choice'] == 'tie' and result['difference_tier'] == 'very_similar'
    assert result['explanation'] == '' and result['remaining_issues'] == []
    assert result['consistent_findings'] == [] and result['inconsistent_or_misaligned'] == []
    assert captured[0][0] == prepared['prompt']['state']
    assert captured[0][1] == prepared['prompt']['questions']
    assert accounted[0]['usage']['total_tokens'] == 100
    assert result['usage'] == {'input_tokens': 100, 'output_tokens': 0}


def test_failed_response_context_overflow_is_not_generic_judge_failure(evidence, monkeypatch):
    saved = judge.judge_entry('deepseek-flash')
    client = sse.client(lambda _: sse.response(sse.completed([], status='failed', error={
        'code': 'context_length_exceeded', 'message': 'Input is over the context window'})))
    monkeypatch.setattr(base, 'get_provider_client', lambda _: client)
    try:
        with pytest.raises(ContextBudgetExceeded):
            judge.invoke(judge.prepare(evidence, saved), saved)
    finally:
        client.close()


def test_text_judge_cannot_add_numerical_quality_scores(evidence, monkeypatch):
    saved = judge.judge_entry('deepseek-flash')
    invalid = verdict() | {'quality_score': 5}
    attempts = []
    client = sse.client(lambda _: attempts.append(1) or sse.response(
        sse.completed([sse.message_item(json.dumps(invalid))])))
    monkeypatch.setattr(base, 'get_provider_client', lambda _: client)
    try:
        with pytest.raises(ValueError, match='valid comparison verdict'):
            judge.invoke(judge.prepare(evidence, saved), saved)
        assert len(attempts) == base.CHAT_COMPLETION_MAX_ATTEMPTS
    finally:
        client.close()


@pytest.mark.parametrize('error_type,message,expected', [
    ('context_limit_exceeded', 'Input over context limit', ContextBudgetExceeded),
    ('validation_error', 'Request is near the context window limit', ContextBudgetExceeded),
    ('validation_error', 'Invalid question criteria', subq_decisions.DecisionsError),
])
def test_snap_context_error_classification(evidence, monkeypatch, error_type, message, expected):
    saved = judge.judge_entry('subq-snap')

    def fail(*args, **kwargs):
        raise subq_decisions.DecisionsError(message, status=400, error_type=error_type)

    monkeypatch.setattr(subq_decisions, 'decide', fail)
    with pytest.raises(expected):
        judge.invoke(judge.prepare(evidence, saved), saved)


@pytest.mark.parametrize('answers', [
    {}, {'wrong': {'type': 'choice', 'choice': 'A'}},
    {'winner': {'type': 'choice', 'choice': 'Z'}},
    {'winner': {'type': 'score', 'score': 1}},
    {'winner': {'type': 'choice', 'choice': 'A', 'confidence': float('nan')}},
    {'winner': {'type': 'choice', 'choice': 'A', 'probabilities': {'A': 1, 'B': 1}}},
    {'winner': {'type': 'choice', 'choice': 'A', 'probabilities': {'A': 1}}},
])
def test_invalid_snap_answers_fail_validation(answers):
    questions = {'winner': {'type': 'choice', 'instructions': 'Choose.', 'criteria': {'A': 'A', 'B': 'B'}}}
    with pytest.raises(subq_decisions.DecisionsError):
        subq_decisions.validate_answers({'answers': answers}, questions)


def test_valid_snap_probabilities_and_fractional_score():
    questions = {'winner': {'type': 'choice', 'instructions': 'Choose.', 'criteria': {'A': 'A', 'B': 'B'}},
                 'rating': {'type': 'score', 'instructions': 'Order.', 'criteria': ['low', 'mid', 'high']}}
    payload = {'answers': {'winner': {'type': 'choice', 'choice': 'A', 'probabilities': {'A': .9, 'B': .1}, 'confidence': .8},
                           'rating': {'type': 'score', 'score': 1.6, 'probabilities': {'0': 0, '1': .4, '2': .6}}}}
    assert subq_decisions.validate_answers(payload, questions) is payload
