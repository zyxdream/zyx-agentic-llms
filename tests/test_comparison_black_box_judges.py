"""Black-box deliverable judge evidence, prompt, and response-only fallback tests."""
import json
from types import SimpleNamespace

import pytest

from backend.ai import comparison_judge
from backend.ai.token_budget import ContextBudgetExceeded
from backend.database import db
from backend.models import AgentArtifact, WorkspaceRun
from backend.workspace import (chatgpt_browser, comparison_judge_input as inputs,
                               comparison_judges, comparisons, external_generators,
                               external_inputs, routes, state as workspace_state)
from tests.test_attachment_structure import word_file
from tests.test_comparison_generators import finish, give_draft
from tests.test_comparison_judge_input import add_file
from tests.test_comparison_judges import fake_provider
from tests.test_workspace_api import client, new_chat


@pytest.fixture
def black_box(client, monkeypatch, tmp_path):
    for name in ('OPENAI_API_KEY', 'DEEPSEEK_API_KEY', 'ZYX_SUBQ_KEY'):
        monkeypatch.setenv(name, 'offline-placeholder')
    client.application.config['AGENT_PYTHON_STORAGE_DIR'] = str(tmp_path / 'storage')
    monkeypatch.setattr(comparisons.start, 'apply_async', lambda **kwargs: None)
    monkeypatch.setattr(external_generators.advance, 'apply_async', lambda **kwargs: None)
    monkeypatch.setattr(comparison_judges.advance, 'apply_async', lambda **kwargs: None)
    monkeypatch.setattr(workspace_state, '_enqueue_brief_update', lambda *a, **k: None)
    chat = new_chat(client)
    data = {'query': 'Draft the comparison memo.', 'generator_models': ['openai-sol', 'chatgpt-web'],
            'judge_models': ['openai-sol'], 'run_id': 'wf_black_box'}
    url = '/api/workspace/conversations/' + chat['id']
    response = client.post(url + '/comparisons', json=data)
    assert response.status_code == 202, response.json
    row = db.session.get(WorkspaceRun, response.json['run_id'])
    return SimpleNamespace(client=client, row=row, chat=chat, url=url, data=data,
                           tmp_path=tmp_path)


def start(c):
    c.row = db.session.get(WorkspaceRun, c.row.id)
    comparisons.start.push_request(id=c.row.expected_task_id)
    try:
        assert comparisons.start.run(c.row.id) == {'started': True}
    finally:
        comparisons.start.pop_request()
    db.session.expire_all()
    c.row = db.session.get(WorkspaceRun, c.row.id)
    return comparisons.generators(c.row)


def external_advance(generator, monkeypatch, *, response='ChatGPT answer', draft=None,
                     files=(), url='https://chatgpt.com/c/black-box'):
    def run_turn(**kwargs):
        from pathlib import Path
        download = Path(kwargs['download_dir'])
        download.mkdir(parents=True, exist_ok=True)
        generated = []
        for filename, content in files:
            path = download / filename
            path.write_bytes(content)
            generated.append({'filename': filename, 'path': str(path), 'file_size': len(content),
                              'sha256': __import__('hashlib').sha256(content).hexdigest(),
                              'extraction': {'status': 'ready', 'gaps': []}})
        return chatgpt_browser.TurnResult(response=response, output_draft=draft,
            generated_files=generated, chatgpt_conversation_url=url)
    monkeypatch.setattr(chatgpt_browser, 'run_turn', run_turn)
    db.session.expire_all()
    generator = db.session.get(WorkspaceRun, generator.id)
    external_generators.advance.push_request(id=generator.expected_task_id)
    try:
        value = external_generators.advance.run(generator.id)
    finally:
        external_generators.advance.pop_request()
    db.session.expire_all()
    assert value == {'completed': True}, value
    return db.session.get(WorkspaceRun, generator.id)


def advance_judge(judge):
    comparison_judges.advance.push_request(id=judge.expected_task_id)
    try:
        comparison_judges.advance.run(judge.id)
    finally:
        comparison_judges.advance.pop_request()
    db.session.expire_all()


def drain(judge, limit=20):
    for _ in range(limit):
        db.session.refresh(judge)
        if judge.status in ('completed', 'failed', 'cancelled'):
            return
        assert judge.expected_task_id
        advance_judge(judge)
    pytest.fail('Judge did not terminate')


