"""Selected skills append analysis and drafting fragments after domain guidance."""
import json

import pytest

from backend import agent_tasks
from backend.ai import agent_tools, base, skills
from backend.database import db
from backend.models import AgentArtifact
from backend.util import document_drafts
from tests.test_agent_controller import agent, last_result, operation
from tests.test_document_preparation import app


@pytest.fixture
def isolated_skills(monkeypatch):
    monkeypatch.setattr(skills, 'SKILLS', dict(skills.SKILLS))


def register_test_skill(*, capability='general'):
    skill = skills.Skill(
        id='test-skill', title='Test skill', description='Test procedure.',
        triggers=('test',), tools=(), capability=capability,
        controller='CONTROLLER-ONLY-MARKER',
        analysis='ANALYSIS-ONLY-MARKER',
        drafting='DRAFTING-ONLY-MARKER')
    skills.register(skill)
    return skill


def legacy(name, **updates):
    values = {'instructions': 'Apply the request.', 'material_ids': [], 'domain': 'general'}
    if name == 'analyze_material':
        values['target_ids'] = []
    if name == 'revise_draft':
        values['target'] = 'current_draft'
        values['revision_mode'] = 'general_revision'
    values.update(updates)
    return values


def test_skill_ids_schema_and_legacy_normalization():
    tools = {item['name']: item for item in agent_tools.definitions()}
    for name in ('analyze_material', 'create_draft', 'revise_draft'):
        schema = tools[name]['parameters']
        assert 'skill_ids' in schema['required']
        assert schema['properties']['skill_ids']['type'] == 'array'
        original = legacy(name)
        snapshot = json.loads(json.dumps(original))
        assert agent_tools.arguments(name, original).skill_ids == []
        assert original == snapshot


def test_analysis_receives_selected_skill_fragment_only(agent, monkeypatch, isolated_skills):
    register_test_skill()
    seen = {}

    def complete(prompt, **options):
        seen['sys_prompt'] = options['sys_prompt']
        return 'Findings.'

    monkeypatch.setattr(base, 'chat_completion', complete)
    operation(agent, monkeypatch, 'analyze_material',
              legacy('analyze_material', skill_ids=['test-skill']))
    result = last_result(agent)
    assert not result.get('error'), result
    prompt = seen['sys_prompt']
    assert agent_tools.GENERAL_ANALYSIS_GUIDANCE in prompt
    assert document_drafts.GENERAL_SOURCE_GUIDANCE in prompt
    assert 'ANALYSIS-ONLY-MARKER' in prompt
    assert 'DRAFTING-ONLY-MARKER' not in prompt
    assert 'CONTROLLER-ONLY-MARKER' not in prompt
    from backend.domains.legal.instructions import COURT_ATTRIBUTION_GUIDANCE, LEGAL_SOURCE_GUIDANCE
    assert COURT_ATTRIBUTION_GUIDANCE not in prompt
    assert LEGAL_SOURCE_GUIDANCE not in prompt
    saved = json.loads(db.session.get(AgentArtifact, result['artifact_id']).content_json)
    assert saved['skill_ids'] == ['test-skill']


def test_legal_analysis_appends_skill_fragment_after_domain_addendum(
        agent, monkeypatch, isolated_skills):
    register_test_skill(capability='legal')
    seen = {}

    def complete(prompt, **options):
        seen['sys_prompt'] = options['sys_prompt']
        return 'Legal findings.'

    monkeypatch.setattr(base, 'chat_completion', complete)
    operation(agent, monkeypatch, 'analyze_material',
              legacy('analyze_material', domain='legal', skill_ids=['test-skill']))
    assert not last_result(agent).get('error')
    prompt = seen['sys_prompt']
    from backend.domains.legal.instructions import LEGAL_ANALYSIS_GUIDANCE
    assert prompt.index(agent_tools.GENERAL_ANALYSIS_GUIDANCE) < \
        prompt.index(document_drafts.GENERAL_SOURCE_GUIDANCE)
    assert prompt.index(document_drafts.GENERAL_SOURCE_GUIDANCE) < \
        prompt.index(LEGAL_ANALYSIS_GUIDANCE)
    assert prompt.index(LEGAL_ANALYSIS_GUIDANCE) < prompt.index('ANALYSIS-ONLY-MARKER')


