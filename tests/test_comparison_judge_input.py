"""Exact source/file evidence for judges; providers and OCR never run."""
import copy
import hashlib
import io
import json
import uuid
from zipfile import ZipFile, ZIP_DEFLATED

import pytest
from werkzeug.datastructures import FileStorage

from backend.database import db
from backend.models import AgentArtifact, AgentStep, DocumentPreparation, UploadedFiles
from backend.util import workspace_service as service, workspace_store
from backend.workspace import comparisons, comparison_judge_input as inputs
from tests.test_workspace_api import client
from tests.test_comparison_generators import comparison


def save(row, sequence, tool, *, result=None, arguments=None, artifacts=()):
    step = AgentStep(id=str(uuid.uuid4()), run_id=row.id, sequence=sequence,
        kind='tool', name=tool, state='ready', arguments_json=json.dumps(arguments or {}),
        result_json=json.dumps(result or {}), created_at=service.now(), updated_at=service.now())
    db.session.add(step)
    saved = []
    for kind, value in artifacts:
        artifact = AgentArtifact(id=str(uuid.uuid4()), run_id=row.id, step_id=step.id,
                                 kind=kind, content_json=json.dumps(value), created_at=service.now())
        db.session.add(artifact)
        saved.append(artifact)
    db.session.flush()
    return step, saved


def completed(c):
    data = json.loads(c.row.data_json)
    data['_comparison'].pop('judge_input_version', None)  # Historical full-evidence fixtures.
    data['_comparison_uploads'] = []
    c.row.data_json = json.dumps(data)
    rows = comparisons.generators(c.row)
    for index, row in enumerate(rows):
        row.status = 'completed'
        row.result_json = json.dumps({'response': f'Generator {index} answer',
            'candidate_id': None, 'text': {'title': 'Existing Output', 'markdown': 'Old Output'},
            'output_files': [], 'file_verification': []})
    db.session.commit()
    return rows


def fake_upload(c):
    data = json.loads(c.row.data_json)
    entry = {'file_id': 'upload-1', 'artifact_id': 'prepared-1', 'source_hash': 'source-hash'}
    captured = {'origin': 'user_uploaded_document', 'file_id': entry['file_id'],
                'prepared_artifact_id': entry['artifact_id'], 'source_hash': entry['source_hash'],
                'text': 'Exact initial source text.'}
    data['document_snapshot']['files'] = [entry]
    data['_comparison_uploads'] = [captured]
    c.row.data_json = json.dumps(data)
    return captured


def test_capture_uploads_uses_accepted_text_locations_and_extraction_gaps(comparison, monkeypatch):
    from backend import document_preparation_tasks as tasks
    from backend.util import document_preparation as prep, preparation_summary
    from backend.util.attachment_parser import manifest_from_blocks
    from tests.test_document_preparation import prepared_provider

    c = comparison
    monkeypatch.setattr(tasks.prepare_document, 'apply_async', lambda **kw: None)
    monkeypatch.setattr(tasks, 'parse_attachment', lambda *a, **kw: manifest_from_blocks(
        [{'text': 'Accepted source body.', 'page': 7}], gaps=[{'code': 'visual_unread', 'page': 8}]))
    monkeypatch.setattr(preparation_summary, '_call', prepared_provider)
    group = prep.admit_group(1, 'chat', c.chat['id'], 'judge-source', [
        {'client_upload_id': 'source', 'filename': 'source.txt', 'file_size': 4}])
    doc = prep.stage_transfer(prep.owned_group(group['group_id'], 1), 'source',
                             FileStorage(stream=io.BytesIO(b'text'), filename='source.txt'))
    for _ in range(100):
        outcome = tasks.prepare_document.run(doc['document_id'], doc['generation'])
        if not outcome.get('continuing'):
            break
    assert outcome['ok']
    data = json.loads(c.row.data_json)
    data['document_snapshot'] = prep.build_snapshot(1, c.chat['id'], {
        'promptAttachments': [{'file_id': doc['document_id'], 'filename': 'source.txt'}]})
    c.row.data_json = json.dumps(data)
    captured = inputs.capture_uploads(c.row)
    assert len(captured) == 1
    source = captured[0]
    assert source['text'] == 'Accepted source body.'
    assert source['blocks'][0]['page'] == 7
    assert source['extraction']['gaps'] == [{'code': 'visual_unread', 'page': 8}]
    assert source['source_hash'] == data['document_snapshot']['files'][0]['source_hash']
    saved = db.session.get(DocumentPreparation, doc['document_id'])
    saved.generation += 1
    db.session.commit()
    with pytest.raises(prep.PreparationError):
        inputs.capture_uploads(c.row)


