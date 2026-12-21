"""Concise delivery keeps evidence treatment without duplicating the saved work."""
import copy
import json
from types import SimpleNamespace

import pytest

from backend.util import completion_presentation as presentation
from backend.util import workspace_service as service
from backend.util import passage_references as passages


ANSWER = 'Known Illinois citizenship defeats the proposed federal filing.'
GAP = 'The payment records are missing, so the amount remains unverified.'


def row(query='Assess the filing and save the full assessment in Output.'):
    return SimpleNamespace(id='run-1', data_json=json.dumps({
        '_handoff_presentation': {'version': 1}, 'query': query}))


def question(identifier='q1', status='answered', revision=2):
    return {'question_id': identifier, 'revision': revision, 'status': status,
            'finding': ANSWER if status == 'answered' else GAP,
            'evidence': {'artifact_id': 'original-1', 'quote': 'Original source words.'}}


def application(identifier='q1', *, target='response', excerpt=ANSWER, revision=2):
    return {'question_id': identifier, 'question_revision': revision,
            'target': target, 'excerpt': excerpt}


def arguments(applications=None, repeat=None):
    return SimpleNamespace(research_application=applications or [], repeat_output_instruction=repeat)


def draft(markdown=ANSWER, revision='candidate-1'):
    return {'format_version': 2, 'source_format': 'markdown', 'title': 'Assessment',
            'markdown': markdown, 'revision_id': revision}


@pytest.fixture
def outcomes(monkeypatch):
    values = [question()]
    monkeypatch.setattr(presentation.research_follow_up, 'outcomes', lambda _: copy.deepcopy(values))
    return values


def test_multiple_draft_passages_are_resolved_against_selected_candidate(outcomes):
    saved = draft(ANSWER + '\n\nA separate qualification applies.')
    ids = [p['passage_id'] for p in passages.draft_catalogues(saved, 'candidate-1')['markdown']['passages']]
    item = {**application(target='draft', excerpt=None), 'draft_passage_ids': ids}
    result = presentation.prepare(row(), arguments([item]), 'Saved the assessment.', 'candidate-1', saved)
    assert [p['text'] for p in result['research_application'][0]['excerpts']] == [ANSWER + '\n\n', 'A separate qualification applies.']
    with pytest.raises(presentation.CompletionPresentationError, match='Apply every'):
        presentation.prepare(row(), arguments([item]), 'Saved.', 'candidate-2', draft(saved['markdown'], 'candidate-2'))


def test_same_call_parts_support_multiple_treatments_without_preview(outcomes):
    outcomes[:] = [question('q1', 'unresolved'), question('q2', 'unresolved')]
    parts = [{'key': 'gap', 'text': GAP + '\n\n'}, {'key': 'action', 'text': 'Obtain the payment records.'}]
    items = [{**application(q, excerpt=None), 'response_part_ids': ['gap', 'action']} for q in ('q1', 'q2')]
    args = arguments(items)
    args.response_parts = parts
    response = ''.join(p['text'] for p in parts).strip()
    result = presentation.prepare(row(), args, response, None, None)
    assert len(result['research_application']) == 2
    assert [p['text'] for p in result['research_application'][0]['excerpts']] == [GAP, 'Obtain the payment records.']


@pytest.mark.parametrize('text,key', [('<!-- Hidden qualification. -->', 'hidden'), ('[[CASE_START]]', 'removed')])
def test_selected_response_parts_must_survive_visible_delivery(outcomes, text, key):
    args = arguments([{**application(excerpt=None), 'response_part_ids': [key]}])
    args.response_parts = [{'key': key, 'text': text}, {'key': 'visible', 'text': ANSWER}]
    with pytest.raises(presentation.CompletionPresentationError):
        presentation.prepare(row(), args, text + ANSWER, None, None)


def test_selected_user_instruction_does_not_turn_a_prohibition_into_permission(outcomes, monkeypatch):
    actual = 'Do not repeat the full table in both response and Output.'
    texts = {'assignment': actual}
    monkeypatch.setattr(passages, 'instruction_texts', lambda *_: texts)
    ids = [p['passage_id'] for p in passages.instruction_catalogues(texts)[0]['catalogue']['passages']]
    repeat = {'reference': None, 'quote': None, 'assignment_selections': [{'reference': 'assignment', 'passage_ids': ids}]}
    with pytest.raises(presentation.CompletionPresentationError, match='prohibition'):
        presentation._repeat_instruction(row(actual), repeat, [])
    texts['assignment'] = 'Please include the complete table in both response and Output.'
    repeat['assignment_selections'][0]['passage_ids'] = [p['passage_id'] for p in passages.instruction_catalogues(texts)[0]['catalogue']['passages']]
    accepted = presentation._repeat_instruction(row(texts['assignment']), repeat, [])
    assert accepted['assignment_excerpts'][0]['text'] == texts['assignment']


