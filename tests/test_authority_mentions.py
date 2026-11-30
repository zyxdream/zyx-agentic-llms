"""Original-coordinate citation and quotation resolution; no model or network calls."""
import json

import pytest

from backend.ai import base
from backend.domains.legal import authority_mentions as anchors
from backend.domains.legal import authority_research as research


def window(text):
    return next(research._iter_lookup_windows(text))


def mention(text, citation, **updates):
    w = window(text)
    pos = text.index(citation) if citation in text else 0
    unit = next(u for u in w['units'] if u['start'] <= pos < u['end'])
    return {'unit_id': unit['id'], 'citation_as_written': citation, 'occurrence_index': 1,
            'kind': 'case', 'case_name': None, 'proposition': None, 'quotations': [], **updates}


def test_literal_and_tolerant_matches_are_one_ordered_stream():
    text = 'prior\nnotice; prior notice; PRIOR   NOTICE'
    rows = anchors.matches(text, 'prior notice', 0, len(text))
    assert [r['method'] for r in rows] == ['formatting_tolerant', 'literal', 'formatting_tolerant']
    for index, row in enumerate(rows, 1):
        result = anchors.resolve_mention(mention(text, 'prior notice', occurrence_index=index), text, window(text))
        assert result['start'] == row['start'] and result['end'] == row['end']
    with pytest.raises(anchors.ResolutionError) as caught:
        anchors.resolve_mention(mention(text, 'prior notice', occurrence_index=4), text, window(text))
    assert caught.value.reason == 'invalid_occurrence_index' and len(caught.value.candidates) == 3


def test_original_offsets_unicode_typography_and_visible_hyphens():
    text = '😀 Straße “prior\nnotice” soft\u00adhyphen termi-\nnated'
    for phrase, original in [('STRASSE', 'Straße'), ('"prior notice"', '“prior\nnotice”'), ('softhyphen', 'soft\u00adhyphen')]:
        hit = anchors.matches(text, phrase, 0, len(text))[0]
        assert text[hit['start']:hit['end']] == original
    assert not anchors.matches(text, 'terminated', 0, len(text))


def test_case_name_and_copied_context_cannot_invalidate_location():
    text = 'Actual v. Name, 123 F.3d 456 supports an alleged claim.'
    result = anchors.resolve_mention(mention(text, '123 F.3d 456', case_name='Wrong v. Caption', context='invented'), text, window(text))
    assert result['location_status'] == 'resolved'
    assert result['case_name'] is None and result['reported_case_name'] == 'Wrong v. Caption'
    assert result['case_name_validation']['status'] == 'unconfirmed'
    assert result['context'] == text
    assert result['interpretation_status'].startswith('LLM')


def test_case_name_can_be_confirmed_with_line_breaks():
    text = 'Actual v.\nName, 123 F.3d 456'
    result = anchors.resolve_mention(mention(text, '123 F.3d 456', case_name='Actual v. Name'), text, window(text))
    assert result['case_name'] == 'Actual v.\nName'
    assert result['case_name_validation']['status'] == 'confirmed'


@pytest.mark.parametrize('field,expression', [
    ('citation_as_written', 'Article\n14(2) of the Sample Act'),
    ('quotation_as_written', '“A fair\nhearing is required.”'),
])
def test_expression_spanning_units_must_select_its_starting_unit(field, expression):
    text = 'The source says: ' + expression + ' Further discussion.'
    start = text.index(expression)
    boundary = start + expression.index('\n') + 1
    w = next(research._iter_lookup_windows(text, blocks=[{'start': boundary}]))
    first, later = w['units']
    item = {'unit_id': first['id'], field: expression, 'occurrence_index': 1,
            'kind': 'statute', 'case_name': None, 'proposition': None,
            'complete': True, 'attribution': 'explicit', 'quotations': []}
    resolve = anchors.resolve_mention if field == 'citation_as_written' else anchors.resolve_quotation
    result = resolve(item, text, w)
    assert result['location_status'] == 'resolved'
    assert result['start'] == start and result['end'] == start + len(expression)
    with pytest.raises(anchors.ResolutionError) as caught:
        resolve({**item, 'unit_id': later['id']}, text, w)
    assert caught.value.reason == 'no_match'


