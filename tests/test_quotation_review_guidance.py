"""Inspect actual provider inputs without claiming to evaluate model reasoning."""
import json

import pytest

from backend import agent_tasks as tasks
from backend.ai import base, agent_tools
from backend.ai.agent_tools import (
    AnalyzeRequest, CitationReviewResult, Complete, GENERAL_ANALYSIS_GUIDANCE, ReadAuthority)
from backend.database import db
from backend.domains.legal import authority_research as research, authority_sources as sources
from backend.domains.legal.instructions import (
    COURT_ATTRIBUTION_GUIDANCE, LEGAL_CORE_CONTROLLER, LEGAL_DOMAIN_GUIDANCE,
    LEGAL_QUOTATION_REVIEW_CONTROLLER, QUOTATION_REVIEW_GUIDANCE)
from backend.models import AgentArtifact
from backend.util import workspace_service as service
from backend.util.document_drafts import GENERAL_SOURCE_GUIDANCE, LEGAL_SOURCE_GUIDANCE
from tests.test_agent_controller import agent, call, last_result, operation, tick
from tests.test_document_preparation import app


@pytest.mark.parametrize('legal', [True, False])
def test_actual_controller_and_auxiliary_requests_receive_appropriate_guidance(
        agent, app, monkeypatch, legal):
    app.config['WORKSPACE_LEGAL_ENABLED'] = legal
    seen = []
    tool = 'analyze_material'
    arguments = {'instructions': 'Compare quotation wording, speaker and context.',
                 'target_ids': ['current_draft'], 'material_ids': [],
                 'domain': 'legal' if legal else 'general'}

    def controller(request):
        instructions = '\n'.join(item.get('content', '') for item in request['input']
                                 if item.get('role') == 'system' and isinstance(item.get('content'), str))
        assert (LEGAL_DOMAIN_GUIDANCE in instructions) is legal
        assert (QUOTATION_REVIEW_GUIDANCE in instructions) is False
        assert (QUOTATION_REVIEW_GUIDANCE in LEGAL_CORE_CONTROLLER) is False
        assert QUOTATION_REVIEW_GUIDANCE in LEGAL_QUOTATION_REVIEW_CONTROLLER
        seen.append('controller')
        return call(tool, arguments)

    def complete(prompt, **kwargs):
        assert (QUOTATION_REVIEW_GUIDANCE in kwargs['sys_prompt']) is legal
        assert (COURT_ATTRIBUTION_GUIDANCE in kwargs['sys_prompt']) is legal
        assert GENERAL_SOURCE_GUIDANCE in kwargs['sys_prompt']
        assert (LEGAL_SOURCE_GUIDANCE in kwargs['sys_prompt']) is legal
        assert ('Assess only from supplied authority passages' in kwargs['sys_prompt']) is legal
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
        assert 'Assess only from supplied authority passages' in kwargs['sys_prompt']
        assert quoted in prompt  # The original quotation is not replaced by the search expression.
        if scenario != 'miss':
            assert text in prompt  # Includes the rejection, not just the matching fragment.
        else:
            assert text not in prompt  # Metadata selection does not supply opinion passage text.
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


def test_quotation_guidance_requires_bracket_review_and_missing_passage_disclosure():
    for phrase in ('Treat bracketed text as the drafter',
                   'An ellipsis permits omission',
                   'Assess only from supplied authority passages',
                   'report the quotation, attribution and support as unverified'):
        assert phrase in QUOTATION_REVIEW_GUIDANCE
    assert 'verbatim' in AnalyzeRequest.model_fields['instructions'].description
    assert 'brackets and ellipses' in AnalyzeRequest.model_fields['instructions'].description
    assert 'does not embed passage text' in AnalyzeRequest.model_fields['material_ids'].description
    assert 'quotation-wording' in CitationReviewResult.model_fields['finding'].description
    assert 'retrieved authority passage' in CitationReviewResult.model_fields['finding'].description
    assert 'identity-only' in Complete.model_fields['citation_review_results'].description


def test_general_analysis_guidance_stays_on_the_requested_scope():
    assert 'Focus on the user' in GENERAL_ANALYSIS_GUIDANCE
    assert 'Do not treat supporting context as the target' in GENERAL_ANALYSIS_GUIDANCE


def test_opinion_identity_guidance_does_not_assume_the_lead_opinion():
    assert 'miss applies only to the selected opinion' in \
        ReadAuthority.model_fields['opinion_id'].description
    assert 'Do not assume the first or lead opinion' in \
        ReadAuthority.model_fields['opinion_id'].description
    assert 'Use the reader\'s opinion-role and coverage fields' in QUOTATION_REVIEW_GUIDANCE
    assert 'separate opinion' in QUOTATION_REVIEW_GUIDANCE
    assert 'A phrase miss applies only to the selected opinion' in ReadAuthority.model_fields[
        'opinion_id'].description


def test_fallback_guidance_requires_one_bounded_pass_and_coverage_disclosure():
    description = ReadAuthority.model_fields['search_remaining_opinions'].description
    assert 'non-null query is required' in description
    assert 'Use false when query=null' in description
    assert 'one bounded pass' in description
    assert 'opinion_matches' in description
    assert 'query' in description
    assert 'Invalid opinion selection returns choices' in \
        agent_tools.TOOL_TYPES['read_authority'][1]
    assert 'search_remaining_opinions=true requires a non-null query' in \
        agent_tools.TOOL_TYPES['read_authority'][1]
    assert 'supply the preserved quotation as query' in ReadAuthority.model_fields[
        'opinion_id'].description
    assert 'opinion_search.complete=false' in agent_tools.TOOL_TYPES['read_authority'][1]
    assert 'continuation.next_occurrence' in agent_tools.TOOL_TYPES['read_authority'][1]
    assert 'match index is not supplied passage text' in QUOTATION_REVIEW_GUIDANCE
    assert 'incomplete opinion coverage' in QUOTATION_REVIEW_GUIDANCE
    assert 'do not report that the case lacks the wording' in QUOTATION_REVIEW_GUIDANCE


