"""Canonical selections retain text identity without asking a model for offsets."""
import pytest

from backend.util import passage_references as passages


def test_multiple_selections_preserve_disconnected_originals_and_order():
    text = 'Requirement.\n\nOther context.\n\nException.'
    index = passages.catalogue(text, 'read-version')
    a, _, c = index['passages']
    selected = passages.select(text, index, [c['passage_id'], a['passage_id'], c['passage_id']], owner='read-version')
    assert [p['text'] for p in selected] == ['Exception.', 'Requirement.\n\n']
    assert [p['start'] for p in selected] == [text.index('Exception.'), 0]


@pytest.mark.parametrize('invalid', ['owner', 'text', 'id', 'coordinates'])
def test_unknown_stale_and_modified_references_are_rejected(invalid):
    text, owner = 'First.\n\nSecond.', 'candidate-1'
    index = passages.catalogue(text, owner)
    uid = index['passages'][0]['passage_id']
    if invalid == 'owner':
        owner = 'candidate-2'
    elif invalid == 'text':
        text += ' Edited.'
    elif invalid == 'id':
        uid = 'unknown'
    else:
        index['passages'][0]['end'] += 1
    with pytest.raises(ValueError):
        passages.select(text, index, [uid], owner=owner)


def test_partial_read_catalogue_cannot_select_unread_neighbors():
    text = 'Before.\n\nVisible.\n\nAfter.'
    start, end = text.index('Visible'), text.index('After')
    index = passages.catalogue(text, 'original', start=start, end=end)
    assert len(index['passages']) == 1
    item = passages.select(text, index, [index['passages'][0]['passage_id']], owner='original')[0]
    assert item['text'] == 'Visible.\n\n'
    assert item['continues_before'] and item['continues_after']
    assert start == item['start'] and end == item['end']


def test_actual_instructions_can_have_multiple_selections_but_no_generated_owner():
    texts = {'assignment': 'Review the launch.\n\nPreserve the risk section.', 'answer-step': 'Use internal records only.'}
    indexes = {entry['reference']: entry['catalogue'] for entry in passages.instruction_catalogues(texts)}
    selections = [{'reference': ref, 'passage_ids': [p['passage_id'] for p in index['passages']]}
                  for ref, index in indexes.items()]
    result = passages.select_instructions(texts, selections)
    assert [p['reference'] for p in result] == ['assignment', 'assignment', 'answer-step']
    with pytest.raises(ValueError, match='actual assignment'):
        passages.select_instructions(texts, [{'reference': 'controller-focus', 'passage_ids': ['x']}])


def test_draft_references_bind_to_candidate_and_preserve_markdown():
    draft = {'format_version': 2, 'source_format': 'markdown', 'title': 'Risk',
             'markdown': '**Required:** written approval.\n\n| Item | Status |\n|---|---|\n| Review | Pending |'}
    indexes = passages.draft_catalogues(draft, 'candidate-1')
    ids = [p['passage_id'] for p in indexes['markdown']['passages']]
    result = passages.select_draft(draft, 'candidate-1', ids)
    assert ''.join(p['text'] for p in result) == draft['markdown']
    with pytest.raises(ValueError, match='stale'):
        passages.select_draft(draft, 'candidate-2', ids)


def test_completion_parts_use_shared_normalizer_and_do_not_impose_markdown_structure():
    from backend.ai.agent_tools import arguments
    parts = [{'key': 'first', 'text': '# Result\n\n| Item |'},
             {'key': 'second', 'text': ' Status |\n|---|---|\n| Review | Pending |'}]
    result = arguments('complete_task', {'response': None, 'response_parts': parts, 'candidate_id': None})
    assert result.response == ''.join(p['text'] for p in parts)
    assert result.response_parts[0].key == 'first'
    assert arguments('complete_task', {'response': 'Legacy answer.', 'candidate_id': None}).response_parts == []
    with pytest.raises(ValueError, match='two responses'):
        arguments('complete_task', {'response': result.response, 'response_parts': parts, 'candidate_id': None})
    with pytest.raises(ValueError, match='unique'):
        arguments('complete_task', {'response': None, 'candidate_id': None,
            'response_parts': [{'key': 'same', 'text': 'A'}, {'key': 'same', 'text': 'B'}]})


def test_research_selection_and_quotation_modes_cannot_be_mixed():
    from backend.ai.agent_tools import arguments
    with pytest.raises(ValueError, match='not both'):
        arguments('save_research_follow_up', {'action': 'resolve', 'outcome': 'answered',
            'evidence_artifact_id': 'read', 'quote': 'Copied.',
            'evidence_selections': [{'artifact_id': 'read', 'passage_ids': ['p1']}]})
