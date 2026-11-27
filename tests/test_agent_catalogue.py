"""Catalogue grouping for project, current and earlier chat documents."""
from backend.util import agent_catalogue


def card(file_id, scope, current):
    return {'file_id': file_id, 'filename': f'{file_id}.txt', 'relative_path': None,
            'scope': scope, 'current': current, 'generation': 1,
            'source_hash': 'hash', 'characters': 10, 'prepared_artifact_id': 'prep',
            'warning': None, 'coverage': {'extraction': {'status': 'complete', 'gap_count': 0}},
            'metadata': {'document_kind': 'text', 'summary': 'Summary.', 'headline': 'Headline'}}


def test_document_sections_group_by_scope_and_current(monkeypatch):
    cards = [card('project', 'matter', False), card('current', 'chat', True),
             card('earlier', 'chat', False)]
    monkeypatch.setattr(agent_catalogue, 'documents', lambda row: cards)
    sections = agent_catalogue.document_sections(object())
    assert [item['file_id'] for item in sections['project_documents']] == ['project']
    assert [item['file_id'] for item in sections['current_attachments']] == ['current']
    assert [item['file_id'] for item in sections['earlier_chat_documents']] == ['earlier']
    assert sections['project_documents'][0]['metadata']['summary'] == 'Summary.'
    assert sections['current_attachments'][0]['metadata']['summary'] == 'Summary.'
    assert sections['earlier_chat_documents'][0]['metadata']['summary'] == 'Summary.'
