"""Fragment navigation never establishes a contiguous citation or skips source text."""
import pytest

from backend.util.source_fragments import recover_fragments, iter_candidates


def recover(text, query, blocks=None, *, unit=None, start=0):
    window = {'start': 0, 'end': len(text)}
    unit = unit or {'start': 0, 'end': len(text)}
    if blocks is None:
        blocks = [{'start': start, 'end': start + len(text), 'page': 1, 'id': 'b'}]
    return recover_fragments(text, query, window, unit, blocks=blocks, source_start=start)


def test_gap_preserved_and_all_words_are_only_a_candidate():
    text = 'section 1515 of the\nMEANINGFUL INTERVENING PARAGRAPH\nBankruptcy Code.'
    index = recover(text, 'section 1515 of the Bankruptcy Code')
    candidate = next(iter_candidates(index))
    assert candidate['kind'] == 'discontinuous_candidate'
    assert candidate['all_query_wording_represented']
    assert [text[s['start']:s['end']] for s in candidate['fragments']] == ['section 1515 of the', 'Bankruptcy Code']
    gap = candidate['interruption']
    assert text[gap['start']:gap['end']] == '\nMEANINGFUL INTERVENING PARAGRAPH\n'
    assert index['header_classification'] == 'not_performed' and not index['occurrence_index_applied']


def test_repeated_suffixes_are_all_indexed_without_pair_materialization():
    text = 'alpha HEADER beta. alpha ANOTHER beta. alpha THIRD beta.'
    index = recover(text, 'alpha beta')
    paired = [c for c in iter_candidates(index) if c['kind'] == 'discontinuous_candidate']
    assert index['paired_count'] == len(paired) == 6
    assert len(index['tails']) == 1
    assert len(next(iter(index['tails'].values()))) == 3
    assert len({(c['fragments'][0]['start'], c['fragments'][1]['start']) for c in paired}) == 6
    assert [c['interruption']['end'] - c['interruption']['start'] for c in paired] == sorted(
        c['interruption']['end'] - c['interruption']['start'] for c in paired)


@pytest.mark.parametrize('right_page,part,cell,paired', [
    (2, None, None, True), (3, None, None, False),
    (2, 'other-document-part', None, False), (2, None, 'other-cell', False),
    (None, None, None, False),
])
def test_pairing_requires_known_adjacent_pages_and_same_structural_part(right_page, part, cell, paired):
    text = 'alpha HEADER beta'
    blocks = [{'start': 0, 'end': 5, 'page': 1},
              {'start': 6, 'end': 17, 'page': right_page, 'part': part, 'cell_id': cell}]
    index = recover(text, 'alpha beta', blocks)
    assert bool(index['paired_count']) == paired
    assert index['candidate_count'] >= 1
    if not paired:
        assert next(iter_candidates(index))['kind'] == 'leading_fragment'


def test_unknown_or_missing_metadata_only_provides_leading_evidence():
    text = 'alpha HEADER beta'
    for blocks in [[], [{'start': 0, 'end': len(text)}],
                   [{'start': 0, 'end': 5, 'page': 1}, {'start': 13, 'end': 17, 'page': 2}]]:
        index = recover(text, 'alpha beta', blocks)
        assert index['paired_count'] == 0 and index['leading_only_count'] == 1


def test_unicode_mapping_selected_scope_and_unchanged_text():
    text = '😀 Straße HEADER “quoted”'
    index = recover(text, 'STRASSE "quoted"', start=100)
    candidate = next(iter_candidates(index))
    first, second = candidate['fragments']
    assert text[first['start'] - 100:first['end'] - 100] == 'Straße'
    assert text[second['start'] - 100:second['end'] - 100] == '“quoted”'
    assert recover(text, 'STRASSE "quoted"', unit={'start': 0, 'end': 1})['candidate_count'] == 0


def test_inside_word_breaks_and_missing_query_words_are_not_joined():
    assert recover('termi HEADER nated', 'terminated')['candidate_count'] == 0
    index = recover('alpha HEADER gamma', 'alpha beta gamma')
    assert index['paired_count'] == 0
    assert next(iter_candidates(index))['all_query_wording_represented'] is False


def test_intervening_unknown_page_or_unrelated_cell_prevents_pairing():
    text = 'alpha EXCEPTION beta'
    for middle in [{'page': None}, {'page': 1, 'cell_id': 'other'}, {'page': 1, 'part': 'footnote'}]:
        blocks = [{'start': 0, 'end': 6, 'page': 1}, {'start': 6, 'end': 15, **middle},
                  {'start': 15, 'end': len(text), 'page': 2}]
        assert recover(text, 'alpha beta', blocks)['paired_count'] == 0
