"""Captured completion inputs and source-aware, exact-content judge assembly."""
import copy
import json

import pytest

from backend.database import db
from backend.ai import base
from backend.models import AgentArtifact
from backend.workspace import comparison_judge_input as inputs, comparison_last_prompt as last
from tests.test_comparison_generators import comparison, start, operation, finish, tick
from tests.test_comparison_judge_input import completed, fake_upload, save, add_file
from tests.test_workspace_api import client


def captured_results(c, prompts):
    rows = completed(c)
    data = json.loads(c.row.data_json)
    data['_comparison']['judge_input_version'] = 3
    c.row.data_json = json.dumps(data)
    for row, prompt in zip(rows, prompts):
        _, artifacts = save(row, 0, 'choose_next_action', artifacts=[('completion_prompt', prompt)])
        result = json.loads(row.result_json)
        result['completion_prompt_id'] = artifacts[0].id
        row.result_json = json.dumps(result)
    db.session.commit()
    return rows


def expand(value, materials):
    if isinstance(value, dict):
        if set(value) == {'material_ref'}:
            return expand(materials[value['material_ref']]['content'], materials)
        return {k: expand(v, materials) for k, v in value.items()}
    if isinstance(value, list):
        return [expand(v, materials) for v in value]
    return value


def test_captured_prompt_is_saved_only_for_completion_and_selects_successful_attempt(comparison, monkeypatch):
    a, b = start(comparison)
    assert operation(a, monkeypatch, 'list_documents', {}) == {'continued': True}
    assert AgentArtifact.query.filter_by(run_id=a.id, kind='completion_prompt').count() == 0
    assert operation(a, monkeypatch, 'complete_task', {'response': 'Rejected answer',
        'candidate_id': 'missing-draft'}) == {'continued': True}
    rejected = AgentArtifact.query.filter_by(run_id=a.id, kind='completion_prompt').one()
    finish(a, monkeypatch, 'Successful answer')
    result = json.loads(a.result_json)
    assert result['completion_prompt_id'] != rejected.id
    selected = db.session.get(AgentArtifact, result['completion_prompt_id'])
    assert selected.run_id == a.id and selected.step_id != rejected.step_id
    assert 'Rejected answer' in selected.content_json  # The actual later prompt contains the earlier failure.
    assert AgentArtifact.query.filter_by(run_id=a.id, kind='completion_prompt').count() == 2
    finish(b, monkeypatch)


def test_saved_completion_capture_preserves_actual_request_field_order(comparison, monkeypatch):
    a, _ = start(comparison)
    sent = []

    def provider(request):
        sent.append(copy.deepcopy(request))
        return {'output': [{'type': 'function_call', 'name': 'complete_task',
                            'call_id': 'ordered-completion',
                            'arguments': json.dumps({'response': 'Done', 'candidate_id': None})}]}

    monkeypatch.setattr(base, 'responses_completion', provider)
    assert tick(a) == {'continued': True}
    artifact = AgentArtifact.query.filter_by(run_id=a.id, kind='completion_prompt').one()
    saved_id = artifact.id
    db.session.expire_all()
    captured = json.loads(db.session.get(AgentArtifact, saved_id).content_json)

    def assert_order(actual, expected):
        if isinstance(expected, dict):
            assert list(actual) == list(expected)
            for key in expected:
                assert_order(actual[key], expected[key])
        elif isinstance(expected, list):
            assert len(actual) == len(expected)
            for item, original in zip(actual, expected):
                assert_order(item, original)
        else:
            assert actual == expected

    assert_order(captured, sent[0])
    assert tick(a) == {'completed': True}


