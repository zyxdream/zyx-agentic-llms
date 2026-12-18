"""Legal playbook ownership and tool-owned mechanics after the split."""

from backend import agent_tasks
from backend.ai import agent_tools, skills
from backend.domains.legal import authority_research as research, authority_sources as sources
from backend.domains.legal.instructions import LEGAL_DOMAIN_GUIDANCE
from tests.test_agent_controller import agent, last_result, operation
from tests.test_document_preparation import app  # noqa: F401  fixture dependency


LEGAL_IDS = [
    'legal-core', 'legal-authority-research', 'legal-citation-review',
    'legal-quotation-review', 'legal-drafting', 'legal-source-referencing']


def test_split_legal_skills_are_registered_and_filtered():
    assert [item.id for item in skills.available_skills(legal=True)] == [
        'general-review', *LEGAL_IDS]
    assert [item.id for item in skills.available_skills(legal=False)] == ['general-review']
    assert all(item.capability == 'legal' for item in skills.available_skills()
               if item.id in LEGAL_IDS)


def test_banner_is_recognition_only_and_core_routes_by_task():
    banner = agent_tasks.system_instructions()
    core = skills.get_skill('legal-core').controller
    assert LEGAL_DOMAIN_GUIDANCE in banner
    assert 'legal-authority-research' not in banner
    assert 'opinion_id=null' not in banner
    assert 'Account for EVERY' not in banner
    for name in LEGAL_IDS[1:]:
        assert name in core
    assert 'Frame the issue' in core
    assert 'A search miss leaves the authority unresolved' in core
    assert 'Choose the sources and further checks' in core
    assert 'opinion_id=null' not in core
    assert 'set search_remaining_opinions=true' not in core
    assert 'Account for EVERY' not in core
    assert 'query=matched_query' not in core


def test_skill_content_owns_its_task_procedure():
    research_skill = skills.get_skill('legal-authority-research')
    audit = skills.get_skill('legal-citation-review')
    quotation = skills.get_skill('legal-quotation-review')
    source = skills.get_skill('legal-source-referencing')
    drafting = skills.get_skill('legal-drafting')
    assert 'audit for every occurrence' in research_skill.controller
    assert 'Discovery does not read opinions or verify support' in research_skill.controller
    assert 'unread opinions' in research_skill.analysis
    assert 'citation_review checklist' in audit.controller
    assert 'Lookup or reading is not proof' in audit.controller
    assert 'Treat bracketed text as the drafter' in quotation.controller
    assert 'separate opinion' in quotation.controller
    assert 'Accept explicit matching pagination' in source.controller
    assert 'Place a pinpoint only when supplied evidence locates' in drafting.drafting


def test_tool_descriptions_and_results_own_field_mechanics():
    lookup = agent_tools.LookupAuthorities
    assert 'creates review items for complete_task' in lookup.model_fields['mode'].description
    assert 'never silently sample' in lookup.model_fields['targets'].description
    assert 'immutable authority_research snapshot' in lookup.model_fields['research_id'].description
    read = agent_tools.ReadAuthority
    assert 'After invalid_opinion_id' in read.model_fields['opinion_id'].description
    assert 'page_evidence covers its stated ranges' in \
        read.model_fields['resolve_page_metadata'].description
    read_description = agent_tools.TOOL_TYPES['read_authority'][1]
    assert 'continuation.next_occurrence' in read_description
    assert 'continuation.next_chunk' in read_description
    assert 'opinion_search.complete=false' in read_description
    complete = agent_tools.Complete
    assert 'list_documents.citation_review' in \
        complete.model_fields['citation_review_results'].description
    assert 'partial lists are not retained' in \
        complete.model_fields['citation_review_results'].description
    assert 'citation_review' in agent_tools.TOOL_TYPES['list_documents'][1]
    assert 'citation review item' in agent_tools.TOOL_TYPES['complete_task'][1]


def test_authority_sources_distinguish_primary_from_secondary():
    read_description = agent_tools.TOOL_TYPES['read_authority'][1]
    assert 'Prefer primary/official sources' in read_description
    assert 'secondary page is not authority' in read_description
    provider = agent_tools.SearchLegalSources.model_fields['provider'].description
    assert 'CourtListener for case-law search' in provider
    assert 'courtconnect for Delaware public docket reports' in provider
    assert 'web for public sources' in provider
    assert 'Search results are leads until read and classified' in provider
    research = skills.get_skill('legal-authority-research').controller
    assert 'Prefer primary/official sources' in research
    assert 'secondary commentary is a lead' in research
    assert 'CourtListener is one case-law index' in research
    assert 'Choose whether further research' in research
    audit = skills.get_skill('legal-citation-review').controller
    assert 'CourtListener miss leaves the citation unresolved' in audit
    assert 'search_legal_sources' in skills.get_skill('legal-citation-review').tools


def test_read_authority_result_includes_explicit_continuation(agent, monkeypatch):
    quoted = 'notice is unnecessary'
    text = 'We reject the argument that notice is unnecessary. Later text follows here.'
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([], None))
    monkeypatch.setattr(research, '_discover_mentions', lambda *a, **kw: [])
    operation(agent, monkeypatch, 'lookup_authorities', {
        'targets': [{'file_id': None, 'draft_id': None, 'text': quoted,
                     'start': None, 'end': None}],
        'mode': 'overview', 'purpose': 'Locate wording.', 'research_id': None})
    rid = last_result(agent)['research_id']
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: {
        'results': [{'type': 'web', 'provider': 'web', 'title': 'Opinion',
                     'url': 'https://official.example/opinion'}], 'error': None})
    operation(agent, monkeypatch, 'search_legal_sources', {
        'research_id': rid, 'authority_ids': [], 'query': quoted, 'provider': 'web'})
    found = last_result(agent)
    sid = found['sources'][0]['id']
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: {'status': 'read', 'text': text})
    operation(agent, monkeypatch, 'read_authority', {
        'research_id': found['research_id'], 'source_id': sid, 'opinion_id': None,
        'query': quoted, 'alternative_queries': [], 'start': 0,
        'resolve_page_metadata': False})
    result = last_result(agent)
    assert result.get('continuation'), sorted(result)
    assert result['continuation']['next_occurrence'] == {
        'query': quoted, 'alternative_queries': [], 'start': result['match_end']}
    expected_chunk = ({'query': None, 'alternative_queries': [], 'start': result['next_start']}
                      if result['next_start'] is not None else None)
    assert result['continuation']['next_chunk'] == expected_chunk
    assert 'passage_artifact_id' in result


def test_no_legal_skill_duplicates_tool_accounting_or_continuation_syntax():
    owners = [skills.get_skill(name).controller for name in LEGAL_IDS]
    for phrase in ('Account for EVERY review_item', 'query=matched_query',
                   'start=next_start', 'opinion_id=null'):
        assert not any(phrase in owner for owner in owners)


def test_controller_instructions_remain_banner_only():
    system = agent_tasks.system_instructions()
    for owner in LEGAL_IDS:
        assert skills.get_skill(owner).controller not in system
