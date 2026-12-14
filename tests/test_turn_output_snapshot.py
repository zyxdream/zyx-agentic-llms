"""Read-only Output snapshots attached to individual conversation turns."""
from datetime import datetime
import json

from backend.database import db
from backend.models import ChatThread, ConversationTurn
from backend.util import workspace_store
from tests.test_workspace_api import client, new_chat


def _turn(chat_id, turn_id, candidate_id, position=0, draft_version=None):
    return ConversationTurn(
        id=turn_id, chat_thread_id=chat_id, position=position,
        user_text='Prompt', assistant_text='Response',
        metadata_json=json.dumps({k: v for k, v in {
            'candidate_id': candidate_id, 'draft_version': draft_version}.items() if v is not None}),
        created_at=datetime.utcnow())


def test_turn_output_snapshot_returns_the_published_version(client):
    chat = new_chat(client)
    row = ChatThread.query.filter_by(public_id=chat['id']).one()
    document = workspace_store.document_for_chat(row.id)
    draft = {'title': 'Risk register', 'format_version': 2, 'source_format': 'markdown',
             'markdown': '# Risk register\n\nFirst-turn output.'}
    version = workspace_store.update_document(
        row.id, document.id, draft, document.draft_version,
        source='agent', candidate_id='candidate-s1')
    db.session.add(_turn(row.id, 'turn-s1', 'candidate-s1', draft_version=version))
    db.session.commit()

    response = client.get(f"/api/workspace/conversations/{chat['id']}/turns/turn-s1/output")
    assert response.status_code == 200
    value = response.get_json()
    assert value['draft_version'] == version
    assert value['candidate_id'] == 'candidate-s1'
    assert value['source'] == 'agent'
    assert value['title'] == 'Risk register'
    assert value['markdown'] == draft['markdown']
    # The conversation payload resolves the version for historical turns.
    restored = client.get(f"/api/workspace/conversations/{chat['id']}").get_json()
    assert restored['history'][0]['metadata']['draft_version'] == version


def test_turn_output_snapshot_is_scoped_to_its_conversation(client):
    chat = new_chat(client)
    row = ChatThread.query.filter_by(public_id=chat['id']).one()
    document = workspace_store.document_for_chat(row.id)
    version = workspace_store.update_document(
        row.id, document.id, {'title': 'T', 'format_version': 2, 'source_format': 'markdown',
                              'markdown': '# T'},
        document.draft_version, source='agent', candidate_id='candidate-one')
    db.session.add(_turn(row.id, 'turn-one', 'candidate-one', draft_version=version))
    db.session.commit()
    other = client.post(f"/api/workspace/projects/{chat['project_id']}/conversations",
                        json={'name': 'Other'}).get_json()
    response = client.get(f"/api/workspace/conversations/{other['id']}/turns/turn-one/output")
    assert response.status_code == 404


def test_turn_without_a_published_output_has_no_snapshot(client):
    chat = new_chat(client)
    row = ChatThread.query.filter_by(public_id=chat['id']).one()
    db.session.add(_turn(row.id, 'turn-none', None))
    db.session.commit()
    response = client.get(f"/api/workspace/conversations/{chat['id']}/turns/turn-none/output")
    assert response.status_code == 404