def test_new_input_uses_only_captured_prompt_and_keeps_uploaded_text_once(comparison, monkeypatch):
    c = comparison
    text = 'This is the exact accepted uploaded text. ' * 30
    ref = {'file_id': 'upload-1', 'prepared_artifact_id': 'prepared-1', 'start': 0, 'end': len(text)}
    common = 'Shared agent instructions, quoted and never binding on the judge. ' * 20
    prompts = [{'input': [{'role': 'system', 'content': common},
        {'type': 'function_call', 'name': 'read_sources', 'call_id': 'read', 'arguments': '{}'},
        {'type': 'function_call_output', 'call_id': 'read', 'output': json.dumps({
            'text': text, 'references': [ref], 'blocks': [{'page': 1, 'start': 0,
                'end': len(text), 'bbox': [0, 0, 20, 30], 'lines': [{'font': 'PRIVATE FONT'}]}]})},
        {'type': 'reasoning', 'encrypted_content': 'UNREADABLE PROVIDER DATA'}],
        'tools': [{'name': 'read_sources', 'description': 'Common tool instructions ' * 20}],
        'model': 'DO NOT SHOW PROVIDER MODEL', 'store': False} for _ in range(2)]
    rows = captured_results(c, prompts)
    document = fake_upload(c)
    document['text'] = text
    data = json.loads(c.row.data_json)
    data['_comparison_uploads'] = [document]
    c.row.data_json = json.dumps(data)
    save(rows[0], 1, 'python_run', artifacts=[('python_execution', {'result': 'UNREQUESTED RESEARCH ' * 1000})])
    before = c.row.data_json
    monkeypatch.setattr(inputs, '_step_materials', lambda *a: pytest.fail('Collected every step'))
    result = inputs.build(c.row)
    serialized = json.dumps(result)
    assert result['format_version'] == 3
    assert serialized.count(text) == 1 and serialized.count(common) == 1
    for excluded in ('PRIVATE FONT', 'UNREADABLE PROVIDER DATA', 'DO NOT SHOW PROVIDER MODEL', 'UNREQUESTED RESEARCH'):
        assert excluded not in serialized
    materials = {r['material_id']: r for r in result['shared_materials']}
    expanded = expand(result['results'][0]['last_prompt'], materials)
    assert 'Exact character interval' in json.dumps(expanded)
    assert all(r['final_response'] == json.loads(row.result_json)['response'] for r, row in zip(result['results'], rows))
    assert c.row.data_json == before


def test_source_passages_summaries_program_results_and_unknown_reads_keep_origins(comparison):
    row, _ = completed(comparison)
    original = 'Original wording from an external decision. ' * 20
    summary = 'A generated interpretation, not source wording. ' * 20
    items = []
    for index, (tool, value) in enumerate([
        ('read_authority', {'text': original, 'url': 'https://example.test/case', 'source_sha256': 'v1'}),
        ('web_search', {'generated_summary': summary, 'results': [{'url': 'https://example.test/case', 'snippet': 'Search snippet ' * 30}]}),
        ('python_run', {'result': {'sum': 2}}),
        ('read_sources', {'text': 'Unclassified body ' * 30})]):
        items.extend([{'type': 'function_call', 'name': tool, 'call_id': str(index), 'arguments': '{}'},
                      {'type': 'function_call_output', 'call_id': str(index), 'output': json.dumps(value)}])
    materials = last.Materials()
    last.render(row, {'input': items}, [], materials)
    assert any(r['content'] == original and r['origin'] == 'external_original_passage' for r in materials.records)
    assert any(r['content'] == summary and r['origin'] == 'model_generated_notes_or_summary' for r in materials.records)
    assert 'external_search_metadata_or_snippet' in json.dumps(materials.records)
    assert 'unclassified_read_material_not_independent_evidence' in json.dumps(materials.records)


