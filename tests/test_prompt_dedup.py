"""The system prompt and tool descriptions must not repeat the same instruction."""
import re

from backend import agent_tasks
from backend.ai import agent_tools
from tests.test_document_preparation import app


def sentences(text):
    normalized = ' '.join(text.split())
    return [item.strip().lower() for item in re.split(r'(?<=[.!?])\s+', normalized)
            if len(item.strip()) > 80]


def test_system_prompt_does_not_repeat_tool_description_sentences(app):
    system = set(sentences(agent_tasks.system_instructions()))
    tools = set()
    for tool in agent_tools.definitions():
        tools.update(sentences(tool.get('description') or ''))
    assert not system & tools
