"""Faithful attribution, independent source evidence, and immutable legacy reporting."""
import copy
import json

import pytest
from pydantic import ValidationError

from backend.ai import base
from backend.database import db
from backend.domains.legal import authority_research as research, citation_review as review
from backend.models import AgentArtifact
from tests.test_agent_controller import agent, call, tick, last_result
from tests.test_document_preparation import app
from tests.test_authority_research import ops, lookup_args, record, REAL_DISCOVER_MENTIONS
from tests.test_authority_quotations import quotation, discover

CITATION = '123 U.S. 456'
QUOTE = 'A source passage [with alteration] ... as quoted.'


def mention(text, quotes=()):
    w = next(research._iter_lookup_windows(text))
    return {'unit_id': next(u['id'] for u in w['units'] if u['start'] <= text.index(CITATION) < u['end']),
            'citation_as_written': CITATION, 'occurrence_index': 1, 'kind': 'case', 'case_name': None,
            'proposition': 'The document attributes this claim to the citation.', 'quotations': list(quotes)}


def test_strict_schema_has_no_inferred_or_uncertain_linked_quotations():
    text = QUOTE + ' See ' + CITATION
    q = quotation(text, QUOTE)
    payload = {'mentions': [mention(text, [q])], 'unattributed_quotations': [], 'limitations': []}
    assert research.DiscoveredAuthorities.model_validate(payload)
    schema = research.DiscoveredAuthorities.model_json_schema()
    assert schema['$defs']['AttributedQuotation']['properties']['attribution']['const'] == 'explicit'
    assert schema['$defs']['UnattributedQuotation']['properties']['attribution']['const'] == 'uncertain'
    assert 'reason' in schema['$defs']['UnattributedQuotation']['required']
    assert 'inferred' not in json.dumps(schema)
    for label in ('inferred', 'uncertain'):
        changed = copy.deepcopy(payload)
        changed['mentions'][0]['quotations'][0]['attribution'] = label
        with pytest.raises(ValidationError):
            research.DiscoveredAuthorities.model_validate(changed)


@pytest.mark.parametrize('reason', [None, '', '   '])
def test_unclear_quotation_requires_a_nonblank_reason(reason):
    text = QUOTE
    q = quotation(text, QUOTE, attribution='uncertain')
    if reason is not None:
        q['reason'] = reason
    with pytest.raises(ValidationError):
        research.DiscoveredAuthorities.model_validate({'mentions': [], 'unattributed_quotations': [q], 'limitations': []})


def test_real_discovery_prompt_accepts_ordinary_notation_and_forbids_proximity_guessing(ops, monkeypatch):
    text = '“' + QUOTE + '” See ' + CITATION + '.'
    supplied = []
    def parse(prompt, schema, **kwargs):
        supplied.append((json.loads(prompt), kwargs['sys_prompt']))
        return schema.model_validate({'mentions': [mention(text, [quotation(text, QUOTE)])],
                                      'unattributed_quotations': [], 'limitations': []})
    monkeypatch.setattr(research, '_discover_mentions', REAL_DISCOVER_MENTIONS)
    monkeypatch.setattr(base, 'chat_completion_parse', parse)
    result = research.lookup(ops, lookup_args(text, mode='audit'))
    prompt = supplied[0][1]
    assert 'Normal legal citation notation' in prompt and 'proximity alone is insufficient' in prompt
    assert 'nonblank reason' in prompt and 'never invent unreadable wording' in prompt
    q = result['extraction']['quotations'][0]
    assert q['location_status'] == 'resolved'
    assert q['attributions'][0]['attribution'] == 'explicit'
    assert result['extraction']['unattributed_quotations'] == []
    assert q['authority_comparison'] == 'pending'


