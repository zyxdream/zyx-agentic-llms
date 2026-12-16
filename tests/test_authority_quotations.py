"""Quotation evidence and citation-location failures remain independently inspectable."""
import json
from types import SimpleNamespace

from backend.domains.legal import authority_research as research, citation_review as review
from backend.models import AgentArtifact
from backend.database import db
from tests.test_authority_research import ops, record, lookup_args, CITATION, anchored_mentions
from tests.test_agent_controller import agent
from tests.test_document_preparation import app


def quotation(text, value, *, complete=True, attribution='explicit'):
    w = next(research._iter_lookup_windows(text))
    offset = text.index(value) if value in text else 0
    unit = next(u for u in w['units'] if u['start'] <= offset < u['end'])
    return {'unit_id': unit['id'], 'quotation_as_written': value, 'occurrence_index': 1,
            'complete': complete, 'attribution': attribution}


def discover(monkeypatch, rows, *, orphans=(), limitations=()):
    def run(*args, **kwargs):
        return {'mentions': anchored_mentions(rows, kwargs['window']),
                'unattributed_quotations': list(orphans), 'limitations': list(limitations)}
    monkeypatch.setattr(research, '_discover_mentions', run)


def test_shared_quote_keeps_separate_attributions_and_source_exact_text(ops, monkeypatch):
    quoted = 'An [altered] sentence ... with qualifications.'
    text = quoted + '\n\n' + CITATION + ' and 99 F.3d 123 support different uses.'
    q = quotation(text, quoted)
    discover(monkeypatch, [
        {'citation_as_written': CITATION, 'context': text, 'kind': 'case', 'case_name': 'Wrong Caption',
         'proposition': 'First attributed claim', 'quotations': [q]},
        {'citation_as_written': '99 F.3d 123', 'context': text, 'kind': 'case', 'case_name': None,
         'proposition': 'Second attributed claim', 'quotations': [dict(q, attribution='inferred')]},
    ])
    result = research.lookup(ops, lookup_args(text, mode='audit'))
    evidence = result['extraction']['quotations']
    assert len(evidence) == 1
    item = evidence[0]
    assert item['quotation_as_written'] == quoted and item['authority_comparison'] == 'pending'
    span = item['source_location']
    assert text[span['start']:span['end']] == quoted
    assert len(item['attributions']) == 2
    assert {a['attribution'] for a in item['attributions']} == {'explicit', 'uncertain'}
    unclear = next(a for a in item['attributions'] if a['attribution'] == 'uncertain')
    assert unclear['reported_attribution'] == 'inferred' and unclear['citation'] is None
    assert unclear['reported_citation']['citation_as_reported'] == '99 F.3d 123'
    assert 'inferred' in unclear['reason']
    linked = next(r for r in result['review_items'] if r['citation'] == CITATION)
    unlinked = next(r for r in result['review_items'] if r['citation'] == '99 F.3d 123')
    assert linked['quotation_ids'] == [item['quotation_id']]
    assert unlinked['quotation_ids'] == [] and unlinked['unattributed_quotation_ids'] == [item['quotation_id']]
    assert all(not r['location_uncertain'] for r in result['review_items'])
    wrong = next(r for r in result['review_items'] if r['citation'] == CITATION)
    assert wrong['case_name'] is None and wrong['reported_case_name'] == 'Wrong Caption'
    assert wrong['case_name_validation']['status'] == 'unconfirmed'
    assert result['coverage_summary']['complete']  # Citation location coverage only.
    assert result['extraction']['metadata_warnings']
    assert result['extraction_warnings'][0]['metadata_warnings']