@pytest.mark.parametrize('policy', [None, False, True, 0, 2, {}, {'version': 2}, {'version': True}])
def test_only_frozen_version_one_enables_new_validation(policy):
    assert not presentation.enabled({'_handoff_presentation': policy})


@pytest.mark.parametrize('policy', [1, {'version': 1}])
def test_version_one_can_be_read_from_frozen_policy(policy):
    assert presentation.enabled({'_handoff_presentation': policy})


def test_legacy_completion_is_not_reinterpreted(monkeypatch):
    old = SimpleNamespace(id='legacy', data_json='{}')
    monkeypatch.setattr(presentation.research_follow_up, 'outcomes',
                        lambda _: pytest.fail('Legacy completion must not inspect new mappings.'))
    assert presentation.prepare(old, arguments(), 'Old answer.', None, None) == {}
    assert presentation.validate_saved(old, None, 'Old answer.', None, None) is None


def test_answered_finding_in_output_allows_short_reply(outcomes):
    result = presentation.prepare(row(), arguments([application(target='draft')]),
                                  'Saved the full assessment in Output.', 'candidate-1', draft())
    assert result['research_application'] == [{**application(target='draft'), 'outcome': 'answered',
                                             'evidence_artifact_id': 'original-1'}]
    assert result['candidate_id'] == 'candidate-1'
    assert result['candidate_digest'] == service.fingerprint(draft())
    assert result['response_digest'] == service.fingerprint('Saved the full assessment in Output.')


def test_answer_only_finding_maps_to_the_real_reply(outcomes):
    result = presentation.prepare(row(), arguments([application()]), ANSWER, None, None)
    assert result['candidate_id'] is None
    assert result['candidate_digest'] is None
    assert result['research_application'][0]['target'] == 'response'


def test_related_questions_can_share_one_visible_qualification(outcomes):
    outcomes[:] = [question('q1', 'unresolved'), question('q2', 'unresolved', revision=3)]
    result = presentation.prepare(row(), arguments([
        application('q1', excerpt=GAP), application('q2', excerpt=GAP, revision=3)]), GAP, None, None)
    assert len(result['research_application']) == 2
    assert GAP.count(result['research_application'][0]['excerpt']) == 1


@pytest.mark.parametrize(('applications', 'expected_reason'), [
    ([], 'missing'),
    ([application('unknown')], 'Unknown'),
    ([application(), application()], 'exactly once'),
    ([application(revision=1)], 'question_revision'),
    ([application(revision=True)], 'question_revision'),
    ([application(excerpt='Unsupported wording.')], 'absent'),
    ([application(excerpt=' ')], 'exact sentence'),
    ([application(target='file')], 'Choose response or draft'),
])
def test_incomplete_or_stale_treatment_is_rejected(outcomes, applications, expected_reason):
    with pytest.raises(presentation.CompletionPresentationError) as error:
        presentation.prepare(row(), arguments(applications), ANSWER, None, None)
    assert error.value.details['code'] == 'invalid_research_application'
    if expected_reason == 'missing':
        assert error.value.details['missing_question_ids'] == ['q1']
    else:
        assert expected_reason in str(error.value.details['issues'])


@pytest.mark.parametrize(('selected', 'candidate', 'withheld', 'reason'), [
    (None, draft(), False, 'unselected'),
    ('candidate-1', None, False, 'unselected'),
    ('candidate-1', draft(), True, 'withheld'),
    ('candidate-1', draft(revision='older-candidate'), False, 'current selected'),
    ('candidate-1', draft('Unrelated document.'), False, 'absent'),
])
def test_only_the_current_published_draft_can_satisfy_treatment(outcomes, selected, candidate, withheld, reason):
    with pytest.raises(presentation.CompletionPresentationError) as error:
        presentation.prepare(row(), arguments([application(target='draft')]), 'Saved.', selected, candidate,
                             withheld=withheld)
    assert reason in str(error.value.details['issues'])


def test_unresolved_gap_cannot_be_hidden_only_in_the_draft(outcomes):
    outcomes[:] = [question(status='unresolved')]
    with pytest.raises(presentation.CompletionPresentationError) as error:
        presentation.prepare(row(), arguments([application(target='draft', excerpt=GAP)]),
                             'Saved.', 'candidate-1', draft(GAP))
    assert 'main final response' in str(error.value.details['issues'])


def test_mapping_must_survive_response_cleanup(outcomes):
    with pytest.raises(presentation.CompletionPresentationError):
        presentation.prepare(row(), arguments([application(excerpt='<script>bad()</script>')]),
                             ANSWER, None, None)


