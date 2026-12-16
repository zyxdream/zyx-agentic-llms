"""Original upload retention and external-agent staging tests."""
import io
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from werkzeug.datastructures import FileStorage
import pytest

from backend.database import db
from backend.models import DocumentPreparation
from backend.util import document_preparation as prep
from backend.workspace.external_inputs import select_unuploaded_files, stage_turn_inputs
from tests.test_document_preparation import app, run


def upload(filename, data, *, key=None, client_id=None, user_id=1, scope='chat'):
    group = prep.admit_group(user_id, scope, 'draft-1' if scope == 'chat' else 1,
                             key or filename, [{'client_upload_id': client_id or filename,
                             'filename': filename, 'file_size': len(data)}])
    entry = group['documents'][0]
    received = prep.stage_transfer(prep.owned_group(group['group_id'], user_id),
        entry['clientUploadId'], FileStorage(stream=io.BytesIO(data), filename=filename))
    assert run(received)['ok']
    return received['document_id']


def run_row(query, ids):
    snapshot = prep.build_snapshot(1, 'draft-1', {'promptAttachments': [{'file_id': uid} for uid in ids]})
    return SimpleNamespace(data_json=json.dumps({'query': query, 'document_snapshot': snapshot}))


def test_active_non_spreadsheet_source_bytes_survive_preparation_cleanup(app):
    uid = upload('Contract.pdf', b'contract bytes')
    doc = db.session.get(DocumentPreparation, uid)
    path = Path(doc.source_key)
    doc.updated_at = prep.now() - timedelta(days=10)
    db.session.commit()
    prep.reconcile()
    assert path.is_file()
    assert db.session.get(DocumentPreparation, uid).source_key

    cancelled = upload('Notes.txt', b'notes bytes', key='notes')
    cancelled_doc = db.session.get(DocumentPreparation, cancelled)
    cancelled_path = Path(cancelled_doc.source_key)
    prep.cancel_document(cancelled_doc)
    cancelled_doc = db.session.get(DocumentPreparation, cancelled)
    cancelled_doc.updated_at = prep.now() - timedelta(days=10)
    db.session.commit()
    prep.reconcile()
    assert not cancelled_path.exists()
    assert db.session.get(DocumentPreparation, cancelled).source_key is None
    assert path.is_file()


def test_stage_turn_inputs_duplicates_original_files_with_human_filenames_and_prompt(app):
    first = upload('Contract_Draft.pdf', b'first original bytes')
    second = upload('Exhibit_A.docx', b'second original bytes', key='exhibit')
    row = run_row('Compare the indemnification clauses', [first, second])
    with stage_turn_inputs(row) as payload:
        assert payload['query'] == 'Compare the indemnification clauses'
        staged = {item['file_id']: item for item in payload['files']}
        assert set(staged) == {first, second}
        assert Path(staged[first]['staged_path']).name == 'Contract_Draft.pdf'
        assert Path(staged[second]['staged_path']).name == 'Exhibit_A.docx'
        assert Path(staged[first]['staged_path']).read_bytes() == b'first original bytes'
        assert Path(staged[second]['staged_path']).read_bytes() == b'second original bytes'
        assert staged[first]['prepared_artifact_id'] == row_snapshot_entry(row, first)['artifact_id']
        assert staged[second]['prepared_artifact_id'] == row_snapshot_entry(row, second)['artifact_id']
        staging_dir = Path(payload['staging_dir'])
        assert staging_dir.is_dir()
    assert not staging_dir.exists()
    assert Path(db.session.get(DocumentPreparation, first).source_key).is_file()
    assert Path(db.session.get(DocumentPreparation, second).source_key).is_file()


def row_snapshot_entry(row, file_id):
    data = json.loads(row.data_json)
    return next(entry for entry in data['document_snapshot']['files'] if entry['file_id'] == file_id)


def test_stage_turn_inputs_skips_already_uploaded_files_on_follow_up_turns(app):
    first = upload('Turn1.pdf', b'turn one')
    second = upload('Turn2.pdf', b'turn two', key='turn-two')
    row = run_row('Now revise section 2', [first, second])
    assert select_unuploaded_files(json.loads(row.data_json)['document_snapshot'], [first]) == [
        row_snapshot_entry(row, second)]
    with stage_turn_inputs(row, already_uploaded_file_ids=[first]) as payload:
        assert [item['file_id'] for item in payload['files']] == [second]
        assert Path(payload['files'][0]['staged_path']).read_bytes() == b'turn two'


def test_stage_turn_inputs_keeps_duplicate_basenames_as_distinct_files(app):
    first = upload('Report.pdf', b'first report', key='report-one', client_id='report-one.pdf')
    second = upload('Report.pdf', b'second report', key='report-two', client_id='report-two.pdf')
    row = run_row('Compare both reports', [first, second])
    with stage_turn_inputs(row) as payload:
        staged = payload['files']
        assert [Path(item['staged_path']).name for item in staged] == ['Report.pdf', 'Report.pdf']
        assert Path(staged[0]['staged_path']).parent != Path(staged[1]['staged_path']).parent
        assert {Path(item['staged_path']).read_bytes() for item in staged} == {b'first report', b'second report'}


@pytest.mark.parametrize('corrupt', [False, True])
def test_stage_turn_inputs_rejects_missing_or_corrupted_source_bytes(app, corrupt):
    uid = upload('Contract.pdf', b'original bytes')
    doc = db.session.get(DocumentPreparation, uid)
    path = Path(doc.source_key)
    if corrupt:
        path.write_bytes(b'changed')
    else:
        path.unlink()
    row = run_row('Summarize this contract', [uid])
    with pytest.raises(ValueError, match='content changed' if corrupt else 'unavailable'):
        with stage_turn_inputs(row):
            pytest.fail('Invalid source bytes reached staging')