def test_failed_and_partial_quotes_do_not_erase_citation(ops, monkeypatch):
    text = 'An available fragment; ' + CITATION
    discover(monkeypatch, [{'citation_as_written': CITATION, 'context': text, 'kind': 'case',
        'case_name': None, 'proposition': None, 'quotations': [
            quotation(text, 'An available fragment', complete=False),
            quotation(text, 'An invented quotation')]}], limitations=['The quotation continues outside the supplied scope.'])
    result = research.lookup(ops, lookup_args(text, mode='audit'))
    assert len(result['review_items']) == 1 and not result['review_items'][0]['location_uncertain']
    assert result['extraction']['quotation_locations'] == {'resolved': 1, 'unresolved': 1, 'partial': 2}
    assert 'The quotation continues outside the supplied scope.' in result['extraction']['quotation_limitations']
    missing = next(q for q in result['extraction']['quotations'] if q['location_status'] == 'unresolved')
    assert missing['quotation_as_written'] is None and missing['reported_quotation'] == 'An invented quotation'
    assert missing['diagnostic']['original_reason'] == 'no_match'
    assert missing['diagnostic']['paired_count'] == 0
    assert missing['diagnostic']['relationship_status'] == 'candidate_only'
    assert 'source_version' in missing['diagnostic']
    assert result['coverage_summary']['complete']
    rendered = review.render({**result, 'results': [{'review_item_id': result['review_items'][0]['review_item_id'],
        'status': 'unresolved', 'finding': 'Quotation comparison remains open.'}]})
    assert 'Some quotations could not be located in full in the original text.' in rendered
    assert 'outside the supplied scope' not in rendered
    assert '| unresolved | Quotation comparison remains open. |' in rendered


def test_unattributed_quote_is_retained_even_when_no_citation_identified(ops, monkeypatch):
    text = 'The court allegedly said: “A substantive quotation.”'
    discover(monkeypatch, [], orphans=[dict(quotation(text, 'A substantive quotation.', attribution='uncertain'), reason='No supporting citation is established in the supplied text.')])
    result = research.lookup(ops, lookup_args(text, mode='audit'))
    assert result['review_items'] == []
    q = result['extraction']['quotations'][0]
    assert q['attributions'][0]['citation'] is None
    assert q['attributions'][0]['attribution'] == 'uncertain'
    assert q['source_location']['start'] == text.index('A substantive')


def test_quote_survives_unlocated_citation_and_reports_its_own_ranges(ops, monkeypatch):
    text = 'The actual quotation appears here.'
    discover(monkeypatch, [{'citation_as_written': '99 U.S. 999', 'kind': 'case', 'case_name': None,
        'proposition': 'Alleged authority claim', 'quotations': [quotation(text, 'actual quotation')]}])
    result = research.lookup(ops, lookup_args(text, mode='audit'))
    assert result['extraction']['citation_locations']['unresolved'] == 1
    assert result['extraction']['quotation_locations']['resolved'] == 1
    assert not result['coverage_summary']['complete']
    assert result['review_items'][0]['location_uncertain']
    assert result['review_items'][0]['quotation_ids']
    assert result['extraction']['quotations'][0]['attributions'][0]['citation']['status'] == 'unresolved'


def test_identical_words_at_two_positions_are_distinct_quotations(ops, monkeypatch):
    value = 'Quoted sentence.'
    text = value + ' ' + value + ' ' + CITATION
    first = quotation(text, value)
    second = dict(first, occurrence_index=2)
    discover(monkeypatch, [{'citation_as_written': CITATION, 'kind': 'case', 'case_name': None,
        'context': text, 'proposition': None, 'quotations': [first, second]}])
    result = research.lookup(ops, lookup_args(text))
    assert len(result['extraction']['quotations']) == 2
    assert len({q['source_location']['start'] for q in result['extraction']['quotations']}) == 2


def test_new_plan_does_not_reuse_old_discovery_checkpoints(ops, monkeypatch):
    text = 'A quotation. ' + CITATION
    discover(monkeypatch, [{'citation_as_written': CITATION, 'kind': 'case', 'case_name': None,
        'context': text, 'proposition': None, 'quotations': [quotation(text, 'A quotation.')]}])
    first = research.lookup(ops, lookup_args(text, mode='audit'))
    original = db.session.get(AgentArtifact, first['research_id']).content_json
    old = json.loads(original)
    old['coverage']['plan_id'] = 'previous-extraction-version'
    old_id = ops.save(research.RESEARCH_KIND, old)
    db.session.flush()
    calls = []
    def empty(*args, **kwargs):
        calls.append(kwargs)
        return {'mentions': [], 'unattributed_quotations': [], 'limitations': []}
    monkeypatch.setattr(research, '_discover_mentions', empty)
    research.lookup(ops, lookup_args(text, old_id, mode='audit'))
    assert calls and db.session.get(AgentArtifact, first['research_id']).content_json == original