def test_unresolved_qualification_hidden_only_in_an_html_comment_is_rejected(outcomes):
    outcomes[:] = [question(status='unresolved')]
    with pytest.raises(presentation.CompletionPresentationError) as error:
        presentation.prepare(row(), arguments([application(excerpt=GAP)]),
                             f'Saved the assessment. <!-- {GAP} -->', None, None)
    assert 'hidden HTML comment' in str(error.value.details['issues'])
    assert presentation.prepare(row(), arguments([application(excerpt=GAP)]),
                                f'Saved the assessment.\n\n{GAP}', None, None)


def test_answered_finding_hidden_only_in_a_selected_draft_comment_is_rejected(outcomes):
    with pytest.raises(presentation.CompletionPresentationError) as error:
        presentation.prepare(row(), arguments([application(target='draft')]),
                             'Saved.', 'candidate-1', draft(f'## Assessment\n\n<!-- {ANSWER} -->'))
    assert 'hidden HTML comment' in str(error.value.details['issues'])


@pytest.mark.parametrize('body', [
    f'**{ANSWER}**',
    f'<!-- Internal note. -->\n\n{ANSWER}',
    f'`<!-- {ANSWER} -->`',
])
def test_displayed_markdown_and_literal_comment_examples_remain_valid(outcomes, body):
    assert presentation.prepare(row(), arguments([application()]), body, None, None)


def test_correcting_a_mapping_changes_the_rejection_key(outcomes):
    outcomes.append(question('q2'))
    def reject(applications):
        with pytest.raises(presentation.CompletionPresentationError) as error:
            presentation.prepare(row(), arguments(applications), ANSWER, None, None)
        return error.value.details['rejection_key']
    assert reject([]) == reject([])
    assert reject([]) != reject([application()])
    assert reject([application(excerpt='wrong')]) != reject([application(excerpt='different wrong')])


def table(rows=6, *, align=False, note='', url='https://example.test/a'):
    separator = '| :--- | ---: |' if align else '| --- | --- |'
    return '\n'.join(['| Item | Finding |', separator,
        *[f'| [{index}]({url}) | Confirmed balance {index}. {note} |' for index in range(rows)]])


def test_six_row_table_is_rejected_without_modifying_full_work(outcomes):
    outcomes.clear()
    body = table()
    saved = draft(body)
    before = copy.deepcopy(saved)
    with pytest.raises(presentation.CompletionPresentationError) as error:
        presentation.prepare(row(), arguments(), body, 'candidate-1', saved)
    assert saved == before
    assert error.value.details['code'] == 'duplicate_output_table'
    assert error.value.details['duplicate_tables'][0]['body_rows'] == 6
    assert body not in str(error.value.details)


def test_formatting_and_whitespace_do_not_hide_a_copied_table(outcomes):
    outcomes.clear()
    original = table()
    formatted = table(align=True).replace('Confirmed balance', 'Confirmed   balance')
    with pytest.raises(presentation.CompletionPresentationError):
        presentation.prepare(row(), arguments(), formatted, 'candidate-1', draft(original))


def test_two_hundred_visible_words_also_makes_a_small_row_table_large():
    long_table = table(rows=2, note=' '.join(['word'] * 100))
    result = presentation.duplicate_large_tables(long_table, long_table)
    assert result[0]['body_rows'] == 2
    assert result[0]['visible_words'] >= 200


def test_short_summary_table_is_allowed(outcomes):
    outcomes.clear()
    assert presentation.prepare(row(), arguments(), table(3), 'candidate-1', draft(table(3)))


@pytest.mark.parametrize('replacement', [
    lambda value: value.replace('balance 3.', 'balance 4.'),
    lambda value: value.replace('Confirmed', 'confirmed'),
    lambda value: value.replace('balance 3.', 'balance 3!'),
    lambda value: value.replace('https://example.test/a', 'https://example.test/b'),
])
def test_meaningful_cell_or_link_changes_are_not_exact_duplicates(replacement):
    original = table()
    assert presentation.duplicate_large_tables(replacement(original), original) == []


def test_same_url_attached_to_different_words_is_not_an_exact_copy():
    first = table().replace('[0](https://example.test/a)', '[one](https://example.test/a) two')
    second = first.replace('[one](https://example.test/a) two', 'one [two](https://example.test/a)')
    assert presentation.duplicate_large_tables(first, second) == []


def test_a_fenced_table_example_is_not_a_rendered_table():
    assert presentation.tables('```markdown\n' + table() + '\n```') == []


