"""Final response guidance is last in the controller prompt and in the tool schema."""

import pytest

from backend import agent_tasks
from backend.ai import agent_tools
from backend.domains.legal.instructions import SYSTEM as LEGAL_SYSTEM
from backend.util import completion_presentation
from backend.util.document_drafts import INTENT_AND_INSIGHT_GUIDANCE


def normalize(text):
    return ' '.join(text.split())


def test_final_response_guidance_follows_the_legal_banner():
    general = agent_tasks.system_instructions(legal=False)
    assert general.endswith(agent_tasks.FINAL_RESPONSE_GUIDANCE)
    assert INTENT_AND_INSIGHT_GUIDANCE in general
    assert agent_tasks.SYSTEM in general and LEGAL_SYSTEM not in general
    legal = agent_tasks.system_instructions(legal=True)
    assert legal.endswith(agent_tasks.FINAL_RESPONSE_GUIDANCE)
    assert INTENT_AND_INSIGHT_GUIDANCE in legal
    assert legal.index(LEGAL_SYSTEM) < legal.index(agent_tasks.FINAL_RESPONSE_GUIDANCE)


def test_final_response_guidance_covers_calibration_structure_and_limitations():
    guidance = normalize(agent_tasks.FINAL_RESPONSE_GUIDANCE)
    for required in (
            'actual purpose', 'most consequential finding', 'within the requested form and scope',
            'Make the "so what" explicit', 'Prefer synthesis over enumeration',
            'Insight must follow from the evidence', 'not a word target', 'process narration',
            'short Markdown headings', 'bold lead-ins', 'genuine side-by-side comparison',
            'inferences, assumptions and unverified points', 'without stacking hedges',
            'state each once', 'do not repeat them', 'not generic advice'):
        assert required in guidance


@pytest.mark.parametrize('legal', [False, True])
@pytest.mark.parametrize('concise_handoff', [False, True])
def test_complete_task_schema_requires_a_user_facing_response(monkeypatch, legal, concise_handoff):
    monkeypatch.setattr(completion_presentation, 'enabled', lambda row: concise_handoff)
    tools = {tool['name']: tool for tool in agent_tools.definitions(legal=legal)}
    response = tools['complete_task']['parameters']['properties']['response']
    assert response['type'] == 'string'
    description = normalize(response['description'])
    for required in (
            'Final user-facing answer', 'actual purpose', 'most consequential finding',
            'make the takeaway explicit', 'synthesis', 'not a word target',
            'short Markdown headings', 'source locations',
            'inferences, assumptions and unverified points', 'State each limitation once',
            'do not repeat reading-coverage diagnostics',
            'concrete recommendations only when the findings support them'):
        assert required in description
    assert '200 words' not in description
    if concise_handoff:
        assert 'brief but complete enough to orient the reader' in description
    tool_description = normalize(tools['complete_task']['description'])
    for required in ('response field is the user-facing deliverable', 'actual purpose',
                     'most consequential finding', 'make the takeaway explicit'):
        assert required in tool_description


def test_handoff_guidance_has_no_word_target():
    guidance = normalize(agent_tasks.CONCISE_HANDOFF_GUIDANCE)
    assert 'brief but complete enough to orient the reader' in guidance
    assert 'without a word target or automatic truncation' in guidance
    assert '200 words' not in guidance