def finished_black_box(c, monkeypatch):
    a, b = start(c)
    finish(a, monkeypatch, 'A final response')
    give_draft(a, '# A delivered draft')
    b = external_advance(b, monkeypatch, response='ChatGPT final response',
        draft={'format_version': 2, 'source_format': 'markdown', 'title': 'ChatGPT Canvas',
               'markdown': '# ChatGPT delivered draft'},
        files=[('report.md', b'# ChatGPT file\n\nFile body.')])
    db.session.expire_all()
    c.row = db.session.get(WorkspaceRun, c.row.id)
    assert c.row.status == 'running' and c.row.phase == 'judging'
    return a, b


def test_black_box_evidence_is_symmetric_and_omits_internal_material(black_box, monkeypatch):
    c = black_box
    a, b = finished_black_box(c, monkeypatch)
    # Completion prompt capture is disabled for v4 generator A.
    assert AgentArtifact.query.filter_by(run_id=a.id, kind='completion_prompt').count() == 0
    data = json.loads(c.row.data_json)
    data['_comparison_start']['turns'] = [
        {'id': 'prior-1', 'turn': ['Earlier user request', 'Earlier assistant answer'],
         'meta': {'run_id': 'wf_earlier'}}]
    entry = {'file_id': 'upload-1', 'artifact_id': 'prepared-1', 'source_hash': 'source-hash'}
    upload = {'origin': 'user_uploaded_document', 'file_id': entry['file_id'],
              'prepared_artifact_id': entry['artifact_id'], 'source_hash': entry['source_hash'],
              'text': 'Original user source text.'}
    data['document_snapshot']['files'] = [entry]
    data['_comparison_uploads'] = [upload]
    c.row.data_json = json.dumps(data)
    db.session.commit()
    evidence = inputs.build(c.row)
    assert evidence['format_version'] == 4
    assert evidence['user_request'] == c.data['query']
    assert evidence['prior_user_turns'] == [{'turn_id': 'prior-1', 'user': 'Earlier user request'}]
    assert evidence['user_uploaded_documents'][0]['text'] == 'Original user source text.'
    assert [item['generator_run_id'] for item in evidence['results']] == [a.id, b.id]
    first, second = evidence['results']
    assert set(first) == {'generator_run_id', 'final_response', 'output', 'generated_files'}
    assert set(second) == {'generator_run_id', 'final_response', 'output', 'generated_files'}
    assert first['final_response'] == 'A final response'
    assert second['final_response'] == 'ChatGPT final response'
    assert first['output']['markdown'] == '# A delivered draft'
    assert second['output']['markdown'] == '# ChatGPT delivered draft'
    assert second['output']['title'] == 'ChatGPT Canvas'
    assert 'revision_id' not in first['output'] and 'candidate_id' not in first['output']
    assert first['generated_files'] == []
    assert second['generated_files'][0]['filename'] == 'report.md'
    assert second['generated_files'][0]['file_size'] == len(b'# ChatGPT file\n\nFile body.')
    assert 'File body.' in second['generated_files'][0]['text']
    serialized = json.dumps(evidence)
    for omitted in ('last_prompt', 'shared_materials', 'clarifications',
                    'excerpts_from_user_uploaded_documents', 'external_sources_found_or_read',
                    'material_generated_during_agent_steps', 'Earlier assistant answer'):
        assert omitted not in serialized
    assert 'completion_prompt' not in serialized


def test_black_box_generated_file_artifact_integrity_is_checked(black_box, monkeypatch):
    c = black_box
    _, b = finished_black_box(c, monkeypatch)
    artifact = AgentArtifact.query.filter_by(run_id=b.id, kind='external_file').one()
    metadata = json.loads(artifact.content_json)
    path = c.tmp_path / 'storage' / metadata['storage_key']
    path.write_bytes(b'changed bytes')
    data = json.loads(c.row.data_json)
    data['_comparison_start']['turns'] = []
    c.row.data_json = json.dumps(data)
    db.session.commit()
    with pytest.raises(ValueError, match='unavailable or changed'):
        inputs.build(c.row)