def test_verified_wording_keeps_separate_uncertainty_reasons_without_duplicate_text(ops, monkeypatch):
    text = '“' + QUOTE + '” ' + CITATION + '; 99 F.3d 123.'
    q = quotation(text, QUOTE)
    reason_a = 'Several nearby citations occur; the supplied wording does not identify the quotation source.'
    reason_b = 'The attribution in the footnote is unavailable in the supplied context.'
    discover(monkeypatch, [mention(text, [q])], orphans=[
        dict(q, attribution='uncertain', reason=reason_a),
        dict(q, attribution='uncertain', reason=reason_b)])
    result = research.lookup(ops, lookup_args(text, mode='audit'))
    assert result['coverage_summary']['complete']
    assert not result['review_items'][0]['location_uncertain']
    assert len(result['extraction']['quotations']) == 1
    stored = result['extraction']['quotations'][0]
    assert stored['quotation_as_written'] == QUOTE and stored['location_status'] == 'resolved'
    assert len(stored['attributions']) == 3
    refs = result['extraction']['unattributed_quotations']
    assert len(refs) == 2 and {r['reason'] for r in refs} == {reason_a, reason_b}
    assert {r['quotation_id'] for r in refs} == {stored['quotation_id']}
    assert all(r['source_location'] == stored['source_location'] for r in refs)
    assert reason_a in '\n'.join(result['extraction']['quotation_limitations'])


def test_failed_quote_location_retains_ocr_reason_and_verified_citation(ops, monkeypatch):
    text = 'A readable fragment, with the attribution unreadable. ' + CITATION
    reason = 'OCR obscures both the rest of the quotation and its attribution.'
    q = dict(quotation(text, 'A readable fragment', attribution='uncertain', complete=False), reason=reason)
    missing = dict(q, quotation_as_written='No such source wording')
    discover(monkeypatch, [mention(text)], orphans=[q, missing], limitations=['Do not reconstruct the unreadable text.'])
    result = research.lookup(ops, lookup_args(text, mode='audit'))
    assert result['review_items'][0]['location_status'] == 'resolved'
    quotes = result['extraction']['quotations']
    assert {v['location_status'] for v in quotes} == {'resolved', 'unresolved'}
    assert all(not v['complete'] for v in quotes)
    assert all(v['attributions'][0]['reason'] == reason for v in quotes)
    assert all(v['attributions'][0]['citation'] is None for v in quotes)
    assert all(v['authority_comparison'] == 'pending' for v in quotes)


def test_legacy_inferred_link_projection_is_read_only_and_reaches_review(ops, monkeypatch):
    text = QUOTE + ' ' + CITATION
    discover(monkeypatch, [mention(text, [quotation(text, QUOTE)])])
    first = research.lookup(ops, lookup_args(text, mode='audit'))
    legacy = record(first['research_id'])
    q = next(iter(legacy['quotations'].values()))
    q['attribution'] = 'inferred'
    q['attributions'][0]['attribution'] = 'inferred'
    q['attributions'][0].pop('reason', None)
    for scope in legacy['review_scopes'].values():
        scope['extraction_warnings'].pop('unattributed_quotations', None)
        scope['extraction_warnings']['quotation_limitations'] = []
    uid = ops.save(research.RESEARCH_KIND, legacy)
    db.session.flush()
    before = db.session.get(AgentArtifact, uid).content_json
    memory_before = copy.deepcopy(legacy)
    output = research.extraction_report(legacy)
    projected = output['quotations'][0]
    assert projected['quotation_as_written'] == QUOTE
    assert projected['source_location'] == q['source_location']
    assert projected['attributions'][0]['attribution'] == 'uncertain'
    assert projected['attributions'][0]['citation'] is None
    assert projected['attributions'][0]['reported_citation'] == q['attributions'][0]['citation']
    assert projected['attributions'][0]['reported_attribution'] == 'inferred'
    assert legacy == memory_before
    current = review.for_run(ops.row)
    assert 'inferred' in json.dumps(current['extraction_warnings'])
    warnings = current['extraction_warnings'][0]['unattributed_quotations']
    assert warnings and warnings[0]['research_id']
    rendered = review.render({**current, 'results': [{'review_item_id': item['review_item_id'],
        'status': 'unresolved', 'finding': 'Attribution review remains open.'} for item in current['review_items']]})
    assert 'Some quotations could not be reliably attributed to a cited authority.' in rendered
    assert '| unresolved | Attribution review remains open. |' in rendered
    assert warnings[0]['reported_attribution'] == 'inferred'
    assert db.session.get(AgentArtifact, uid).content_json == before


def test_later_overview_cannot_silently_remove_unclear_attribution(ops, monkeypatch):
    text = QUOTE + ' ' + CITATION
    reason = 'The quotation has multiple possible sources in the supplied document.'
    q = dict(quotation(text, QUOTE, attribution='uncertain'), reason=reason)
    discover(monkeypatch, [mention(text)], orphans=[q])
    first = research.lookup(ops, lookup_args(text, mode='audit'))
    original = db.session.get(AgentArtifact, first['research_id']).content_json
    discover(monkeypatch, [])
    research.lookup(ops, lookup_args(text, first['research_id'], mode='overview'))
    current = review.for_run(ops.row)
    assert reason in json.dumps(current['extraction_warnings'])
    assert current['extraction_warnings'][0]['unattributed_quotations']
    assert db.session.get(AgentArtifact, first['research_id']).content_json == original