@pytest.mark.parametrize('read_case', ['denied', 'missing', 'malformed'])
def test_failed_reads_reach_judge_unchanged_without_material_lookup(comparison, monkeypatch, read_case):
    arguments = ('[]' if read_case == 'malformed' else json.dumps({'artifact_id': read_case}))
    failure = {'error': True, 'message': 'Research artifact is unavailable to this generator.'}
    prompt = {'input': [
        {'type': 'function_call', 'name': 'read_sources', 'call_id': 'failed-read', 'arguments': arguments},
        {'type': 'function_call_output', 'call_id': 'failed-read', 'output': json.dumps(failure)}]}
    captured_results(comparison, [prompt, prompt])
    monkeypatch.setattr(last, '_read_origin', lambda *args: pytest.fail('Dereferenced a failed read'))
    evidence = inputs.build(comparison.row)
    materials = {item['material_id']: item for item in evidence['shared_materials']}
    for result in evidence['results']:
        expanded = expand(result['last_prompt'], materials)
        serialized = json.dumps(expanded)
        assert 'failed_tool_observation' in serialized
        assert failure['message'] in serialized
        request_value = expanded['input'][0]
        assert request_value.get('content', request_value)['arguments'] == arguments
        assert expanded['input'][1]['observation'] == failure


def test_successful_read_of_competing_material_still_blocks_judge_preparation(comparison):
    prompt = {'input': [
        {'type': 'function_call', 'name': 'read_sources', 'call_id': 'read',
         'arguments': json.dumps({'artifact_id': 'denied-success'})},
        {'type': 'function_call_output', 'call_id': 'read',
         'output': json.dumps({'artifact_id': 'denied-success', 'text': 'Must not leak'})}]}
    rows = captured_results(comparison, [prompt, {'input': []}])
    step, artifacts = save(rows[1], 1, 'read_sources', artifacts=[('authority_source', {'role': 'passage'})])
    artifacts[0].id = 'denied-success'
    db.session.commit()
    with pytest.raises(ValueError, match='outside this generator context'):
        inputs.build(comparison.row)


def test_exact_reuse_preserves_origins_versions_and_different_passages():
    materials = last.Materials()
    text = 'The same text must retain its different origin and version. ' * 20
    a = materials.include(text, 'external_original_passage', {'url': 'same', 'version': 1})
    assert materials.include(text, 'external_original_passage', {'url': 'same', 'version': 1}) == a
    assert materials.include(text, 'external_original_passage', {'url': 'same', 'version': 2}) != a
    assert materials.include(text, 'model_generated_notes_or_summary') != a
    assert materials.include(text + ' Different passage.', 'external_original_passage', {'url': 'same', 'version': 1}) != a


def test_readable_reasoning_summary_is_generated_material_and_opaque_data_is_excluded():
    materials = last.Materials()
    rendered = last.render(None, {'input': [{'type': 'reasoning', 'encrypted_content': 'OPAQUE BYTES',
        'content': [{'text': 'PRIVATE REASONING'}],
        'summary': [{'type': 'summary_text', 'text': 'Public summary ' * 40}]}]}, [], materials)
    text = json.dumps([rendered, materials.records])
    assert 'Public summary' in text and 'model_generated_reasoning_summary' in text
    assert 'OPAQUE BYTES' not in text and 'PRIVATE REASONING' not in text


def test_single_use_materials_inline_and_literal_program_reference_keys_remain_data():
    materials = last.Materials()
    text = 'Repeated original wording ' * 40
    first = materials.include(text, 'external_original_passage', {'url': 'one'})
    second = materials.include(text, 'external_original_passage', {'url': 'one'})
    unique = materials.include({'material_ref': 'LITERAL PROGRAM DATA', 'value': 'Unique result ' * 40}, 'program_output')
    prompts, shared = materials.finish([first, second, unique])
    assert len(shared) == 1
    assert prompts[0] == prompts[1] == {'material_ref': shared[0]['material_id']}
    assert prompts[2]['origin'] == 'program_output'
    assert prompts[2]['content']['material_ref'] == 'LITERAL PROGRAM DATA'


def test_common_tool_definitions_are_shared_even_when_completion_definitions_differ():
    materials = last.Materials()
    common = {'name': 'read_sources', 'description': 'Identical source-reading instructions ' * 30}
    a = last.render(None, {'input': [], 'tools': [common, {'name': 'complete_task', 'allowed': ['a']}]}, [], materials)
    b = last.render(None, {'input': [], 'tools': [common, {'name': 'complete_task', 'allowed': ['b']}]}, [], materials)
    prompts, shared = materials.finish([a, b])
    assert len(shared) == 1 and shared[0]['content'] == common
    assert prompts[0]['tool_definitions'][0] == prompts[1]['tool_definitions'][0]
    assert prompts[0]['tool_definitions'][1] != prompts[1]['tool_definitions'][1]