def test_quotation_deduplication_uses_source_version_and_original_ranges():
    text = 'prefix Quoted.'
    first = {'id': 'whole', 'start': 0, 'file_id': 'f', 'prepared_artifact_id': 'v1'}
    second = dict(first, id='selected-part', start=7)
    registry = {}
    def add(meta, body):
        w = next(research._iter_lookup_windows(body))
        return research._record_quotations(registry, meta, [], body, w, [quotation(body, 'Quoted.')])[0]
    a = add(first, text)
    b = add(second, text[7:])
    assert a == b
    assert add(dict(second, prepared_artifact_id='v2'), text[7:]) != a
    assert add(dict(second, start=100), text[7:]) != a


def test_real_controller_receives_quotation_outcomes_in_next_input(agent, monkeypatch):
    from backend.ai import base
    from tests.test_agent_controller import call, tick, last_result
    text = 'Quoted source wording. ' + CITATION
    q = quotation(text, 'Quoted source wording.')
    discover(monkeypatch, [{'citation_as_written': CITATION, 'kind': 'case', 'case_name': None,
        'proposition': 'The document attributes this wording to the case.', 'quotations': [q]}])
    from backend.domains.legal import authority_sources as sources
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([], None))
    args = {'targets': [{'file_id': None, 'draft_id': None, 'text': text, 'start': None, 'end': None}],
            'mode': 'audit', 'purpose': 'Check attributed quotations.', 'research_id': None}
    monkeypatch.setattr(base, 'responses_completion', lambda request: call('lookup_authorities', args, call_id='lookup-quotation'))
    assert tick(agent) == {'continued': True}
    assert tick(agent) == {'continued': True}
    result = last_result(agent)
    assert result['extraction']['quotations'][0]['quotation_as_written'] == 'Quoted source wording.'
    requests = []
    monkeypatch.setattr(base, 'responses_completion', lambda request: (requests.append(request) or call('list_documents', {}, call_id='inspect')))
    assert tick(agent) == {'continued': True}
    observation = next(i for i in requests[0]['input'] if i.get('type') == 'function_call_output' and i['call_id'] == 'lookup-quotation')
    assert json.loads(observation['output']) == result
    assert json.loads(observation['output'])['extraction']['quotations'][0]['authority_comparison'] == 'pending'


def test_later_unconfirmed_name_does_not_inherit_a_previous_valid_name(ops, monkeypatch):
    text = 'Smith v. Jones, ' + CITATION
    row = {'citation_as_written': CITATION, 'case_name': 'Smith v. Jones', 'kind': 'case',
           'context': text, 'proposition': None, 'quotations': []}
    discover(monkeypatch, [row])
    first = research.lookup(ops, lookup_args(text, mode='overview'))
    original = db.session.get(AgentArtifact, first['research_id']).content_json
    discover(monkeypatch, [dict(row, case_name='Fabricated v. Caption')])
    # Change the selected purpose to execute a fresh operation on the same source.
    args = lookup_args(text, first['research_id'], mode='audit')
    args.purpose = 'Recheck the same citation with independently extracted metadata.'
    second = research.lookup(ops, args)
    item = second['review_items'][0]
    assert item['case_name'] is None and item['case_name_validation']['status'] == 'unconfirmed'
    occurrence = record(second['research_id'])['authorities'][0]['occurrences'][0]
    assert occurrence['case_name_as_used'] is None
    assert db.session.get(AgentArtifact, first['research_id']).content_json == original