def test_reason_reaches_next_controller_and_does_not_force_retry(agent, monkeypatch):
    from backend.domains.legal import authority_sources as sources
    text = QUOTE + ' ' + CITATION
    reason = 'The source context does not clearly establish the association.'
    q = dict(quotation(text, QUOTE, attribution='uncertain'), reason=reason)
    discover(monkeypatch, [mention(text)], orphans=[q])
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([], None))
    args = {'targets': [{'file_id': None, 'draft_id': None, 'text': text, 'start': None, 'end': None}],
            'mode': 'audit', 'purpose': 'Review document quotations.', 'research_id': None}
    monkeypatch.setattr(base, 'responses_completion', lambda request: call('lookup_authorities', args, call_id='unclear-quote'))
    assert tick(agent) == {'continued': True}
    assert tick(agent) == {'continued': True}
    result = last_result(agent)
    assert result['extraction']['unattributed_quotations'][0]['reason'] == reason
    captured = []
    monkeypatch.setattr(base, 'responses_completion', lambda request: (captured.append(request) or call('list_documents', {}, call_id='inspect')))
    assert tick(agent) == {'continued': True}
    observation = next(i for i in captured[0]['input'] if i.get('type') == 'function_call_output' and i['call_id'] == 'unclear-quote')
    assert json.loads(observation['output']) == result
    from backend.agent_tasks import SYSTEM
    assert 'Do not automatically retry every failed field' in SYSTEM
    assert 'proximity' in SYSTEM and 'exhaustive reviews' in SYSTEM


def test_nonexplicit_reannotation_does_not_keep_an_old_explicit_link(ops, monkeypatch):
    text = QUOTE + ' ' + CITATION
    q = quotation(text, QUOTE)
    discover(monkeypatch, [mention(text, [q])])
    first = research.lookup(ops, lookup_args(text, mode='overview'))
    original = db.session.get(AgentArtifact, first['research_id']).content_json
    qid = first['extraction']['quotations'][0]['quotation_id']
    discover(monkeypatch, [mention(text, [dict(q, attribution='inferred')])])
    second = research.lookup(ops, lookup_args(text, first['research_id'], mode='audit'))
    item = second['review_items'][0]
    assert item['quotation_ids'] == [] and item['unattributed_quotation_ids'] == [qid]
    assert item['location_status'] == 'resolved'
    quoted = second['extraction']['quotations'][0]
    assert quoted['quotation_id'] == qid and quoted['quotation_as_written'] == QUOTE
    assert quoted['location_status'] == 'resolved'
    assert quoted['attributions'][0]['attribution'] == 'uncertain'
    assert quoted['attributions'][0]['reported_attribution'] == 'inferred'
    assert db.session.get(AgentArtifact, first['research_id']).content_json == original


def test_explicit_only_plan_reexecutes_previous_version_checkpoints(ops, monkeypatch):
    text = QUOTE + ' ' + CITATION
    discover(monkeypatch, [mention(text, [quotation(text, QUOTE)])])
    monkeypatch.setattr(research, 'CHUNK_PLAN_VERSION', 4)
    first = research.lookup(ops, lookup_args(text, mode='audit'))
    original = db.session.get(AgentArtifact, first['research_id']).content_json
    reason = 'The previous attribution is not established by the supplied document.'
    q = dict(quotation(text, QUOTE, attribution='uncertain'), reason=reason)
    discover(monkeypatch, [mention(text)], orphans=[q])
    monkeypatch.setattr(research, 'CHUNK_PLAN_VERSION', 5)
    second = research.lookup(ops, lookup_args(text, first['research_id'], mode='audit'))
    assert record(second['research_id'])['coverage']['chunk_plan_version'] == 5
    assert record(second['research_id'])['coverage']['plan_id'] != record(first['research_id'])['coverage']['plan_id']
    assert reason in json.dumps(second['extraction']['unattributed_quotations'])
    assert db.session.get(AgentArtifact, first['research_id']).content_json == original
