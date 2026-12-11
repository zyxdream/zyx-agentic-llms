"""Model argument tolerance: normalize unambiguous mistakes, keep strict failures."""
import pytest

from backend.ai import agent_tools


def test_python_run_accepts_a_json_encoded_artifact_list():
    parsed = agent_tools.arguments('python_run', {
        'code': 'result = 1',
        'file_ids': '["file-a"]',
        'artifact_ids': '["artifact-a", "artifact-b"]',
    })
    assert parsed.file_ids == ['file-a']
    assert parsed.artifact_ids == ['artifact-a', 'artifact-b']
    assert agent_tools.arguments('python_run', {
        'code': 'result = 1', 'file_ids': [], 'artifact_ids': [],
    }).artifact_ids == []


@pytest.mark.parametrize('value', ['not-json', '["ok", 1]', '"single"', '{"a": 1}'])
def test_python_run_rejects_non_list_json_strings(value):
    with pytest.raises(ValueError):
        agent_tools.arguments('python_run', {
            'code': 'result = 1', 'file_ids': [], 'artifact_ids': value,
        })


def test_read_authority_clears_alternatives_when_there_is_no_query():
    parsed = agent_tools.arguments('read_authority', {
        'research_id': 'saved-research', 'source_id': 'saved-source',
        'opinion_id': None, 'query': None,
        'alternative_queries': ['unused phrase'],
        'start': 0, 'resolve_page_metadata': False,
        'search_remaining_opinions': False,
    })
    assert parsed.alternative_queries == []
    # Alternatives remain valid when a query exists.
    parsed = agent_tools.arguments('read_authority', {
        'research_id': 'saved-research', 'source_id': 'saved-source',
        'opinion_id': None, 'query': 'original phrase',
        'alternative_queries': ['alternative phrase'],
        'start': 0, 'resolve_page_metadata': False,
        'search_remaining_opinions': False,
    })
    assert parsed.alternative_queries == ['alternative phrase']
