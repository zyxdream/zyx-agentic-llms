"""Project-level context payloads and refresh behavior."""
import json
from datetime import datetime

from backend.ai import base
from backend.ai.workspace_schemas import ProjectContextResult
from backend.database import db
from backend.models import ChatThread, Project, ProjectContext
from backend.workspace import project_context
from tests.test_agent_controller import agent
from tests.test_document_preparation import app


def test_empty_project_returns_default_notice(agent, monkeypatch):
    project = Project(userId=agent.user_id, name='Empty project')
    db.session.add(project)
    db.session.commit()
    monkeypatch.setattr(project_context, 'enqueue', lambda project_id: None)
    payload = project_context.payload(project.id)
    assert payload['status'] == 'empty'
    assert payload['summary'] == ''
    assert 'No project-level documents' in payload['notice']
    assert payload['documents'] == []


def test_stale_ready_summary_is_preserved_and_marked(agent, monkeypatch):
    project = Project(userId=agent.user_id, name='Stale project')
    db.session.add(project)
    db.session.flush()
    db.session.add(ProjectContext(project_id=project.id, summary='Existing summary',
                                  document_count=1, source_revision='old',
                                  status='ready', updated_at=datetime.utcnow()))
    db.session.commit()
    calls = []
    monkeypatch.setattr(project_context, 'enqueue', lambda project_id: calls.append(project_id))
    payload = project_context.payload(project.id)
    assert payload['status'] == 'stale'
    assert payload['summary'] == 'Existing summary'
    assert calls == [project.id]


def test_project_task_stores_summary_for_project_documents(agent, monkeypatch):
    chat = db.session.get(ChatThread, agent.chat_thread_id)
    monkeypatch.setattr(base, 'chat_completion_parse',
                        lambda *args, **kwargs: ProjectContextResult(summary='Project-level brief.'))
    monkeypatch.setattr(project_context, 'catalog', lambda *args, **kwargs: {
        'revision': 'project-revision',
        'documents': [{'scope': 'matter', 'status': 'ready', 'document_id': 'doc-1',
                       'filename': 'contract.txt', 'relative_path': None, 'file_size': 120,
                       'metadata': {'document_kind': 'contract', 'headline': 'Contract',
                                    'summary': 'A contract.', 'key_points': []}}]})
    project_context.update_project_context_task.run(chat.projectId)
    row = db.session.get(ProjectContext, chat.projectId)
    assert row is not None
    assert row.status == 'ready'
    assert row.summary == 'Project-level brief.'
    assert row.document_count == 1


def test_project_task_marks_empty_project(agent):
    project = Project(userId=agent.user_id, name='No documents')
    db.session.add(project)
    db.session.commit()
    project_context.update_project_context_task.run(project.id)
    row = db.session.get(ProjectContext, project.id)
    assert row is not None
    assert row.status == 'empty'
    assert row.document_count == 0