def test_judge_receives_links_in_both_deliverable_packages(black_box, monkeypatch):
    c = black_box
    a, b = start(c)
    finish(a, monkeypatch, '[A response](https://a.example/response)')
    give_draft(a, '[A Output](https://a.example/output)')

    def docx(side):
        body = '''<w:p><w:r><w:t>See </w:t></w:r>
          <w:hyperlink r:id="rId1"><w:r><w:t xml:space="preserve">Court </w:t></w:r>
          <w:r><w:rPr><w:b/></w:rPr><w:t>opinion</w:t></w:r></w:hyperlink>
          <w:hyperlink r:id="rId1"><w:r><w:t>Separate link</w:t></w:r></w:hyperlink>
          <w:r><w:t> or </w:t></w:r>
          <w:hyperlink r:id="rId2"><w:r><w:t>Court opinion</w:t></w:r></w:hyperlink>
          <w:hyperlink r:id="rId3"><w:r><w:t>Invalid URL</w:t></w:r></w:hyperlink>
          <w:hyperlink r:id="rId4"><w:r><w:t>Wrong relationship type</w:t></w:r></w:hyperlink>
          <w:hyperlink r:id="rId5"><w:r><w:t>Non-web link</w:t></w:r></w:hyperlink></w:p>'''
        relationships = f'''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
          <Relationship Id="rId1" TargetMode="External" Type="hyperlink" Target="https://{side}.example/a%20b?x=1&amp;y=2#page"/>
          <Relationship Id="rId2" TargetMode="External" Type="hyperlink" Target="http://{side}.example/other"/>
          <Relationship Id="rId3" TargetMode="External" Type="hyperlink" Target="https://bad.example:oops"/>
          <Relationship Id="rId4" TargetMode="External" Type="image" Target="https://bad.example/image"/>
          <Relationship Id="rId5" TargetMode="External" Type="hyperlink" Target="file:///private/document"/>
          <Relationship Id="rId6" TargetMode="External" Type="hyperlink" Target="https://bad.example/unused"/>
          </Relationships>'''
        return word_file(c.tmp_path, body, extras={'word/_rels/document.xml.rels': relationships}).read_bytes()

    storage = c.tmp_path / 'storage'
    storage.mkdir(exist_ok=True)
    (storage / 'a.docx').write_bytes(docx('a'))
    (storage / 'a.md').write_text('[A file](https://a.example/file)')
    add_file(a, storage / 'a.docx', 100)
    add_file(a, storage / 'a.md', 101)
    external_advance(b, monkeypatch, response='[B response](https://b.example/response)',
        draft={'format_version': 2, 'source_format': 'markdown', 'title': 'Canvas',
               'markdown': '[B Output](https://b.example/output)'},
        files=[('b.docx', docx('b')), ('b.md', b'[B file](https://b.example/file)')])

    requests = []

    def invoke(prepared, selection):
        requests.append(prepared['prompt']['input'][1]['content'])
        return {'choice': 'A', 'difference_tier': 'moderately_different',
                'explanation': 'Compared both deliverables.', 'remaining_issues': []}

    monkeypatch.setattr(comparison_judge, 'invoke', invoke)
    (judge,) = comparison_judges.judges(c.row)
    drain(judge)
    assert judge.status == 'completed'
    (prompt,) = requests
    _, *candidates = prompt.split('\n\nCANDIDATE ')
    assert len(candidates) == 2
    for side, candidate in zip(('a', 'b'), candidates):
        payload = json.loads(candidate.split('\n', 1)[1])
        assert payload['FINAL RESPONSE — evaluated deliverable'] == f'[{side.upper()} response](https://{side}.example/response)'
        assert payload['OUTPUT DOCUMENT — evaluated deliverable']['markdown'] == f'[{side.upper()} Output](https://{side}.example/output)'
        docx_file, markdown_file = payload['GENERATED FILES — evaluated deliverables and recorded checks']
        first_url = f'https://{side}.example/a%20b?x=1&y=2#page'
        assert docx_file['hyperlinks'] == [
            {'text': 'Court opinion', 'url': first_url},
            {'text': 'Separate link', 'url': first_url},
            {'text': 'Court opinion', 'url': f'http://{side}.example/other'},
        ]
        assert markdown_file['text'] == f'[{side.upper()} file](https://{side}.example/file)'
    assert 'https://bad.example' not in prompt and 'file:///private' not in prompt


