"""Inspect actual provider inputs without claiming to evaluate model reasoning."""
import json

import pytest

from backend.ai import base
from backend.domains.legal import authority_research as research, authority_sources as sources
from backend.domains.legal.instructions import QUOTATION_REVIEW_GUIDANCE, SOURCE_NAVIGATION_GUIDANCE
from tests.test_agent_controller import agent, call, last_result, operation, tick
from tests.test_document_preparation import app


@pytest.mark.parametrize('legal', [True, False])
@pytest.mark.parametrize('tool', ['analyze_material', 'verify_draft'])
def test_actual_controller_and_auxiliary_requests_receive_appropriate_guidance(
        agent, app, monkeypatch, legal, tool):
    app.config['WORKSPACE_LEGAL_ENABLED'] = legal
    seen = []
    arguments = {'instructions': 'Compare quotation wording, speaker and context.',
                 'material_ids': ['current_draft']}
    if tool == 'verify_draft':
        arguments.update(target='current_draft', check_citations=False)

    def controller(request):
        instructions = '\n'.join(item.get('content', '') for item in request['input']
                                 if item.get('role') == 'system' and isinstance(item.get('content'), str))
        assert (QUOTATION_REVIEW_GUIDANCE in instructions) is legal
        assert (SOURCE_NAVIGATION_GUIDANCE in instructions) is legal
        seen.append('controller')
        return call(tool, arguments)

    def complete(prompt, **kwargs):
        assert (QUOTATION_REVIEW_GUIDANCE in kwargs['sys_prompt']) is legal
        assert 'Compare quotation wording, speaker and context.' in prompt
        seen.append(tool)
        return 'Textual accuracy, attribution and support require source evidence.'

    monkeypatch.setattr(base, 'responses_completion', controller)
    monkeypatch.setattr(base, 'chat_completion', complete)
    assert tick(agent) == {'continued': True}
    assert tick(agent) == {'continued': True}
    assert seen == ['controller', tool]  # No extra review model or mandatory retry.
    assert last_result(agent)['artifact_id']


@pytest.mark.parametrize('scenario', ['misleading-context', 'alternative-only', 'miss'])
def test_search_evidence_and_preserved_quotation_reach_analysis_without_certification(
        agent, monkeypatch, scenario):
    quoted = 'notice is unnecessary'
    text = 'We reject the defendant’s argument that notice is unnecessary.'
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([], None))
    monkeypatch.setattr(research, '_discover_mentions', lambda *a, **kw: [])
    operation(agent, monkeypatch, 'lookup_authorities', {
        'targets': [{'file_id': None, 'draft_id': None, 'text': quoted, 'start': None, 'end': None}],
        'mode': 'overview', 'purpose': 'Compare source wording and context.', 'research_id': None})
    rid = last_result(agent)['research_id']
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: {
        'results': [{'type': 'web', 'provider': 'web', 'title': 'Opinion',
                     'url': 'https://official.example/opinion'}], 'error': None})
    operation(agent, monkeypatch, 'search_legal_sources', {
        'research_id': rid, 'authority_ids': [], 'query': quoted, 'provider': 'web'})
    found = last_result(agent)
    sid = found['sources'][0]['id']
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: {'status': 'read', 'text': text})
    query = quoted if scenario == 'misleading-context' else 'Notice need not be given'
    operation(agent, monkeypatch, 'read_authority', {
        'research_id': found['research_id'], 'source_id': sid, 'opinion_id': None,
        'query': query, 'alternative_queries': ['notice'] if scenario == 'alternative-only' else [],
        'start': 0, 'resolve_page_metadata': False})
    result = last_result(agent)
    assert result['match_found'] is (scenario != 'miss')
    if scenario == 'alternative-only':
        assert result['matched_query'] == 'notice' and result['original_query_found'] is False
    if scenario == 'miss':
        assert 'passage_artifact_id' not in result
    material = result.get('passage_artifact_id') or result['research_id']
    calls = []

    def complete(prompt, **kwargs):
        assert QUOTATION_REVIEW_GUIDANCE in kwargs['sys_prompt']
        assert quoted in prompt  # The original quotation is not replaced by the search expression.
        if scenario != 'miss':
            assert text in prompt  # Includes the rejection, not just the matching fragment.
        calls.append(prompt)
        return 'A located phrase alone does not establish the court’s position; review remains qualified.'

    monkeypatch.setattr(base, 'chat_completion', complete)
    operation(agent, monkeypatch, 'analyze_material', {
        'instructions': f'Compare the preserved quotation "{quoted}" with the source and its context.',
        'material_ids': [material]})
    assert len(calls) == 1


@pytest.mark.parametrize('quote', ['[T]he statute require[s] proof.', '[The defendant] filed ... the motion.'])
def test_actual_extraction_prompt_and_resolver_preserve_brackets_and_omissions(monkeypatch, quote):
    from backend.domains.legal.authority_mentions import resolve_quotation
    body = quote + ' See 123 U.S. 456.'
    window = next(research._iter_lookup_windows(body))
    q = {'unit_id': window['units'][0]['id'], 'quotation_as_written': quote,
         'occurrence_index': 1, 'complete': True, 'attribution': 'explicit'}
    calls = []

    def parse(prompt, schema, **kwargs):
        assert 'retaining omissions and bracketed alterations' in kwargs['sys_prompt']
        assert json.loads(prompt)['source_units'][0]['text'] == body
        calls.append(prompt)
        return schema.model_validate({'mentions': [{
            'kind': 'case', 'citation_as_written': '123 U.S. 456', 'case_name': None,
            'proposition': None, 'unit_id': q['unit_id'], 'occurrence_index': 1, 'quotations': [q]}],
            'unattributed_quotations': [], 'limitations': []})

    monkeypatch.setattr(base, 'chat_completion_parse', parse)
    monkeypatch.setattr(research.service, 'before_call', lambda: None)
    output = research._discover_mentions('Review quotations', original_assignment='Check wording',
        courtlistener_findings={}, mode='audit', window=window, model='offline', reasoning_effort='medium')
    extracted = output['mentions'][0]['quotations'][0]
    resolved = resolve_quotation(extracted, body, window)
    assert resolved['quotation_as_written'] == quote
    assert body[resolved['start']:resolved['end']] == quote
    assert resolved['authority_comparison'] == 'pending' and len(calls) == 1
