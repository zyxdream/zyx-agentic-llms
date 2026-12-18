"""Skill registry, load_skill tool and controller precedence."""
import json

import pytest

from backend import agent_tasks
from backend.ai import agent_tools, skills
from backend.models import AgentArtifact
from tests.test_agent_controller import agent, last_result, operation
from tests.test_document_preparation import app


@pytest.fixture
def isolated_skills(monkeypatch):
    monkeypatch.setattr(skills, 'SKILLS', dict(skills.SKILLS))


def test_skill_registry_lookup_filtering_and_catalogue(isolated_skills):
    legal = skills.Skill(
        id='legal-test', title='Legal test', description='Legal procedure.',
        triggers=('legal',), tools=('lookup_authorities',), capability='legal',
        controller='Legal controller procedure.')
    skills.register(legal)
    assert [item.id for item in skills.available_skills(legal=True)] == [
        'general-review', 'legal-core', 'legal-authority-research',
        'legal-citation-review', 'legal-quotation-review', 'legal-drafting',
        'legal-source-referencing', 'legal-test']
    assert [item.id for item in skills.available_skills(legal=False)] == ['general-review']
    assert skills.resolve_skills(['general-review'], legal=False)[0].id == 'general-review'
    with pytest.raises(ValueError, match='Unknown skill'):
        skills.resolve_skills(['missing'], legal=True)
    with pytest.raises(ValueError, match='Unknown skill'):
        skills.get_skill('legal-core', legal=False)
    catalogue = skills.skill_catalogue_text(legal=False)
    assert 'general-review' in catalogue
    assert 'legal-core' not in catalogue
    assert 'legal-test' not in catalogue
    assert 'not evidence' in catalogue


def test_legal_skills_split_procedure_by_task():
    core = skills.get_skill('legal-core').controller
    research = skills.get_skill('legal-authority-research').controller
    audit = skills.get_skill('legal-citation-review').controller
    quotation = skills.get_skill('legal-quotation-review').controller
    source = skills.get_skill('legal-source-referencing').controller
    drafting = skills.get_skill('legal-drafting')
    assert 'legal-authority-research' in core and 'legal-citation-review' in core
    assert 'choose overview for distinct reference variants' in research
    assert 'Choose whether further research would resolve a material question' in research
    assert 'citation_review checklist' in audit
    assert 'A search hit locates wording' in quotation
    assert 'Accept explicit matching pagination' in source
    assert 'Place a pinpoint only when supplied evidence locates' in drafting.drafting
    for detail in ('opinion_id=null', 'set search_remaining_opinions=true',
                   'Account for EVERY review_item', 'query=matched_query'):
        assert detail not in core
    assert core not in agent_tasks.system_instructions()


def test_duplicate_skill_id_is_rejected(isolated_skills):
    with pytest.raises(ValueError, match='Duplicate skill ID'):
        skills.register(skills.GENERAL_REVIEW)


def test_load_skill_returns_controller_procedure_and_deduplicates(agent, monkeypatch):
    before = AgentArtifact.query.count()
    operation(agent, monkeypatch, 'load_skill', {'skill_names': ['general-review']})
    result = last_result(agent)
    assert result['kind'] == 'skill_procedure'
    assert result['loaded'][0]['id'] == 'general-review'
    assert 'target_ids' in result['loaded'][0]['content']
    assert result['already_active'] == []
    assert 'not evidence' in result['message']
    assert 'artifact_id' not in result
    assert AgentArtifact.query.count() == before

    operation(agent, monkeypatch, 'load_skill', {'skill_names': ['general-review']})
    again = last_result(agent)
    assert again['loaded'] == []
    assert again['already_active'] == ['general-review']


def test_load_skill_multiple_and_unknown_are_all_or_nothing(agent, monkeypatch, isolated_skills):
    second = skills.Skill(
        id='general-second', title='Second', description='Second procedure.',
        triggers=('second',), tools=(), capability='general',
        controller='Second controller procedure.')
    skills.register(second)
    operation(agent, monkeypatch, 'load_skill', {
        'skill_names': ['general-review', 'general-second', 'general-review']})
    result = last_result(agent)
    assert [item['id'] for item in result['loaded']] == ['general-review', 'general-second']

    operation(agent, monkeypatch, 'load_skill', {
        'skill_names': ['general-second', 'missing']})
    failed = last_result(agent)
    assert failed.get('error') is True
    assert 'Unknown skill' in failed['message']


def test_legal_skills_are_filtered_when_legal_is_disabled(agent, monkeypatch, app, isolated_skills):
    legal = skills.Skill(
        id='legal-test', title='Legal test', description='Legal procedure.',
        triggers=('legal',), tools=(), capability='legal',
        controller='Legal controller procedure.')
    skills.register(legal)
    monkeypatch.setitem(app.config, 'WORKSPACE_LEGAL_ENABLED', False)
    operation(agent, monkeypatch, 'load_skill', {'skill_names': ['legal-test']})
    result = last_result(agent)
    assert result.get('error') is True
    assert 'Unknown skill' in result['message']
    operation(agent, monkeypatch, 'load_skill', {'skill_names': ['legal-core']})
    assert 'Unknown skill' in last_result(agent)['message']
    definitions = {item['name']: item for item in agent_tools.definitions()}
    assert 'load_skill' in definitions
    assert 'general-review' in definitions['load_skill']['description']
    assert 'legal-core' not in definitions['load_skill']['description']
    assert 'legal-test' not in definitions['load_skill']['description']


def test_load_skill_schema_and_controller_precedence():
    schema = next(item for item in agent_tools.definitions()
                  if item['name'] == 'load_skill')['parameters']
    assert schema['required'] == ['skill_names']
    assert schema['properties']['skill_names']['type'] == 'array'
    prompt = agent_tasks.system_instructions()
    assert 'Procedural instructions returned by load_skill' in prompt
    assert 'They are not evidence' in prompt
    assert 'cannot grant tools or permissions' in prompt
