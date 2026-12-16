import hashlib
import sqlite3
from contextlib import closing

import pytest
from flask_migrate import upgrade

from backend.app import create_app
from backend.database import db
from backend.models import ChatThread, DocumentPreparation, Project, UploadGroup
from backend.util.workspace_service import now
from scripts import transfer_workspace_history as history


@pytest.fixture
def local_history(tmp_path):
    source, destination = tmp_path / 'old.db', tmp_path / 'new.db'
    old_storage, new_storage = tmp_path / 'old-storage', tmp_path / 'new-storage'
    backup = tmp_path / 'backup'
    backup.mkdir()
    original = b'fixture source bytes'
    (backup / 'saved-copy.txt').write_bytes(original)
    (old_storage / 'sources').mkdir(parents=True)
    old_file = old_storage / 'sources/input.txt'
    old_file.write_bytes(b'wrong original file')
    app = create_app({'SQLALCHEMY_DATABASE_URI': f'sqlite:///{source}'})
    with app.app_context():
        upgrade(directory=str(history.ROOT / 'migrations'), revision=history.SOURCE_REVISION)
        client = app.test_client()
        session = client.get('/api/auth/session').get_json()
        credentials = {'email': 'local-owner@example.test', 'password': 'testing-only-password'}
        setup = client.post('/api/auth/setup', json=credentials,
                            headers={'X-Workspace-CSRF': session['csrf_token']})
        owner = setup.get_json()['user']['id']
        instant = now()
        db.session.add(Project(id=48, userId=owner, name='Saved project'))
        db.session.flush()
        db.session.add(ChatThread(id=94, projectId=48, public_id='saved-chat', display_name='Saved chat'))
        db.session.flush()
        db.session.add(UploadGroup(id='uploads', owner_id=owner, project_id=48, chat_thread_id=94,
                                   scope_key='scope', request_key='request', manifest_hash='hash', created_at=instant))
        db.session.flush()
        for document_id, body in (('recoverable', original), ('unavailable', b'missing bytes')):
            db.session.add(DocumentPreparation(
                id=document_id, group_id='uploads', scope_key='scope', client_upload_id=document_id,
                filename='input.txt', file_size=len(body), source_key=str(old_file),
                source_hash=hashlib.sha256(body).hexdigest(), status='ready', checkpoint='ready',
                created_at=instant, updated_at=instant,
            ))
        db.session.commit()
        db.engine.dispose()
    return source, destination, old_storage, new_storage, [backup]


def test_transfer_dry_run_and_cutover_preserve_local_login_and_legacy_files(local_history):
    source, destination, old_storage, new_storage, _ = local_history
    previous_database = source.read_bytes()
    dry = history.transfer(*local_history, dry_run=True)
    assert dry['files'] == {'upload': 1}
    assert [item['id'] for item in dry['unavailable_files']] == ['unavailable']
    assert not destination.exists()
    assert not new_storage.exists()

    transferred = history.transfer(*local_history, dry_run=False)
    assert transferred == {**dry, 'dry_run': False}
    assert source.read_bytes() == previous_database
    assert (old_storage / 'sources/input.txt').read_bytes() == b'wrong original file'
    with closing(sqlite3.connect(destination)) as connection:
        recovered, missing = connection.execute(
            'SELECT source_key FROM document_preparations ORDER BY id').fetchall()
        assert recovered[0].startswith(str(new_storage))
        assert missing == (None,)
        assert connection.execute('PRAGMA foreign_key_check').fetchall() == []

    app = create_app({'SQLALCHEMY_DATABASE_URI': f'sqlite:///{destination}'})
    client = app.test_client()
    session = client.get('/api/auth/session').get_json()
    login = client.post('/api/auth/login', headers={'X-Workspace-CSRF': session['csrf_token']}, json={
        'email': 'local-owner@example.test', 'password': 'testing-only-password',
    })
    assert login.status_code == 200
    chats = client.get('/api/workspace/projects/48/conversations').get_json()['conversations']
    assert [chat['id'] for chat in chats] == ['saved-chat']
    with pytest.raises(ValueError, match='must both be new'):
        history.transfer(*local_history, dry_run=False)


def test_transfer_rejects_active_preparations(local_history):
    source, destination, _, new_storage, _ = local_history
    with closing(sqlite3.connect(source)) as connection, connection:
        connection.execute("UPDATE document_preparations SET status='parsing' WHERE id='recoverable'")
    with pytest.raises(ValueError, match='Finish active requests'):
        history.transfer(*local_history, dry_run=True)
    assert not destination.exists()
    assert not new_storage.exists()