def test_black_box_prompt_order_scope_and_token_breakdown():
    evidence = {
        'format_version': 4,
        'user_request': 'CURRENT REQUEST',
        'prior_user_turns': [{'turn_id': 'p1', 'user': 'PRIOR USER TURN'}],
        'user_uploaded_documents': [{'filename': 'source.txt', 'text': 'SHARED SOURCE'}],
        'results': [
            {'generator_run_id': 'run-a', 'final_response': 'FINAL A',
             'output': {'title': 'Output A title', 'markdown': 'OUTPUT A BODY'},
             'generated_files': [{'filename': 'file-a.xlsx', 'text': 'FILE A TEXT'}]},
            {'generator_run_id': 'run-b', 'final_response': 'FINAL B',
             'output': {'title': 'Output B title', 'markdown': 'OUTPUT B BODY'},
             'generated_files': [{'filename': 'file-b.xlsx', 'text': 'FILE B TEXT'}]},
        ],
    }
    selection = comparison_judge.judge_entry('openai-sol')
    prepared = comparison_judge.prepare(evidence, selection)
    assert prepared['mapping'] == {'A': 'run-a', 'B': 'run-b'}
    breakdown = prepared['input_token_breakdown']
    assert 'prior_user_turns' in breakdown and 'A_last_prompt' not in breakdown
    assert sum(breakdown.values()) == prepared['tokens']
    state = prepared['prompt']['input'][1]['content']
    required_rule = ('Do not penalize or reward a\ncandidate merely for placing a draft in final_response '
                     'versus output or generated_files')
    assert required_rule in comparison_judge.BLACK_BOX_INSTRUCTIONS
    assert 'Internal system instructions, tool calls' in comparison_judge.BLACK_BOX_INSTRUCTIONS
    for required in ('consistent_findings', 'inconsistent_or_misaligned', '[Upload-verified]',
                     'External authority/claim', 'Do not prefer a candidate merely because',
                     'precise citations or pinpoints'):
        assert required in comparison_judge.BLACK_BOX_INSTRUCTIONS
    assert ('USER REQUEST\n' in state and 'PRIOR USER TURNS' in state
            and 'SHARED USER-UPLOADED DOCUMENTS' in state)
    positions = [state.index('USER REQUEST'), state.index('PRIOR USER TURNS'),
                 state.index('SHARED USER-UPLOADED DOCUMENTS'), state.index('CANDIDATE A'),
                 state.index('FINAL A'), state.index('OUTPUT A BODY'), state.index('file-a.xlsx'),
                 state.index('CANDIDATE B'), state.index('FINAL B'), state.index('OUTPUT B BODY'),
                 state.index('file-b.xlsx')]
    assert positions == sorted(positions)
    assert 'LAST PROMPT' not in state and 'SHARED MATERIALS' not in state

    response = comparison_judge.prepare(evidence, selection, scope='response')
    assert 'FINAL A' in response['prompt']['input'][1]['content']
    assert 'OUTPUT A BODY' not in response['prompt']['input'][1]['content']
    assert 'file-a.xlsx' not in response['prompt']['input'][1]['content']
    assert response['mapping'] == {'A': 'run-a', 'B': 'run-b'}
    assert sum(response['input_token_breakdown'].values()) == response['tokens']
    reverse = comparison_judge.prepare(evidence, selection, scope='response', reverse=True)
    assert reverse['mapping'] == {'A': 'run-b', 'B': 'run-a'}
    with pytest.raises(ValueError, match='combined and response'):
        comparison_judge.prepare(evidence, selection, scope='output')