@pytest.mark.parametrize('instruction', [
    'Please include the complete audit table in both the response and saved Output.',
    'Show the entire table in the chat reply and Output.',
    'Provide the full analysis in Output as well as in the response.',
    'In both chat and Output, include the full audit table.',
])
def test_a_user_can_explicitly_request_the_full_table_in_both_places(outcomes, instruction):
    outcomes.clear()
    result = presentation.prepare(row(instruction), arguments(repeat={'reference': 'assignment', 'quote': instruction}),
                                  table(), 'candidate-1', draft(table()))
    assert result['repeat_output_instruction']['quote'] == instruction


@pytest.mark.parametrize(('instruction', 'quote'), [
    ('Do not repeat the full table in the response and saved Output.',
     'repeat the full table in the response and saved Output'),
    ('Avoid showing the full table in both the reply and Output.',
     'showing the full table in both the reply and Output'),
    ('Save the full audit table in Output.', 'Save the full audit table in Output.'),
    ('Include the full table in Output and not in the chat response.',
     'Include the full table in Output and not in the chat response.'),
    ('Prepare the report.', 'Include the full report in both response and Output.'),
    ('Provide a short summary in chat and save the full audit table in Output.',
     'Provide a short summary in chat and save the full audit table in Output.'),
    ('Provide the audit table in Output and explain the next action in chat.',
     'Provide the audit table in Output and explain the next action in chat.'),
    ('Show the whole document in chat and a summary in Output.',
     'Show the whole document in chat and a summary in Output.'),
    ('Include a short summary in both chat and Output.',
     'Include a short summary in both chat and Output.'),
    ('Include the complete audit table in Output and a summary in chat.',
     'Include the complete audit table in Output and a summary in chat.'),
])
def test_duplicate_exception_requires_an_actual_positive_both_places_instruction(outcomes, instruction, quote):
    outcomes.clear()
    with pytest.raises(presentation.CompletionPresentationError) as error:
        presentation.prepare(row(instruction), arguments(repeat={'reference': 'assignment', 'quote': quote}),
                             table(), 'candidate-1', draft(table()))
    assert error.value.details['code'] == 'invalid_repeat_output_instruction'


def test_saved_clarification_can_authorize_repetition(outcomes, monkeypatch):
    outcomes.clear()
    instruction = 'Show the complete table in both the chat reply and Output.'
    step = SimpleNamespace(run_id='run-1', name='request_user_input', state='ready',
                           result_json=json.dumps({'answer': instruction}))
    monkeypatch.setattr(presentation.db, 'session', SimpleNamespace(get=lambda model, identifier: step))
    result = presentation.prepare(row(), arguments(repeat={'reference': 'clarification-1', 'quote': instruction}),
                                  table(), 'candidate-1', draft(table()))
    assert result['repeat_output_instruction']['reference'] == 'clarification-1'


@pytest.mark.parametrize(('owner', 'state', 'name'), [
    ('other-run', 'ready', 'request_user_input'),
    ('run-1', 'running', 'request_user_input'),
    ('run-1', 'ready', 'analyze_material'),
])
def test_other_runs_tools_or_unfinished_answers_cannot_authorize_repetition(outcomes, monkeypatch, owner, state, name):
    outcomes.clear()
    instruction = 'Show the complete table in both the chat reply and Output.'
    step = SimpleNamespace(run_id=owner, name=name, state=state, result_json=json.dumps({'answer': instruction}))
    monkeypatch.setattr(presentation.db, 'session', SimpleNamespace(get=lambda model, identifier: step))
    with pytest.raises(presentation.CompletionPresentationError):
        presentation.prepare(row(), arguments(repeat={'reference': 'clarification-1', 'quote': instruction}),
                             table(), 'candidate-1', draft(table()))


def test_adoption_reuses_the_frozen_response_candidate_and_outcomes(outcomes):
    owner = row()
    accepted = presentation.prepare(owner, arguments([application()]), ANSWER, 'candidate-1', draft())
    published = ANSWER + '\n\nDocument reading coverage remains limited.'
    accepted['published_response_digest'] = service.fingerprint(published)
    assert presentation.validate_saved(owner, accepted, published, 'candidate-1', draft()) == accepted
    historical = {**accepted, 'version': 1}
    assert presentation.validate_saved(owner, historical, published, 'candidate-1', draft()) == historical
    for metadata, response, candidate, saved in [
        (None, published, 'candidate-1', draft()),
        (accepted, published + ' Changed.', 'candidate-1', draft()),
        (accepted, published, 'other-candidate', draft()),
        (accepted, published, 'candidate-1', draft(ANSWER + ' Changed.')),
    ]:
        with pytest.raises(presentation.CompletionPresentationError):
            presentation.validate_saved(owner, metadata, response, candidate, saved)
    outcomes[0]['revision'] += 1
    with pytest.raises(presentation.CompletionPresentationError):
        presentation.validate_saved(owner, accepted, published, 'candidate-1', draft())