@pytest.mark.parametrize('domain', ['general', 'legal'])
@pytest.mark.parametrize('revision', [False, True])
@pytest.mark.parametrize('presentation_version', [None, 1])
def test_write_document_appends_drafting_fragment_after_domain_guidance(
        monkeypatch, domain, revision, presentation_version):
    captured = {}

    def provider(prompt, schema, **options):
        captured['sys_prompt'] = options['sys_prompt']
        if schema is document_drafts.MarkdownRevisionResult:
            return schema(mode='patch', title=None, markdown=None,
                          replacements=[], update_court_format=False)
        return schema(
            title='Doc', markdown='Body', update_court_format=False)

    monkeypatch.setattr(base, 'chat_completion_parse', provider)
    document_drafts.write_document(
        assignment='A', instructions='I', conversation={}, materials=[],
        target={'title': 'Doc', 'markdown': 'Body'} if revision else None,
        answers=[], model='model', reasoning_effort='low', domain=domain,
        skill_fragments='\nDRAFTING-ONLY-MARKER', presentation_version=presentation_version)
    prompt = captured['sys_prompt']
    assert prompt.count(document_drafts.INTENT_AND_INSIGHT_GUIDANCE) == 1
    assert (document_drafts.CONCISE_WRITING_GUIDANCE in prompt) == (presentation_version == 1)
    assert prompt.index(document_drafts.BASE_DRAFT_INSTRUCTIONS) < \
        prompt.index('DRAFTING-ONLY-MARKER')
    if domain == 'legal':
        assert document_drafts.LEGAL_DRAFT_INSTRUCTIONS in prompt
        assert prompt.index(document_drafts.LEGAL_DRAFT_INSTRUCTIONS) < \
            prompt.index('DRAFTING-ONLY-MARKER')
    else:
        assert document_drafts.LEGAL_DRAFT_INSTRUCTIONS not in prompt


def test_draft_operation_uses_drafting_section_and_records_skill_ids(
        agent, monkeypatch, isolated_skills):
    register_test_skill()
    captured = []

    def writer(**kwargs):
        captured.append(kwargs)
        return document_drafts.MarkdownDraftResult(
            title='Doc', markdown='Body', update_court_format=False)

    monkeypatch.setattr(document_drafts, 'write_document', writer)
    operation(agent, monkeypatch, 'create_draft',
              legacy('create_draft', skill_ids=['test-skill']))
    result = last_result(agent)
    assert not result.get('error'), result
    fragment = captured[0]['skill_fragments']
    assert 'DRAFTING-ONLY-MARKER' in fragment
    assert 'ANALYSIS-ONLY-MARKER' not in fragment
    assert 'CONTROLLER-ONLY-MARKER' not in fragment
    saved = json.loads(db.session.get(AgentArtifact, result['artifact_id']).content_json)
    assert saved['skill_ids'] == ['test-skill']


def test_empty_skill_ids_add_nothing(agent, monkeypatch, isolated_skills):
    register_test_skill()
    seen = {}

    def complete(prompt, **options):
        seen['sys_prompt'] = options['sys_prompt']
        return 'Findings.'

    monkeypatch.setattr(base, 'chat_completion', complete)
    operation(agent, monkeypatch, 'analyze_material', legacy('analyze_material'))
    assert not last_result(agent).get('error')
    expected = (agent_tools.GENERAL_ANALYSIS_GUIDANCE + agent_tools.MATERIAL_USE_GUIDANCE
                + document_drafts.GENERAL_SOURCE_GUIDANCE)
    assert seen['sys_prompt'] == expected


def test_duplicate_skill_ids_render_fragment_once(agent, monkeypatch, isolated_skills):
    register_test_skill()
    seen = {}

    def complete(prompt, **options):
        seen['sys_prompt'] = options['sys_prompt']
        return 'Findings.'

    monkeypatch.setattr(base, 'chat_completion', complete)
    operation(agent, monkeypatch, 'analyze_material',
              legacy('analyze_material', skill_ids=['test-skill', 'test-skill']))
    result = last_result(agent)
    assert not result.get('error')
    assert seen['sys_prompt'].count('ANALYSIS-ONLY-MARKER') == 1
    saved = json.loads(db.session.get(AgentArtifact, result['artifact_id']).content_json)
    assert saved['skill_ids'] == ['test-skill']


def test_unknown_skill_is_rejected_before_provider(agent, monkeypatch, isolated_skills):
    monkeypatch.setattr(base, 'chat_completion', lambda *a, **kw: pytest.fail('provider called'))
    operation(agent, monkeypatch, 'analyze_material',
              legacy('analyze_material', skill_ids=['missing']))
    result = last_result(agent)
    assert result.get('error') is True
    assert 'Unknown skill' in result['message']


def test_legal_skill_is_rejected_when_legal_is_disabled(
        agent, monkeypatch, app, isolated_skills):
    register_test_skill(capability='legal')
    monkeypatch.setitem(app.config, 'WORKSPACE_LEGAL_ENABLED', False)
    monkeypatch.setattr(base, 'chat_completion', lambda *a, **kw: pytest.fail('provider called'))
    operation(agent, monkeypatch, 'analyze_material',
              legacy('analyze_material', skill_ids=['test-skill']))
    result = last_result(agent)
    assert result.get('error') is True
    assert 'Unknown skill' in result['message']


def test_skill_sections_never_enter_controller_instructions(isolated_skills):
    register_test_skill()
    system = agent_tasks.system_instructions()
    catalogue = skills.skill_catalogue_text()
    for marker in ('CONTROLLER-ONLY-MARKER', 'ANALYSIS-ONLY-MARKER', 'DRAFTING-ONLY-MARKER'):
        assert marker not in system
        assert marker not in catalogue
