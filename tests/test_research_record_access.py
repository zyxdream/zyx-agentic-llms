"""Saved research findings stay readable without duplicating their state."""

import json
from types import SimpleNamespace

from backend.database import db
from backend.models import AgentArtifact
from backend.util import research_follow_up
from tests.test_agent_controller import agent, last_result, operation
from tests.test_document_preparation import app
from tests.test_research_follow_up import read_document


def enable_questions(row):
    data = json.loads(row.data_json)
    data['_research_follow_up'] = True
    row.data_json = json.dumps(data)
    db.session.commit()


def open_question(row, monkeypatch, **extra):
    assert operation(row, monkeypatch, 'save_research_follow_up', {
        'action': 'open', 'question': 'What evidence is required before approval?',
        'consequence': 'Determine whether the proposed approval is supported.', **extra,
    }) == {'continued': True}
    result = last_result(row)
    assert not result.get('error'), result
    return result


def test_question_revision_artifact_is_readable_and_preserves_immutable_state(agent, monkeypatch, app):
    enable_questions(agent)
    opened = open_question(agent, monkeypatch)
    original = db.session.get(AgentArtifact, opened['artifact_id'])
    original_body = original.content_json
    assert json.loads(original_body) == opened['question']
    assert 'artifact_id' not in opened['question']

    text = 'A signed approval certificate must accompany the application.'
    passage = read_document(agent, monkeypatch, 'approval-policy.txt', text)
    assert operation(agent, monkeypatch, 'save_research_follow_up', {
        'action': 'resolve', 'question_id': opened['question_id'], 'outcome': 'answered',
        'finding': 'Obtain a signed approval certificate before approving the application.',
        'evidence_artifact_id': passage, 'quote': text,
    }) == {'continued': True}
    resolved = last_result(agent)
    assert not resolved.get('error'), resolved
    assert resolved['artifact_id'] != opened['artifact_id']
    assert resolved['question']['revision'] == 2
    assert db.session.get(AgentArtifact, original.id).content_json == original_body
    canonical, = research_follow_up.records(agent)
    assert canonical == resolved['question']
    assert 'artifact_id' not in canonical

    response = app.test_client().get(f'/api/workspace/runs/{agent.id}/artifacts/{resolved["artifact_id"]}')
    assert response.status_code == 200
    assert response.json['kind'] == 'research_follow_up'
    assert response.json['content']['evidence']['quote'] == text

    from backend import workspace_runs
    monkeypatch.setattr(workspace_runs, 'current_user', SimpleNamespace(id=2))
    assert app.test_client().get(
        f'/api/workspace/runs/{agent.id}/artifacts/{resolved["artifact_id"]}').status_code == 404


def test_no_op_attachment_returns_the_existing_revision_artifact(agent, monkeypatch):
    enable_questions(agent)
    passage = read_document(agent, monkeypatch, 'approval-policy.txt', 'Approval requires a signed certificate.')
    opened = open_question(agent, monkeypatch, source_artifact_id=passage)
    assert operation(agent, monkeypatch, 'save_research_follow_up', {
        'action': 'attach', 'question_id': opened['question_id'], 'source_artifact_id': passage,
    }) == {'continued': True}
    repeated = last_result(agent)
    assert not repeated.get('error'), repeated
    assert repeated['artifact_id'] == opened['artifact_id']
    assert repeated['question'] == opened['question']
    assert AgentArtifact.query.filter_by(run_id=agent.id, kind='research_follow_up').count() == 1
