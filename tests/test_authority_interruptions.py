"""Recovery candidates retain original gaps, unresolved coverage, and SQL navigation."""
import copy
import json
from types import SimpleNamespace

import pytest
from flask import current_app

from backend.ai.token_budget import estimate_text_tokens
from backend.database import db
from backend.domains.legal import authority_research as research, authority_sources as sources
from backend.models import AgentArtifact
from tests.test_authority_research import ops, lookup_args, record
from tests.test_authority_quotations import quotation
from tests.test_agent_controller import agent
from tests.test_document_preparation import app


def install(monkeypatch, ops, text, query, *, gap_page=2, quote=False, index=1, unit_id=None):
    boundary = text.index('INTERRUPTION')
    blocks = [{'id': 'b1', 'start': 0, 'end': boundary, 'page': 1},
              {'id': 'b2', 'start': boundary, 'end': len(text), 'page': gap_page}]
    doc = {'filename': 'interrupted.pdf', 'manifest': {'text': text, 'blocks': blocks, 'extraction': {'status': 'complete'}},
           'artifact_id': ops.snapshot['files'][0]['artifact_id']}
    ops.document = lambda uid: doc
    def discover(*args, **kw):
        unit = next(u for u in kw['window']['units'] if u['start'] == 0)
        row = {'unit_id': unit_id or unit['id'], 'citation_as_written': '123 U.S. 456' if quote else query,
               'occurrence_index': index, 'kind': 'case', 'case_name': None,
               'proposition': 'A document claim, not verified law.', 'quotations': []}
        if quote:
            row['quotations'] = [dict(quotation(text, query), unit_id=unit['id'])]
            # The citation itself is in a later source unit.
            row['unit_id'] = next(u['id'] for u in kw['window']['units'] if u['start'] <= text.index('123 U.S. 456') < u['end'])
        return {'mentions': [row], 'unattributed_quotations': [], 'limitations': []}
    monkeypatch.setattr(research, '_discover_mentions', discover)
    args = lookup_args(None, mode='audit')
    args.targets = [SimpleNamespace(file_id=ops.snapshot['files'][0]['file_id'], draft_id=None, text=None, start=None, end=None)]
    return args


def test_discontinuous_citation_candidate_does_not_resolve_or_hide_meaningful_gap(ops, monkeypatch):
    text = 'alpha\nINTERRUPTION: a substantive legal exception.\nbeta'
    args = install(monkeypatch, ops, text, 'alpha beta')
    result = research.lookup(ops, args)
    assert not result['coverage_summary']['complete']
    assert result['review_items'][0]['location_uncertain']
    diagnostic = result['review_items'][0]['location_diagnostic']
    assert diagnostic['reason'] == 'interruption_candidates_available'
    payload = result['interruption_recovery']
    assert payload['status'] == 'candidate_only'
    assert estimate_text_tokens(payload) <= payload['allowance'] == 2000
    candidate = payload['candidates'][0]
    assert candidate['contiguous_match'] is False and candidate['all_query_wording_represented']
    assert candidate['occurrence_index_applied'] is False and candidate['header_classification'] == 'not_performed'
    assert [f['text'] for f in candidate['fragments']] == ['alpha', 'beta']
    assert candidate['interruption']['text'] == '\nINTERRUPTION: a substantive legal exception.\n'
    enclosing = candidate['enclosing_range']
    assert text[enclosing['start']:enclosing['end']] == text
    artifact = record(result['research_id'])
    assert diagnostic['recovery_id'] in artifact['interruption_candidates']
    assert payload['details_artifact_id'] == result['research_id']
    assert artifact['targets'][0]['prepared_artifact_id'] == ops.snapshot['files'][0]['artifact_id']


def test_quote_candidate_stays_incomplete_when_citation_is_resolved(ops, monkeypatch):
    text = 'alpha\nINTERRUPTION\nbeta\n\n123 U.S. 456'
    result = research.lookup(ops, install(monkeypatch, ops, text, 'alpha beta', quote=True))
    assert result['coverage_summary']['complete']  # Citation locations only.
    assert not result['review_items'][0]['location_uncertain']
    q = result['extraction']['quotations'][0]
    assert q['quotation_as_written'] is None and not q['complete']
    assert q['location_status'] == 'unresolved' and q['authority_comparison'] == 'pending'
    assert q['diagnostic']['recovery_id'] in record(result['research_id'])['interruption_candidates']
    assert result['interruption_recovery']['paired_count'] >= 1
    assert result['extraction']['quotation_limitations']


