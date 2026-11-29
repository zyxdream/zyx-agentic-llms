"""Extraction uncertainty is data for the controller, not runtime-verified identity."""
import json
from pathlib import Path

import pytest

from backend.ai import base
from backend.database import db
from backend.models import AgentArtifact
from backend.util import python_execution
from tests.test_agent_controller import agent, call, last_result, tick
from tests.test_agent_spreadsheets import add_input, observed_run
from tests.test_document_preparation import app


@pytest.mark.parametrize('next_action', ['search_sources', 'read_sources'])
def test_extraction_outcomes_and_canonical_offsets_reach_followup(agent, monkeypatch, tmp_path, next_action):
    """Model/runner doubles verify data flow, not generated-code or model quality."""
    text = 'Préface α🙂\r\nItem A\r\nPayment €20.\r\nItem B\r\nUncertain ending.\r\n'
    uid = add_input(agent, monkeypatch, 'source.txt', text.encode('utf-8'))
    from flask import current_app
    current_app.config['AGENT_PYTHON_STORAGE_DIR'] = str(tmp_path / 'python')
    start, end = text.index('Item A'), text.index('Item B')
    preview_start = text.index('Item B')
    outcomes = [
        {'target': 'A', 'status': 'candidate', 'start': start, 'end': end,
         'text': text[start:end], 'identity_verified': False},
        {'target': 'repeated heading', 'status': 'ambiguous', 'match_count': 2,
         'candidates': [{'start': start}, {'start': preview_start}]},
        {'target': 'absent label', 'status': 'not_found', 'match_count': 0},
        {'target': 'B', 'status': 'boundary_uncertain', 'start': preview_start, 'end': None,
         'preview_end': len(text), 'preview': text[preview_start:], 'reason': 'No established ending marker.'},
    ]
    runner = observed_run(tmp_path, {'targets': outcomes})
    code = f'with open(input_paths[{uid!r}], encoding="utf-8", newline="") as f:\n    text = f.read()\nresult = {{"preview": text[:20]}}'
    def inspect_inputs(script, inputs, artifacts, **kwargs):
        assert script == code
        assert Path(inputs[uid]).read_bytes() == text.encode('utf-8')
        with open(inputs[uid], encoding='utf-8', newline='') as source:
            assert source.read()[start:end] == outcomes[0]['text']
        return runner(script, inputs, artifacts, **kwargs)
    monkeypatch.setattr(python_execution, 'run_python', inspect_inputs)
    requests = []
    def decide(payload):
        requests.append(payload)
        if len(requests) == 1:
            return call('python_run', {'code': code, 'file_ids': [uid], 'artifact_ids': []}, call_id='extract')
        observation = next(x for x in reversed(payload['input']) if x.get('type') == 'function_call_output')
        result = json.loads(observation['output'])
        assert result['status'] == 'success' and result['error'] is False
        assert result['result'] == {'targets': outcomes}
        saved = db.session.get(AgentArtifact, result['artifact_id'])
        assert json.loads(saved.content_json)['result'] == result['result']
        assert result['references'][0]['file_id'] == uid
        if next_action == 'search_sources':
            return call(next_action, dict(action='new', file_ids=[uid], continuation_id=None, requests=[dict(
                request_id='anchor', question='Inspect candidate anchor; other targets remain unresolved.',
                query_candidates=[], exact_phrase='Item A', locations=[], location_use='none')]), call_id='followup')
        return call(next_action, dict(artifact_id=None, ranges=[dict(file_id=uid, start=start, end=end)],
                                      start=0, end=None), call_id='followup')
    monkeypatch.setattr(base, 'responses_completion', decide)
    for _ in range(4):
        assert tick(agent) == {'continued': True}
    assert len(requests) == 2
    if next_action == 'read_sources':
        result = last_result(agent)
        assert result['references'][0]['start'] == start and result['references'][0]['end'] == end
        assert 'Payment €20.' in result['text']
    else:
        assert last_result(agent)['results']