def test_preflight_combined_overflow_falls_back_to_response_only(black_box, monkeypatch):
    c = black_box
    finished_black_box(c, monkeypatch)
    judge = comparison_judges.judges(c.row)[0]
    provider = fake_provider(monkeypatch, size=lambda scope, reverse: 2000 if scope == 'combined' else 100)
    drain(judge)
    assert judge.status == 'completed'
    assert [(entry['scope'], entry['reverse']) for entry in provider.invoked] == [('response', False)]
    assert not any(entry['scope'] == 'output' for entry in provider.prepared)
    view = comparison_judges.status(judge)
    assert view['successful'] is True and view['compared_scope'] == 'response'
    fallback = view['fallback']
    assert fallback['used'] is True and fallback['compared_scope'] == 'response'
    assert fallback['reason'] == 'combined_deliverable_exceeds_judge_limit'
    omitted = {entry['label']: entry for entry in fallback['omitted']}
    assert omitted['A']['output_omitted'] is True and omitted['A']['output_title'] == 'Chosen'
    assert omitted['B']['output_omitted'] is True and omitted['B']['output_title'] == 'ChatGPT Canvas'
    assert omitted['B']['generated_files_omitted'] == ['report.md']
    calls = {call['call_id']: call for call in view['calls']}
    assert calls['combined-original']['state'] == 'superseded'
    assert calls['response-original']['fallback'] == fallback
    assert json.loads(judge.result_json)['fallback'] == fallback
    api_judge = next(item for item in c.client.get('/api/workspace/comparisons/' + c.row.id).json['judges']
                     if item['run_id'] == judge.id)
    assert api_judge['fallback'] == fallback and api_judge['compared_scope'] == 'response'


def test_provider_context_overflow_falls_back_to_response_only(black_box, monkeypatch):
    c = black_box
    finished_black_box(c, monkeypatch)
    judge = comparison_judges.judges(c.row)[0]
    seen = []
    def fail_combined(record):
        seen.append((record['scope'], record['reverse']))
        if record['scope'] == 'combined':
            raise ContextBudgetExceeded('context overflow', tokens=1200, budget=1000)
    provider = fake_provider(monkeypatch, failure=fail_combined)
    drain(judge)
    assert judge.status == 'completed'
    assert seen == [('combined', False), ('response', False)]
    assert [entry['scope'] for entry in provider.prepared] == ['combined', 'response']
    view = comparison_judges.status(judge)
    assert view['fallback']['compared_scope'] == 'response'
    assert view['fallback']['omitted'][1]['generated_files_omitted'] == ['report.md']


def test_response_fallback_overflow_fails_without_output_split_and_retry_resumes(black_box, monkeypatch):
    c = black_box
    finished_black_box(c, monkeypatch)
    judge = comparison_judges.judges(c.row)[0]
    sizes = {'value': 2000}
    provider = fake_provider(monkeypatch, size=lambda scope, reverse: sizes['value'])
    advance_judge(judge)
    db.session.refresh(judge)
    assert judge.status == 'failed'
    view = comparison_judges.status(judge)
    assert view['fallback']['compared_scope'] == 'response'
    assert not any(call['scope'] == 'output' for call in view['calls'])
    assert {'combined-original', 'response-original'} <= {call['call_id'] for call in view['calls']}
    failed = next(call for call in view['calls'] if call['call_id'] == 'response-original')
    assert failed['state'] in ('failed', 'queued')
    assert failed['error'] == 'This comparison exceeds the judge input limit.'
    assert failed['tokens'] == 2000 and failed['budget'] == 1000
    assert db.session.get(WorkspaceRun, c.row.id).status == 'failed'

    sizes['value'] = 100
    comparison_judges.retry(judge)
    db.session.expire_all()
    judge = db.session.get(WorkspaceRun, judge.id)
    drain(judge)
    assert judge.status == 'completed'
    assert all(entry['scope'] != 'output' for entry in provider.invoked)


def test_fallback_reverse_call_preserves_omitted_metadata(black_box, monkeypatch):
    c = black_box
    finished_black_box(c, monkeypatch)
    judge = comparison_judges.judges(c.row)[0]
    provider = fake_provider(monkeypatch,
        size=lambda scope, reverse: 2000 if scope == 'combined' else 100, close=True)
    drain(judge)
    assert judge.status == 'completed'
    assert [(entry['scope'], entry['reverse']) for entry in provider.invoked] == [
        ('response', False), ('response', True)]
    view = comparison_judges.status(judge)
    assert len(view['calls']) == 3
    for call in view['calls']:
        if call['scope'] == 'response':
            assert call['fallback'] == view['fallback']
    assert not any(call['scope'] == 'output' for call in view['calls'])