def test_build_uses_saved_prior_context_and_does_not_claim_unchanged_output_as_new(comparison):
    c = comparison
    completed(c)
    data = json.loads(c.row.data_json)
    data['_comparison_start']['turns'] = [{'turn': ['Earlier question', 'Earlier answer']}]
    data['_comparison_start']['state']['draft'] = {'markdown': 'Initial Output'}
    c.row.data_json = json.dumps(data)
    document = workspace_store.document_for_chat(c.row.chat_thread_id)
    document.draft_json = json.dumps({'markdown': 'Changed live Output'})
    db.session.commit()
    result = inputs.build(c.row)
    assert result['earlier_conversation_and_starting_output']['starting_output']['markdown'] == 'Initial Output'
    assert result['earlier_conversation_and_starting_output']['conversation_turns'][0]['turn'][1] == 'Earlier answer'
    assert [item['generator_run_id'] for item in result['results']] == comparisons.details(c.row)['run_ids']
    assert all(item['output'] is None for item in result['results'])
    assert 'Changed live Output' not in json.dumps(result)


def test_build_preserves_origins_and_keeps_generated_material_out_of_original_evidence(comparison):
    c = comparison
    a, b = completed(c)
    capture = fake_upload(c)
    ref = {'file_id': capture['file_id'], 'prepared_artifact_id': capture['prepared_artifact_id'],
           'start': 0, 'end': 5}
    save(a, 0, 'request_user_input', arguments={'question': 'Which year?'}, result={'answer': '2026'})
    save(b, 0, 'request_user_input', arguments={'question': 'Which currency?'}, result={'answer': 'USD'})
    save(a, 1, 'read_sources', artifacts=[('source', {'text': 'Uploaded read text', 'references': [ref]})])
    save(a, 2, 'lookup_authorities', artifacts=[('authority_source', {
        'role': 'target_text', 'text': 'Uploaded lookup target', 'references': [ref]})])
    save(a, 3, 'search_sources', result={'results': [{**ref, 'excerpt': 'Uploaded search excerpt'}]})
    save(a, 4, 'read_authority', result={'read_status': 'passage_returned'}, artifacts=[
        ('authority_source', {'role': 'source_cache', 'text': 'UNRETURNED CACHE BODY', 'url': 'https://example.test/opinion'}),
        ('authority_source', {'role': 'passage', 'text': 'Exact external passage', 'url': 'https://example.test/opinion',
                              'start': 4, 'end': 26, 'extraction_complete': False, 'unreadable_pages': [3]})])
    save(a, 5, 'web_search', artifacts=[('web_search', {'generated_summary': 'MODEL SEARCH SUMMARY',
        'results': [{'url': 'https://example.test/lead', 'title': 'Search lead', 'snippet': 'Found snippet'}]})])
    save(a, 6, 'save_reading_notes', artifacts=[('reading_note', {'text': 'MODEL NOTE', 'source_ranges': [ref]})])
    save(a, 7, 'analyze_material', artifacts=[('analysis', {'text': 'MODEL ANALYSIS'})])
    save(a, 8, 'python_run', artifacts=[('python_execution', {'status': 'success', 'result': {'sum': 2},
        'stdout': 'PRIVATE HUGE LOG', 'stderr': 'PRIVATE ERROR LOG', 'code': 'INTERNAL CODE', 'logs': {'stdout': '/host/path'}})])
    save(a, 9, 'create_draft', artifacts=[('draft', {'draft': {'title': 'Chosen', 'markdown': 'Final Output'}})])
    draft = AgentArtifact.query.filter_by(run_id=a.id, kind='draft').one()
    result = json.loads(a.result_json)
    result.update(candidate_id=draft.id, text=json.loads(draft.content_json)['draft'])
    a.result_json = json.dumps(result)
    db.session.commit()
    built = inputs.build(c.row)
    first, second = built['results']
    assert first['clarifications'][0]['answer'] == '2026'
    assert second['clarifications'][0]['answer'] == 'USD'
    assert first['output']['candidate_id'] == draft.id
    assert len(first['excerpts_from_user_uploaded_documents']) == 3
    external = first['external_sources_found_or_read']
    assert any(item.get('text') == 'Exact external passage' and item['evidence_type'] == 'read_passage' for item in external)
    assert any(item.get('snippet') == 'Found snippet' and item['evidence_type'] == 'found_source' for item in external)
    assert all('Uploaded' not in json.dumps(item) for item in external)
    generated = first['material_generated_during_agent_steps']
    assert all(item['independent_evidence'] is False for item in generated)
    assert 'MODEL SEARCH SUMMARY' in json.dumps(generated) and 'MODEL NOTE' in json.dumps(generated)
    assert 'MODEL ANALYSIS' in json.dumps(generated)
    assert 'UNRETURNED CACHE BODY' not in json.dumps(built)
    assert 'PRIVATE HUGE LOG' not in json.dumps(built) and 'INTERNAL CODE' not in json.dumps(built)


