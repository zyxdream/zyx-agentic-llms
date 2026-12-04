"""Active skill state, task scope and compaction rehydration."""
import json

import pytest

from backend import agent_tasks
from backend.ai import token_budget
from backend.database import db
from backend.util import skill_state, workspace_service as service
from tests.test_agent_controller import agent, last_result, operation
from tests.test_agent_context import (
    add_group, checkpoint, context_row, prepare, request_for, small_context_window,
    summary_provider)
from tests.test_document_preparation import app


def payload(row):
    db.session.refresh(row)
    return json.loads(row.payload_json)['agent_context']


def test_load_skill_records_run_scoped_state_and_deduplicates(agent, monkeypatch):
    operation(agent, monkeypatch, 'load_skill', {'skill_names': ['general-review']})
    state = payload(agent)['active_skills']
    assert state['task_key'] == skill_state.task_key(agent)
    assert state['skills']['general-review']['title'] == 'General review'
    assert state['skills']['general-review']['loaded_sequence'] > 0

    operation(agent, monkeypatch, 'load_skill', {'skill_names': ['general-review']})
    result = last_result(agent)
    assert result['loaded'] == []
    assert result['already_active'] == ['general-review']


def test_legacy_payload_reconstructs_ready_load_steps_but_skips_errors(agent):
    _, tools = add_group(
        agent, [{'kind': 'skill_procedure', 'loaded': [
            {'id': 'general-review', 'title': 'General review', 'content': 'Procedure'}]}],
        names=['load_skill'], arguments=[{'skill_names': ['general-review']}])
    assert skill_state.active(agent) == {
        'general-review': {'loaded_sequence': tools[0].sequence, 'title': ''}}

    _, failed = add_group(
        agent, [{'error': True, 'message': 'Unknown skill'}],
        names=['load_skill'], arguments=[{'skill_names': ['missing']}])
    assert 'missing' not in skill_state.active(agent)


def test_uncompacted_skill_uses_tool_result_not_a_pin(context_row, monkeypatch):
    operation(context_row, monkeypatch, 'load_skill', {'skill_names': ['general-review']})
    items = prepare(context_row)
    assert checkpoint(context_row) is None
    text = json.dumps(items)
    assert 'skill_procedure' in text
    assert 'Identify the target and supporting context' in text
    assert '<active_skill_procedure' not in text


def test_compaction_rehydrates_active_skill_once(context_row, monkeypatch):
    operation(context_row, monkeypatch, 'load_skill', {'skill_names': ['general-review']})
    add_group(context_row, [{'text': 'large later source ' * 16000}], names=['read_sources'])
    prompts = summary_provider(monkeypatch, 'Active general-review; later source read.')
    monkeypatch.setitem(token_budget.CONTEXT_LIMITS, 'context-test',
                        small_context_window(context_row, headroom=5000))
    request = request_for(context_row)
    request.pop('max_output_tokens')
    from tests.test_agent_context import claim
    token = claim(context_row)
    items = prepare(context_row, request, token=token)
    assert checkpoint(context_row)
    text = json.dumps(items)
    assert '<active_skill_procedure status=\\"rehydrated\\">' in text
    assert text.count('Identify the target and supporting context') == 1
    # The original tool result is gone; only the pin carries the procedure.
    outputs = [json.loads(item['output']) for item in items
               if item.get('type') == 'function_call_output']
    assert not any(output.get('kind') == 'skill_procedure' for output in outputs)
    # The summary retains the active ID, not the procedure body.
    assert prompts
    assert 'general-review' in prompts[0][0]
    assert 'Identify the target and supporting context' not in prompts[0][0]

    second = prepare(context_row, request, token=token)
    assert json.dumps(second).count('Identify the target and supporting context') == 1


def test_new_assignment_suspends_prior_skills(agent, monkeypatch):
    operation(agent, monkeypatch, 'load_skill', {'skill_names': ['general-review']})
    data = json.loads(agent.data_json)
    data['query'] = 'A different, unrelated assignment.'
    agent.data_json = service.encode(data)
    db.session.commit()
    db.session.refresh(agent)

    assert skill_state.active(agent) == {}
    assert skill_state.rehydrated(agent, 999999) is None

    operation(agent, monkeypatch, 'load_skill', {'skill_names': ['general-review']})
    result = last_result(agent)
    assert [item['id'] for item in result['loaded']] == ['general-review']
    assert result['already_active'] == []


def test_disabled_legal_skill_is_not_rehydrated(context_row, app, monkeypatch):
    operation(context_row, monkeypatch, 'load_skill', {'skill_names': ['legal-core']})
    monkeypatch.setitem(app.config, 'WORKSPACE_LEGAL_ENABLED', False)
    add_group(context_row, [{'text': 'large later source ' * 16000}], names=['read_sources'])
    summary_provider(monkeypatch, 'Legal skill loaded earlier; later source read.')
    monkeypatch.setitem(token_budget.CONTEXT_LIMITS, 'context-test',
                        small_context_window(context_row, headroom=5000))
    request = request_for(context_row)
    request.pop('max_output_tokens')
    text = json.dumps(prepare(context_row, request))
    assert 'legal-core' in text
    assert 'unavailable in the current catalog' in text
    assert 'Legal research is optional' not in text


def test_publication_clears_active_skills(agent, monkeypatch):
    operation(agent, monkeypatch, 'load_skill', {'skill_names': ['general-review']})
    operation(agent, monkeypatch, 'complete_task',
              {'response': 'Done.', 'candidate_id': None})
    assert not last_result(agent).get('error'), last_result(agent)
    assert 'active_skills' in payload(agent)
    assert skill_state.active(agent) == {}


def test_controller_instructions_do_not_include_skill_procedure(agent):
    assert 'Identify the target and supporting context' not in agent_tasks.system_instructions()
