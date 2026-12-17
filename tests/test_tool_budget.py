"""Tool-schema budget measurements and Option A regression ceilings."""
import pytest

from backend.ai import agent_tools, base, tool_budget
from tests.test_document_preparation import app


LEGAL = {'lookup_courtlistener_citations', 'search_legal_sources', 'read_authority'}


def test_definitions_legal_override_and_config_default(app, monkeypatch):
    general = {tool['name'] for tool in agent_tools.definitions(legal=False)}
    legal = {tool['name'] for tool in agent_tools.definitions(legal=True)}
    assert LEGAL <= legal
    assert not LEGAL & general

    monkeypatch.setitem(app.config, 'WORKSPACE_LEGAL_ENABLED', False)
    assert not LEGAL & {tool['name'] for tool in agent_tools.definitions()}
    monkeypatch.setitem(app.config, 'WORKSPACE_LEGAL_ENABLED', True)
    assert LEGAL <= {tool['name'] for tool in agent_tools.definitions()}


def test_tool_schema_tokens_are_positive_and_grow():
    tools = agent_tools.definitions(legal=True)
    one = tool_budget.tool_schema_tokens([tools[0]])
    two = tool_budget.tool_schema_tokens(tools[:2])
    assert 0 < one < two
    assert tool_budget.per_tool_tokens(tools)[tools[0]['name']] == one


def test_report_measures_general_and_legal_within_ceilings(monkeypatch):
    monkeypatch.setattr(base, 'responses_completion', lambda *a, **kw: pytest.fail('provider called'))
    monkeypatch.setattr(base, 'chat_completion', lambda *a, **kw: pytest.fail('provider called'))
    value = tool_budget.report()
    general, legal = value['general'], value['legal']
    assert general['tool_count'] < legal['tool_count']
    assert general['schema_tokens'] > 0 and legal['schema_tokens'] > 0
    assert legal['schema_tokens'] > general['schema_tokens']
    assert value['legal_overhead']['schema_tokens'] == (
        legal['schema_tokens'] - general['schema_tokens'])
    assert value['legal_overhead']['schema_tokens'] < tool_budget.LEGAL_OVERHEAD_WARN_TOKENS
    assert value['legal_overhead']['share_of_general'] < tool_budget.LEGAL_OVERHEAD_WARN_RATIO
    assert legal['schema_tokens'] < tool_budget.TOOL_SCHEMA_WARN_TOKENS
    assert value['skill_catalogue_tokens'] > 0
    assert set(value['legal_tools']) == LEGAL
    assert LEGAL.isdisjoint(value['general_tools'])


def test_comparison_uses_the_same_measured_packs():
    value = tool_budget.comparison()
    static, packs, activation = (
        value['static_superset'], value['session_packs'], value['activation_time'])
    assert static['general_schema_tokens'] == packs['general_pack_tokens']
    assert static['legal_schema_tokens'] == packs['legal_pack_tokens']
    assert activation['start_tokens'] == static['general_schema_tokens']
    assert activation['activated_legal_tokens'] == static['legal_schema_tokens']
    assert activation['activation_delta_tokens'] > 0
    assert static['schema_changes_per_run'] == packs['schema_changes_per_run'] == 0