@pytest.mark.parametrize('problem', ['unfinished', 'other_comparison', 'missing_uploads', 'wrong_version'])
def test_build_rejects_incomplete_or_mismatched_saved_inputs(comparison, problem):
    c = comparison
    a, b = completed(c)
    if problem == 'unfinished':
        b.status = 'running'
    elif problem == 'other_comparison':
        data = json.loads(b.data_json)
        data['_comparison']['comparison_id'] = 'wf_different'
        b.data_json = json.dumps(data)
    else:
        fake_upload(c)
        data = json.loads(c.row.data_json)
        if problem == 'missing_uploads':
            data.pop('_comparison_uploads')
        else:
            data['_comparison_uploads'][0]['prepared_artifact_id'] = 'wrong-version'
        c.row.data_json = json.dumps(data)
    db.session.commit()
    with pytest.raises(ValueError):
        inputs.build(c.row)


def add_file(row, path, sequence):
    uid = str(uuid.uuid4())
    metadata = {'kind': 'derived_file', 'filename': path.name, 'storage_key': path.name,
                'file_size': path.stat().st_size, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
    step, artifacts = save(row, sequence, 'python_run', artifacts=[
        ('python_execution', {'kind': 'python_execution', 'status': 'success', 'error': False,
                              'files': [{'id': uid, **metadata}]}), ('derived_file', metadata)])
    derived = artifacts[1]
    derived.id = uid
    result = json.loads(row.result_json)
    result['output_files'].append({'file_id': uid, 'execution_id': artifacts[0].id,
                                  'filename': path.name, 'file_size': path.stat().st_size})
    result['file_verification'].append({'file_id': uid, 'sha256': metadata['sha256'], 'status': 'passed'})
    row.result_json = json.dumps(result)
    db.session.commit()
    return uid


def test_selected_generated_csv_xlsx_and_json_use_exact_bytes(comparison, tmp_path):
    from tests.test_output_readiness import workbook_bytes
    c = comparison
    a, b = completed(c)
    c.client.application.config['AGENT_PYTHON_STORAGE_DIR'] = str(tmp_path)
    files = [('comparison.csv', b'component,value\nTotal,2\n'), ('model.xlsx', workbook_bytes()),
             ('result.json', b'{"answer":2}')]
    for index, (name, body) in enumerate(files):
        p = tmp_path / name
        p.write_bytes(body)
        add_file(a, p, index)
    built = inputs.build(c.row)
    selected = built['results'][0]['generated_files']
    assert len(selected) == 3 and not built['results'][1]['generated_files']
    assert 'Total' in selected[0]['text']
    assert '1+1' in selected[1]['text'] and 'cached_value' in selected[1]['text']
    assert selected[2]['text'] == '{"answer":2}'
    assert all(item['sha256'] == hashlib.sha256((tmp_path / item['filename']).read_bytes()).hexdigest() for item in selected)
    assert all('storage_key' not in item for item in selected)
    (tmp_path / 'comparison.csv').write_bytes(b'changed')
    with pytest.raises(ValueError, match='changed'):
        inputs.build(c.row)


def test_generated_file_without_successful_saved_verification_is_rejected(comparison, tmp_path):
    c = comparison
    a, b = completed(c)
    c.client.application.config['AGENT_PYTHON_STORAGE_DIR'] = str(tmp_path)
    path = tmp_path / 'result.csv'
    path.write_text('a,b\n1,2\n')
    add_file(a, path, 0)
    result = json.loads(a.result_json)
    result['file_verification'] = []
    a.result_json = json.dumps(result)
    db.session.commit()
    with pytest.raises(ValueError, match='verification'):
        inputs.build(c.row)


def test_non_upload_and_mixed_source_material_is_retained_without_user_upload_claim(comparison):
    c = comparison
    a, b = completed(c)
    upload = fake_upload(c)
    user_ref = {'file_id': upload['file_id'], 'prepared_artifact_id': upload['prepared_artifact_id']}
    save(a, 0, 'read_sources', artifacts=[('source', {
        'text': 'Mixed returned body', 'references': [user_ref, {'artifact_id': 'generated-file'}]})])
    save(a, 1, 'read_sources', artifacts=[('source', {
        'text': 'Previous generated material', 'references': [{'artifact_id': 'generated-file'}]})])
    _, artifacts = save(a, 2, 'python_run', artifacts=[('derived_file', {'filename': 'old.csv'})])
    save(a, 3, 'read_sources', arguments={'artifact_id': artifacts[0].id}, result={
        'artifact_id': artifacts[0].id, 'text': 'Serialized generated-file metadata', 'start': 0, 'end': 39})
    db.session.commit()
    result = inputs.build(c.row)['results'][0]
    assert result['excerpts_from_user_uploaded_documents'] == []
    records = result['material_generated_during_agent_steps']
    assert any(x['origin'] == 'mixed_user_upload_and_other_material' and x['text'] == 'Mixed returned body' for x in records)
    assert any(x.get('text') == 'Previous generated material' for x in records)
    assert any(x['origin'] == 'previous_generated_file_read' for x in records)
    assert all(x['independent_evidence'] is False for x in records)


@pytest.mark.parametrize('failure', ['worker', 'ownership', 'memory'])
def test_file_extraction_does_not_swallow_worker_or_ownership_failures(comparison, tmp_path, monkeypatch, failure):
    from celery.exceptions import SoftTimeLimitExceeded
    c = comparison
    a, b = completed(c)
    c.client.application.config['AGENT_PYTHON_STORAGE_DIR'] = str(tmp_path)
    path = tmp_path / 'result.csv'
    path.write_text('a,b\n1,2\n')
    add_file(a, path, 0)
    exc = {'worker': SoftTimeLimitExceeded, 'ownership': service.WorkflowStopped, 'memory': MemoryError}[failure]
    def fail(*args):
        raise exc('Do not swallow')
    monkeypatch.setattr(inputs, '_manifest_evidence', fail)
    with pytest.raises(exc):
        inputs.build(c.row)


def test_pdf_extraction_reads_native_text_and_discloses_images_without_ocr(tmp_path, monkeypatch):
    import fitz
    from PIL import Image
    from backend.util import attachment_parser

    monkeypatch.setattr(attachment_parser, '_ocr', lambda *a: pytest.fail('Judge extraction invoked OCR'))
    image = io.BytesIO()
    Image.new('RGB', (10, 10), 'white').save(image, format='PNG')
    path = tmp_path / 'document.pdf'
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((30, 30), 'Native evidence')
        image_page = pdf.new_page()
        image_page.insert_image(fitz.Rect(0, 0, 30, 30), stream=image.getvalue())
        pdf.save(path)
    result = inputs._manifest_evidence(path, path.name)
    assert 'Native evidence' in result['text']
    assert result['extraction']['status'] == 'partial'
    assert any(gap['code'] == 'no_native_text' and gap['page'] == 2 for gap in result['extraction']['gaps'])


def test_generated_archive_expansion_is_bounded_and_unsupported_format_is_disclosed(tmp_path, monkeypatch):
    monkeypatch.setattr(inputs, 'MAX_OUTPUT_BYTES', 2048)
    path = tmp_path / 'oversize.docx'
    with ZipFile(path, 'w', compression=ZIP_DEFLATED) as archive:
        archive.writestr('word/document.xml', 'x' * 10000)
    assert path.stat().st_size < 2048
    with pytest.raises(ValueError, match='expanded'):
        inputs._manifest_evidence(path, path.name)
    other = tmp_path / 'diagram.png'
    other.write_bytes(b'not parsed')
    result = inputs._manifest_evidence(other, other.name)
    assert result['text'] is None and result['extraction']['status'] == 'unavailable'