def test_short_forms_count_only_occurrences_starting_in_selected_unit():
    text = 'See Id. at 42; Id. at 42.\nAdditional discussion: Id. at 42.'
    boundary = text.index('Additional')
    w = next(research._iter_lookup_windows(text, blocks=[{'start': boundary}]))
    item = mention(text, 'Id. at 42', unit_id=w['units'][0]['id'], occurrence_index=2)
    hit = anchors.resolve_mention(item, text, w)
    assert hit['start'] == text.index('Id. at 42', text.index('Id. at 42') + 1)
    with pytest.raises(anchors.ResolutionError) as caught:
        anchors.resolve_mention({**item, 'occurrence_index': 3}, text, w)
    assert caught.value.reason == 'invalid_occurrence_index'
    later = anchors.resolve_mention({**item, 'unit_id': w['units'][1]['id'], 'occurrence_index': 1}, text, w)
    assert later['start'] == text.rindex('Id. at 42')


def test_actual_extraction_prompt_explains_starting_units_without_extra_fields(monkeypatch):
    captured = []
    def parse(prompt, schema, **kwargs):
        captured.append((json.loads(prompt), kwargs['sys_prompt']))
        return schema.model_validate({'mentions': [], 'unattributed_quotations': [], 'limitations': []})
    monkeypatch.setattr(base, 'chat_completion_parse', parse)
    monkeypatch.setattr(research.service, 'before_call', lambda: None)
    text = 'The reference continues across supplied units.'
    w = next(research._iter_lookup_windows(text, blocks=[{'start': 14}]))
    research._discover_mentions(text, 'Check references', original_assignment='Review this source',
        courtlistener_findings={}, mode='audit', window=w, model='offline-test', reasoning_effort='medium')
    source, prompt = captured[0]
    assert source['source_units'] == w['units']
    assert 'containing its first character, even if it continues into later units' in prompt
    assert 'do not choose a unit merely because it contains the identifying number' in prompt
    assert 'Do not alter or expand the source wording to fit a unit' in prompt
    assert 'Count occurrence_index only among matches beginning in the selected unit' in prompt
    assert 'Apply the same rule independently to quotations. Python determines offsets.' in prompt


def test_context_slicing_and_independently_located_long_quotation():
    quote = 'An opinion says ' + 'a substantive sentence. ' * 70 + '[alteration] ... end.'
    text = quote + '\n\n' + 'filler ' * 100 + '123 F.3d 456'
    result = anchors.resolve_mention(mention(text, '123 F.3d 456'), text, window(text))
    assert quote not in result['context']
    assert result['context'] == text[result['context_range']['start']:result['context_range']['end']]
    q = {'unit_id': window(text)['units'][0]['id'], 'quotation_as_written': quote,
         'occurrence_index': 1, 'complete': True, 'attribution': 'explicit'}
    located = anchors.resolve_quotation(q, text, window(text))
    assert located['quotation_as_written'] == quote
    assert text[located['start']:located['end']] == quote
    assert located['authority_comparison'] == 'pending'


def test_owned_windows_and_clipped_boundaries_remain_explicit():
    text = 'lead text\n\n' + '123 F.3d 456 continues'
    w = list(research._iter_lookup_windows(text, max_chars=15, context_chars=8))[1]
    item = {'unit_id': w['units'][0]['id'], 'citation_as_written': 'lead', 'occurrence_index': 1}
    assert anchors.resolve_mention(item, text, w) is None
    text = 'abc reference xyz'
    w = {'start': 4, 'end': 13, 'core_start': 4, 'core_end': 13,
         'units': [{'id': 'u', 'start': 4, 'end': 13}]}
    item = {'unit_id': 'u', 'citation_as_written': 'reference', 'occurrence_index': 1}
    with pytest.raises(anchors.ResolutionError, match='clipped'):
        anchors.resolve_mention(item, text, w)
    q = anchors.resolve_quotation({'unit_id': 'u', 'quotation_as_written': 'reference',
        'occurrence_index': 1, 'complete': True, 'attribution': 'uncertain'}, text, w)
    assert q['location_status'] == 'resolved' and not q['complete'] and q['boundary_clipped']


def test_new_response_schema_requires_quotations_not_context():
    schema = research.DiscoveredAuthorities.model_json_schema()
    assert set(schema['required']) == {'mentions', 'unattributed_quotations', 'limitations'}
    fields = schema['$defs']['Mention']['properties']
    assert 'context' not in fields and 'quotations' in fields
    def strict(node):
        if isinstance(node, dict):
            if node.get('type') == 'object':
                assert node['additionalProperties'] is False
                assert set(node['properties']) == set(node['required'])
            for value in node.values():
                strict(value)
        elif isinstance(node, list):
            for value in node:
                strict(value)
    strict(schema)
