"""Final response guidance is last in the controller prompt and in the tool schema."""

from backend import agent_tasks
from backend.ai import agent_tools
from backend.domains.legal.instructions import SYSTEM as LEGAL_SYSTEM


def normalize(text):
    return ' '.join(text.split())


def test_final_response_guidance_follows_the_legal_banner():
    general = agent_tasks.system_instructions(legal=False)
    assert general.endswith(agent_tasks.FINAL_RESPONSE_GUIDANCE)
    assert agent_tasks.SYSTEM in general and LEGAL_SYSTEM not in general
    legal = agent_tasks.system_instructions(legal=True)
    assert legal.endswith(agent_tasks.FINAL_RESPONSE_GUIDANCE)
    assert legal.index(LEGAL_SYSTEM) < legal.index(agent_tasks.FINAL_RESPONSE_GUIDANCE)


def test_final_response_guidance_covers_calibration_structure_and_limitations():
    guidance = normalize(agent_tasks.FINAL_RESPONSE_GUIDANCE)
    for required in (
            'Start immediately with the answer', 'process narration',
            'short Markdown headings', 'bold lead-ins', 'genuine side-by-side comparison',
            'inferences, assumptions and unverified points', 'without stacking hedges',
            'state each once', 'do not repeat them', 'not generic advice'):
        assert required in guidance


def test_complete_task_schema_requires_a_user_facing_response():
    tools = {tool['name']: tool for tool in agent_tools.definitions(legal=False)}
    response = tools['complete_task']['parameters']['properties']['response']
    assert response['type'] == 'string'
    description = normalize(response['description'])
    for required in (
            'Final user-facing answer', 'Start with the requested result',
            'short Markdown headings', 'source locations',
            'inferences, assumptions and unverified points', 'State each limitation once',
            'do not repeat reading-coverage diagnostics',
            'concrete recommendations only when the findings support them'):
        assert required in description
    assert 'response field is the user-facing deliverable' in normalize(
        tools['complete_task']['description'])