def test_bracketed_quotation_and_passage_reach_analysis_verbatim(agent, monkeypatch):
    quoted = 'The statute require[s] proof of injury.'
    source_text = 'The statute requires proof of injury. The court so held.'
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([], None))
    monkeypatch.setattr(research, '_discover_mentions', lambda *a, **kw: [])
    operation(agent, monkeypatch, 'lookup_authorities', {
        'targets': [{'file_id': None, 'draft_id': None, 'text': quoted,
                     'start': None, 'end': None}],
        'mode': 'overview', 'purpose': 'Compare the preserved quotation.', 'research_id': None})
    step = tasks.steps(agent).filter_by(kind='tool').first()
    passage_id = 'passage-bracket-test'
    db.session.add(AgentArtifact(id=passage_id, run_id=agent.id, step_id=step.id,
        kind=research.SOURCE_KIND, content_json=json.dumps({
            'kind': research.SOURCE_KIND, 'role': 'passage', 'text': source_text,
            'match_found': True, 'original_query_found': False,
            'matched_query': 'proof of injury', 'match_start': 13, 'match_end': 28,
            'page_evidence': [], 'matched_published_pages': None}),
        created_at=service.now()))
    db.session.commit()
    calls = []

    def complete(prompt, **kwargs):
        assert QUOTATION_REVIEW_GUIDANCE in kwargs['sys_prompt']
        assert quoted in prompt
        assert source_text in prompt
        assert 'proof of injury' in prompt
        calls.append(prompt)
        return 'Wording, attribution and support reported separately.'

    monkeypatch.setattr(base, 'chat_completion', complete)
    operation(agent, monkeypatch, 'analyze_material', {
        'instructions': f'Compare the preserved quotation "{quoted}" with the authority passage.',
        'material_ids': [passage_id]})
    assert len(calls) == 1


def test_analysis_receives_opinion_role_and_case_map(agent, monkeypatch):
    quoted = 'The statute require[s] proof of injury.'
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([], None))
    monkeypatch.setattr(research, '_discover_mentions', lambda *a, **kw: [])
    operation(agent, monkeypatch, 'lookup_authorities', {
        'targets': [{'file_id': None, 'draft_id': None, 'text': quoted,
                     'start': None, 'end': None}],
        'mode': 'overview', 'purpose': 'Identify the opinion role.', 'research_id': None})
    step = tasks.steps(agent).filter_by(kind='tool').first()
    passage_id = 'passage-opinion-role-test'
    opinion_map = [
        {'opinion_id': 7, 'type': '020lead', 'role': 'Majority', 'role_group': 'majority'},
        {'opinion_id': 8, 'type': '040dissent', 'role': 'Dissent', 'role_group': 'dissent'},
        {'opinion_id': 9, 'type': '030concurrence', 'role': 'Concurrence', 'role_group': 'concurrence'},
    ]
    db.session.add(AgentArtifact(id=passage_id, run_id=agent.id, step_id=step.id,
        kind=research.SOURCE_KIND, content_json=json.dumps({
            'kind': research.SOURCE_KIND, 'role': 'passage',
            'text': 'The statute requires proof of injury. The court so held.',
            'opinion_id': 8, 'opinion_type': '040dissent', 'opinion_role': 'Dissent',
            'case_opinions': opinion_map, 'case_opinion_count': 3,
            'case_opinions_truncated': False,
            'opinion_search': {'scope': 'remaining_on_miss',
                               'trigger': 'selected_opinion_miss',
                               'searched_opinion_ids': [7, 8],
                               'failed_opinion_ids': [],
                               'unsearched_opinion_ids': [9],
                               'complete': False, 'truncated': True,
                               'stop_reason': 'opinion_cap'},
            'opinion_matches': [{'opinion_id': 8, 'opinion_type': '040dissent',
                                 'opinion_role': 'Dissent', 'matched_query': 'proof of injury',
                                 'original_query_found': True, 'match_start': 13, 'match_end': 28}],
            'match_found': True, 'matched_query': 'proof of injury',
            'match_start': 13, 'match_end': 28,
            'page_evidence': [], 'matched_published_pages': None}),
        created_at=service.now()))
    db.session.commit()
    calls = []

    def complete(prompt, **kwargs):
        assert QUOTATION_REVIEW_GUIDANCE in kwargs['sys_prompt']
        assert 'opinion_role' in prompt and 'Dissent' in prompt
        assert 'case_opinions' in prompt and 'Majority' in prompt
        assert 'opinion_search' in prompt
        assert 'opinion_matches' in prompt
        assert 'unsearched_opinion_ids' in prompt
        assert 'match index is not supplied passage text' in kwargs['sys_prompt']
        calls.append(prompt)
        return 'The passage is from a dissent; majority adoption is unresolved.'

    monkeypatch.setattr(base, 'chat_completion', complete)
    operation(agent, monkeypatch, 'analyze_material', {
        'instructions': 'Identify the opinion role and whether the majority adopts the wording.',
        'material_ids': [passage_id]})
    assert len(calls) == 1