@pytest.mark.parametrize('index,unit', [(0, None), (True, None), (1, 'invented')])
def test_invalid_locator_does_not_trigger_fragment_search(ops, monkeypatch, index, unit):
    text = 'alpha INTERRUPTION beta'
    result = research.lookup(ops, install(monkeypatch, ops, text, 'alpha beta', index=index, unit_id=unit))
    assert 'interruption_recovery' not in result
    assert record(result['research_id'])['coverage']['failed_chunks'][0]['reason'] in {'invalid_occurrence_index', 'invalid_unit'}


def test_recovery_token_budget_preserves_all_alternatives_and_reports_omissions(ops, monkeypatch):
    text = 'alpha INTERRUPTION ' + 'beta ' * 150
    monkeypatch.setitem(current_app.config, 'LEGAL_FRAGMENT_RECOVERY_TOKENS', 600)
    args = install(monkeypatch, ops, text, 'alpha beta')
    result = research.lookup(ops, args)
    payload = result['interruption_recovery']
    assert estimate_text_tokens(payload) <= 600
    assert payload['candidate_count'] == 150
    assert payload['omitted_candidate_count'] > 0
    assert payload['candidate_count'] == payload['displayed_candidate_count'] + payload['omitted_candidate_count']
    saved = record(result['research_id'])
    index = next(iter(saved['interruption_candidates'].values()))['index']
    assert index['paired_count'] == 150
    assert sum(len(v) for v in index['tails'].values()) == 150
    # Revisiting an unchanged operation reuses its published candidates.
    before = db.session.get(AgentArtifact, result['research_id']).content_json
    research.lookup(ops, args)
    assert db.session.get(AgentArtifact, result['research_id']).content_json == before


def test_oversized_gap_is_not_shown_as_an_entire_small_excerpt(ops, monkeypatch):
    text = 'alpha INTERRUPTION ' + 'important intervening wording ' * 600 + 'beta'
    monkeypatch.setitem(current_app.config, 'LEGAL_FRAGMENT_RECOVERY_TOKENS', 1200)
    result = research.lookup(ops, install(monkeypatch, ops, text, 'alpha beta'))
    payload = result['interruption_recovery']
    assert estimate_text_tokens(payload) <= 1200
    candidate = payload['candidates'][0]
    gap = candidate['interruption']
    assert gap['body_not_presented'] and 'text' not in gap
    assert gap['end'] - gap['start'] > 10000
    assert candidate['source_text_artifact_id']
    assert candidate['relationship_status'] == 'candidate_only'


def test_positive_out_of_range_index_on_full_matches_does_not_broaden(ops, monkeypatch):
    text = 'alpha beta INTERRUPTION alpha SOMETHING beta'
    result = research.lookup(ops, install(monkeypatch, ops, text, 'alpha beta', index=2))
    assert 'interruption_recovery' not in result
    assert record(result['research_id'])['coverage']['failed_chunks'][0]['reason'] == 'invalid_occurrence_index'


def test_next_controller_input_retains_candidate_only_status(agent, monkeypatch):
    from backend.ai import base
    from tests.test_agent_controller import call, tick, last_result
    text = 'alpha INTERRUPTION beta'
    def discovery(*args, **kwargs):
        return {'mentions': [{'unit_id': kwargs['window']['units'][0]['id'],
            'citation_as_written': 'alpha beta', 'occurrence_index': 1, 'kind': 'case',
            'case_name': None, 'proposition': None, 'quotations': []}],
            'unattributed_quotations': [], 'limitations': []}
    monkeypatch.setattr(research, '_discover_mentions', discovery)
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([], None))
    args = {'targets': [{'file_id': None, 'draft_id': None, 'text': text, 'start': None, 'end': None}],
            'purpose': 'Inspect interrupted wording.', 'mode': 'audit', 'research_id': None}
    monkeypatch.setattr(base, 'responses_completion', lambda request: call('lookup_authorities', args, call_id='fragment-lookup'))
    assert tick(agent) == {'continued': True}
    assert tick(agent) == {'continued': True}
    result = last_result(agent)
    assert result['interruption_recovery']['candidates'][0]['kind'] == 'leading_fragment'
    assert not result['interruption_recovery']['candidates'][0]['all_query_wording_represented']
    assert result['review_items'][0]['location_uncertain']
    captured = []
    monkeypatch.setattr(base, 'responses_completion', lambda request: (captured.append(request) or call('list_documents', {}, call_id='inspect')))
    assert tick(agent) == {'continued': True}
    supplied = next(i for i in captured[0]['input'] if i.get('type') == 'function_call_output' and i['call_id'] == 'fragment-lookup')
    assert json.loads(supplied['output']) == result
    assert json.loads(supplied['output'])['interruption_recovery']['status'] == 'candidate_only'
