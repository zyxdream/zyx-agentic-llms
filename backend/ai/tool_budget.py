"""Measure controller tool-schema tokens for exposure-policy decisions.

The estimate intentionally uses the same serialized-payload token counter as
agent compaction and provider preflight. Values are comparative: they include
the tool wrapper overhead and are not strictly additive across tools.
"""
from backend.ai import agent_tools, model_settings
from backend.ai.skills import skill_catalogue_text
from backend.ai.token_budget import estimate_text_request, estimate_text_tokens
from backend import agent_tasks


# Regression ceilings for the measured controller schemas. Raise them only with
# a recorded measurement and a tool-exposure review.
TOOL_SCHEMA_WARN_TOKENS = 16_000
LEGAL_OVERHEAD_WARN_TOKENS = 4_000
LEGAL_OVERHEAD_WARN_RATIO = 0.40


def tool_schema_tokens(tools):
    return estimate_text_tokens({'tools': tools})


def per_tool_tokens(tools):
    return {tool['name']: tool_schema_tokens([tool]) for tool in tools}


def first_call_tokens(tools, *, legal):
    system = agent_tasks.system_instructions() if legal else agent_tasks.SYSTEM
    model = model_settings.load_model_settings()['roles']['controller']['model']
    request = {
        'model': model,
        'max_output_tokens': 256,
        'input': [
            {'role': 'system', 'content': system},
            {'role': 'user', 'content': 'Current assignment and attachments.'},
        ],
        'tools': tools,
    }
    return estimate_text_request(request)


def _measure(*, legal, row=None):
    tools = agent_tools.definitions(row, legal=legal)
    schema = tool_schema_tokens(tools)
    first_call = first_call_tokens(tools, legal=legal)
    return {
        'tool_count': len(tools),
        'schema_tokens': schema,
        'first_call_input_tokens': first_call,
        'schema_share': schema / first_call if first_call else 0.0,
        'per_tool': per_tool_tokens(tools),
        'tools': [tool['name'] for tool in tools],
    }


def report(row=None):
    general = _measure(legal=False, row=row)
    legal = _measure(legal=True, row=row)
    overhead = legal['schema_tokens'] - general['schema_tokens']
    return {
        'general': general,
        'legal': legal,
        'legal_overhead': {
            'tool_count': legal['tool_count'] - general['tool_count'],
            'schema_tokens': overhead,
            'share_of_general': overhead / general['schema_tokens'] if general['schema_tokens'] else 0.0,
            'share_of_first_call': overhead / general['first_call_input_tokens']
            if general['first_call_input_tokens'] else 0.0,
        },
        'skill_catalogue_tokens': estimate_text_tokens(skill_catalogue_text(legal=True)),
        'legal_tools': sorted(agent_tools.LEGAL_TOOLS),
        'general_tools': sorted(set(general['tools']) - agent_tools.LEGAL_TOOLS),
    }


def comparison(row=None):
    data = report(row)
    return {
        'static_superset': {
            'general_schema_tokens': data['general']['schema_tokens'],
            'legal_schema_tokens': data['legal']['schema_tokens'],
            'schema_changes_per_run': 0,
        },
        'session_packs': {
            'general_pack_tokens': data['general']['schema_tokens'],
            'legal_pack_tokens': data['legal']['schema_tokens'],
            'schema_changes_per_run': 0,
        },
        'activation_time': {
            'start_tokens': data['general']['schema_tokens'],
            'activated_legal_tokens': data['legal']['schema_tokens'],
            'activation_delta_tokens': data['legal_overhead']['schema_tokens'],
            'schema_changes_per_run': 'one or more',
        },
    }