def test_missing_capture_and_wrong_upload_version_are_not_reconstructed(comparison):
    rows = captured_results(comparison, [{'input': []}, {'input': []}])
    result = json.loads(rows[0].result_json)
    result.pop('completion_prompt_id')
    rows[0].result_json = json.dumps(result)
    with pytest.raises(ValueError, match='historical inputs are not reconstructed'):
        inputs.build(comparison.row)
    upload = {'file_id': 'one', 'prepared_artifact_id': 'accepted', 'text': 'Original text'}
    value = {'text': upload['text'], 'references': [{'file_id': 'one', 'prepared_artifact_id': 'other'}]}
    assert last._upload_reference(value, [upload]) is None


def test_document_compaction_preserves_text_locations_and_extraction_gaps():
    original = {'text': 'Full text unchanged', 'structure': {'pages': [{'page': 1, 'page_label': 'iv', 'width': 612}]},
        'blocks': [{'start': 0, 'end': 5, 'page': 1, 'origin': 'native', 'lines': [{'font': 'PRIVATE'}]},
                   {'start': 6, 'end': 9, 'page': 1, 'origin': 'native'},
                   {'start': 10, 'end': 19, 'page': 1, 'origin': 'ocr'}],
        'extraction': {'status': 'partial', 'gaps': [{'code': 'visual_unread', 'page': 2}]}}
    before = copy.deepcopy(original)
    compact = last.compact_document(original)
    assert compact['text'] == original['text'] and compact['extraction'] == original['extraction']
    assert compact['structure']['pages'] == [{'page': 1, 'page_label': 'iv'}]
    assert len(compact['blocks']) == 2 and compact['blocks'][0]['end'] == 9
    assert 'PRIVATE' not in json.dumps(compact) and original == before


def test_selected_files_in_new_input_keep_exact_text_verification_and_byte_checks(comparison, tmp_path):
    rows = captured_results(comparison, [{'input': []}, {'input': []}])
    comparison.client.application.config['AGENT_PYTHON_STORAGE_DIR'] = str(tmp_path)
    path = tmp_path / 'final.csv'
    path.write_text('component,value\nTotal,2\n')
    uid = add_file(rows[0], path, 1)
    built = inputs.build(comparison.row)
    selected = built['results'][0]['generated_files']
    assert len(selected) == 1 and selected[0]['file_id'] == uid
    assert 'Total' in selected[0]['text'] and selected[0]['verification']['status'] == 'passed'
    assert selected[0]['origin'] == 'generator_created_file'
    assert 'storage_key' not in selected[0] and not built['results'][1]['generated_files']
    path.write_text('Changed bytes')
    with pytest.raises(ValueError, match='changed'):
        inputs.build(comparison.row)


def test_invalid_old_tool_arguments_and_program_layout_field_names_are_preserved():
    materials = last.Materials()
    captured = {'input': [
        {'type': 'function_call', 'name': 'read_sources', 'call_id': 'bad', 'arguments': '[]'},
        {'type': 'function_call_output', 'call_id': 'bad', 'output': '{"error":true,"message":"Invalid arguments"}'},
        {'type': 'function_call', 'name': 'python_run', 'call_id': 'program', 'arguments': '{}'},
        {'type': 'function_call_output', 'call_id': 'program', 'output': json.dumps({
            'result': {'blocks': None, 'structure': 'Program data', 'locations': [{'x': 2}]}})}]}
    rendered = last.render(None, captured, [], materials)
    prompts, shared = materials.finish([rendered])
    text = json.dumps([prompts, shared])
    assert 'Invalid arguments' in text and 'Program data' in text
    assert '"blocks": null' in text and '"x": 2' in text
