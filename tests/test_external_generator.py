"""Parallel internal-agent and ChatGPT (Web) comparison lifecycle tests."""
import hashlib
import json
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.database import db
from backend.models import (AgentArtifact, AgentStep, ConversationTurn, ExternalAgentSession,
                            WorkspaceRun)
from backend.util.workspace_service import WorkflowStopped
from backend.workspace import (chatgpt_browser, comparison_judges, comparisons, external_generators, external_inputs,
                               state as workspace_state)
from tests.test_comparison_generators import finish, give_draft
from tests.test_workspace_api import client, new_chat


@pytest.fixture
def external_comparison(client, monkeypatch):
    for name in ('OPENAI_API_KEY', 'DEEPSEEK_API_KEY', 'ZYX_SUBQ_KEY'):
        monkeypatch.setenv(name, 'offline-placeholder')
    monkeypatch.setattr(comparisons.start, 'apply_async', lambda **kwargs: None)
    monkeypatch.setattr(external_generators.advance, 'apply_async', lambda **kwargs: None)
    monkeypatch.setattr(workspace_state, '_enqueue_brief_update', lambda *a, **k: None)
    chat = new_chat(client)
    data = {'query': 'Write a comparison memo.', 'generator_models': ['openai-sol', 'chatgpt-web'],
            'run_id': 'wf_chatgpt_cmp'}
    url = '/api/workspace/conversations/' + chat['id']
    response = client.post(url + '/comparisons', json=data)
    assert response.status_code == 202, response.json
    row = db.session.get(WorkspaceRun, response.json['run_id'])
    return SimpleNamespace(client=client, row=row, chat=chat, url=url, data=data)


def start(c):
    c.row = db.session.get(WorkspaceRun, c.row.id)
    comparisons.start.push_request(id=c.row.expected_task_id)
    try:
        outcome = comparisons.start.run(c.row.id)
    finally:
        comparisons.start.pop_request()
    db.session.expire_all()
    assert outcome == {'started': True}, outcome
    c.row = db.session.get(WorkspaceRun, c.row.id)
    return comparisons.generators(c.row)


def advance_external(generator):
    db.session.expire_all()
    generator = db.session.get(WorkspaceRun, generator.id)
    external_generators.advance.push_request(id=generator.expected_task_id)
    try:
        outcome = external_generators.advance.run(generator.id)
    finally:
        external_generators.advance.pop_request()
    db.session.expire_all()
    return outcome


def fake_turn(monkeypatch, *, response='ChatGPT answer', draft=None,
              files=(), url='https://chatgpt.com/c/gpt-conversation', error=None,
              calls=None, on_turn=None):
    def run_turn(**kwargs):
        if calls is not None:
            calls.append(kwargs)
        if on_turn is not None:
            on_turn(**kwargs)
        if error is not None:
            raise error
        download_dir = Path(kwargs['download_dir'])
        download_dir.mkdir(parents=True, exist_ok=True)
        generated = []
        for filename, content in files:
            path = download_dir / filename
            path.write_bytes(content)
            generated.append({
                'filename': filename, 'path': str(path), 'file_size': len(content),
                'sha256': hashlib.sha256(content).hexdigest(),
                'source_format': 'markdown' if filename.endswith('.md') else 'text',
                'text': content.decode('utf-8'), 'extraction': {'status': 'ready', 'gaps': []},
            })
        return chatgpt_browser.TurnResult(
            response=response, output_draft=draft, generated_files=generated,
            chatgpt_conversation_url=url)
    monkeypatch.setattr(chatgpt_browser, 'run_turn', run_turn)


def test_external_selection_catalog_parallel_start_and_status(client, external_comparison):
    models = client.get('/api/workspace/models').json
    assert models['external_generators'] == [{
        'key': 'chatgpt-web', 'label': 'ChatGPT (Web)', 'provider': 'chatgpt-web',
        'model': 'gpt-6.2-sol', 'effort': 'medium', 'available': True}]
    c = external_comparison
    details = comparisons.details(c.row)
    assert details['models'] == ['openai-sol', 'chatgpt-web']
    assert details['external_generator'] == 'chatgpt-web'
    a, b = start(c)
    assert a.status == b.status == 'running'
    assert a.phase == 'agent' and b.phase == 'external'
    assert a.payload_json and b.payload_json is None
    assert json.loads(a.data_json)['model_settings']['roles']['controller']['model'] == 'gpt-6.2-sol'
    internal = json.loads(a.data_json)['model_selection']
    external_selection = json.loads(b.data_json)['model_selection']
    assert {key: internal[key] for key in ('model', 'effort')} == {
        key: external_selection[key] for key in ('model', 'effort')}
    assert 'model_settings' not in json.loads(b.data_json)
    assert json.loads(b.data_json)['model_selection']['label'] == 'ChatGPT (Web)'
    assert external_generators.is_external_generator(b) and not external_generators.is_external_generator(a)
    view = comparisons.status(c.row)
    external = view['generators'][1]
    assert external['model']['key'] == 'chatgpt-web' and external['status'] == 'running'
    assert external['ready'] is False and external['value'] is None
    assert 'ChatGPT (Web)' in external['info']['status'] or external['info']['agent']['steps'] == []


@pytest.mark.parametrize('models', [
    ['chatgpt-web', 'openai-sol'], ['chatgpt-web', 'chatgpt-web'],
    ['openai-sol', 'chatgpt-web', 'deepseek-flash'],
])
def test_external_generator_must_be_result_b(external_comparison, models):
    c = external_comparison
    before = WorkspaceRun.query.count()
    response = c.client.post(c.url + '/comparisons', json={
        **c.data, 'run_id': 'wf_bad_external', 'generator_models': models})
    assert response.status_code == 400
    assert WorkspaceRun.query.count() == before


def test_auto_adoption_publishes_a_and_preserves_chatgpt_result_and_turn_two(
        external_comparison, monkeypatch, tmp_path):
    c = external_comparison
    c.client.application.config['AGENT_PYTHON_STORAGE_DIR'] = str(tmp_path / 'storage')
    a, b = start(c)
    finish(a, monkeypatch, 'A answer')
    give_draft(a, '# A chosen draft')
    draft = {'format_version': 2, 'source_format': 'markdown', 'title': 'ChatGPT draft',
             'markdown': '# ChatGPT draft'}
    calls = []
    fake_turn(monkeypatch, response='ChatGPT answer', draft=draft,
              files=[('report.md', b'# Report\n\nBody.')], calls=calls)
    stage_calls = []
    @contextmanager
    def stage(row, *, already_uploaded_file_ids=(), root_dir=None):
        stage_calls.append(list(already_uploaded_file_ids))
        yield {'query': json.loads(row.data_json)['query'], 'files': [{
            'file_id': 'doc-1', 'filename': 'Contract.pdf', 'staged_path': '/staged/Contract.pdf',
            'file_size': 4, 'source_hash': 'a' * 64, 'prepared_artifact_id': 'prep-1'}],
            'staging_dir': str(root_dir)}
    monkeypatch.setattr(external_inputs, 'stage_turn_inputs', stage)
    before = c.client.get(c.url).json
    assert advance_external(b) == {'completed': True}
    assert calls[0]['model'] == 'gpt-6.2-sol' and calls[0]['reasoning_effort'] == 'medium'
    row = db.session.get(WorkspaceRun, c.row.id)
    assert row.status == 'completed' and row.active_chat_thread_id is None
    selection = comparisons.details(row)['selection']
    assert selection['kind'] == 'adopted' and selection['generator_run_id'] == a.id
    assert selection['automatic'] is True
    assert selection['draft_version'] == before['document_version'] + 1
    view = c.client.get(c.url).json
    assert view['pending_comparison_id'] is None
    assert view['document']['markdown'] == '# A chosen draft'
    assert len(view['history']) == 1
    assert view['history'][0]['response'] == 'A answer'
    meta = view['history'][0]['metadata']
    assert meta['auto_adopted'] is True and meta['adopted_generator_run_id'] == a.id
    assert meta['adopted_comparison_id'] == row.id
    b_result = json.loads(db.session.get(WorkspaceRun, b.id).result_json)
    assert b_result['response'] == 'ChatGPT answer' and b_result['text'] == draft
    assert b_result['chatgpt_conversation_url'] == 'https://chatgpt.com/c/gpt-conversation'
    assert stage_calls == [[]]
    assert calls[0]['conversation_url'] is None
    session = ExternalAgentSession.query.filter_by(chat_thread_id=c.row.chat_thread_id).one()
    assert session.conversation_url == 'https://chatgpt.com/c/gpt-conversation'
    assert json.loads(session.uploaded_file_ids_json) == ['doc-1']
    assert (tmp_path / 'storage' / 'chatgpt' / b.id).exists()
    assert b_result['generated_files'][0]['filename'] == 'report.md'
    artifact = db.session.get(AgentArtifact, b_result['generated_files'][0]['file_id'])
    assert artifact.kind == 'external_file'
    stored_key = json.loads(artifact.content_json)['storage_key']
    assert (tmp_path / 'storage' / stored_key).read_bytes() == b'# Report\n\nBody.'
    # Re-selecting A is idempotent; selecting the advisory ChatGPT result is not allowed.
    again = c.client.post(f'/api/workspace/comparisons/{row.id}/select', json={'generator_run_id': a.id})
    assert again.status_code == 200
    assert c.client.post(f'/api/workspace/comparisons/{row.id}/select',
                         json={'generator_run_id': b.id}).status_code == 409
    assert len(c.client.get(c.url).json['history']) == 1


def test_auto_adoption_works_when_chatgpt_completes_first_and_persists_cumulative_files(
        external_comparison, monkeypatch, tmp_path):
    c = external_comparison
    c.client.application.config['AGENT_PYTHON_STORAGE_DIR'] = str(tmp_path / 'storage')
    a, b = start(c)
    fake_turn(monkeypatch, response='ChatGPT first', url='https://chatgpt.com/c/first')
    @contextmanager
    def stage1(row, *, already_uploaded_file_ids=(), root_dir=None):
        yield {'query': json.loads(row.data_json)['query'], 'files': [{
            'file_id': 'f1', 'filename': 'one.txt', 'staged_path': '/staged/one.txt',
            'file_size': 3, 'source_hash': 'b' * 64, 'prepared_artifact_id': 'p1'}],
            'staging_dir': str(root_dir)}
    monkeypatch.setattr(external_inputs, 'stage_turn_inputs', stage1)
    assert advance_external(b) == {'completed': True}
    row = db.session.get(WorkspaceRun, c.row.id)
    assert row.status == 'running' and comparisons.details(row).get('selection') is None
    assert ConversationTurn.query.count() == 0
    finish(a, monkeypatch, 'A after B')
    row = db.session.get(WorkspaceRun, c.row.id)
    assert row.status == 'completed' and row.active_chat_thread_id is None
    view = c.client.get(c.url).json
    assert len(view['history']) == 1 and view['history'][0]['response'] == 'A after B'
    assert comparisons.details(row)['selection']['generator_run_id'] == a.id
    assert comparisons.details(row)['selection']['automatic'] is True

    # Turn 2: A continues from the auto-adopted Workspace Output; B resumes its saved ChatGPT thread.
    data2 = {**c.data, 'run_id': 'wf_chatgpt_cmp_2', 'query': 'Tighten section two.'}
    response = c.client.post(c.url + '/comparisons', json=data2)
    assert response.status_code == 202, response.json
    second = db.session.get(WorkspaceRun, response.json['run_id'])
    c.row = second
    a2, b2 = start(c)
    turn_calls = []
    fake_turn(monkeypatch, response='ChatGPT second', url='https://chatgpt.com/c/first', calls=turn_calls)
    stage2_calls = []
    @contextmanager
    def stage2(row, *, already_uploaded_file_ids=(), root_dir=None):
        stage2_calls.append(list(already_uploaded_file_ids))
        yield {'query': json.loads(row.data_json)['query'], 'files': [{
            'file_id': 'f2', 'filename': 'two.txt', 'staged_path': '/staged/two.txt',
            'file_size': 3, 'source_hash': 'c' * 64, 'prepared_artifact_id': 'p2'}],
            'staging_dir': str(root_dir)}
    monkeypatch.setattr(external_inputs, 'stage_turn_inputs', stage2)
    finish(a2, monkeypatch, 'A second')
    assert advance_external(b2) == {'completed': True}
    assert stage2_calls == [['f1']]
    assert turn_calls[0]['conversation_url'] == 'https://chatgpt.com/c/first'
    assert turn_calls[0]['prompt'] == 'Tighten section two.'
    assert [item['file_id'] for item in turn_calls[0]['files']] == ['f2']
    session = ExternalAgentSession.query.filter_by(chat_thread_id=second.chat_thread_id).one()
    assert json.loads(session.uploaded_file_ids_json) == ['f1', 'f2']
    db.session.expire_all()
    assert db.session.get(WorkspaceRun, second.id).status == 'completed'
    assert [turn.assistant_text for turn in ConversationTurn.query.filter_by(
        chat_thread_id=second.chat_thread_id).order_by(ConversationTurn.position).all()] == [
        'A after B', 'A second']


def test_external_failure_retry_and_only_failed_generator_stops(external_comparison, monkeypatch):
    c = external_comparison
    a, b = start(c)
    finish(a, monkeypatch, 'A preserved')
    fake_turn(monkeypatch, error=chatgpt_browser.ChatGPTBrowserError(
        'login_required', 'Sign in to ChatGPT in the dedicated Chrome window, then retry.'))
    assert advance_external(b) == {'failed': True}
    row = db.session.get(WorkspaceRun, c.row.id)
    failed = db.session.get(WorkspaceRun, b.id)
    assert row.status == 'failed' and row.active_chat_thread_id is None
    assert failed.status == 'failed' and json.loads(failed.result_json)['error_code'] == 'login_required'
    assert 'Sign in to ChatGPT' in failed.error_message
    assert json.loads(db.session.get(WorkspaceRun, a.id).result_json)['response'] == 'A preserved'
    assert comparisons.status(row)['selection'] is None
    assert comparisons.details(row).get('selection') is None
    assert ConversationTurn.query.count() == 0
    assert ExternalAgentSession.query.count() == 0

    retried = c.client.post(f'/api/workspace/comparisons/{row.id}/generators/{b.id}/retry')
    assert retried.status_code == 200, retried.json
    db.session.expire_all()
    failed = db.session.get(WorkspaceRun, b.id)
    assert failed.status == 'running' and failed.phase == 'external'
    assert AgentStep.query.filter_by(run_id=b.id, name='chatgpt_web_turn').one().state == 'queued'
    old_task = failed.expected_task_id
    fake_turn(monkeypatch, response='ChatGPT retried', url='https://chatgpt.com/c/retried')
    assert advance_external(failed) == {'completed': True}
    db.session.expire_all()
    row = db.session.get(WorkspaceRun, c.row.id)
    assert row.status == 'completed'
    assert comparisons.details(row)['selection']['generator_run_id'] == a.id
    assert comparisons.details(row)['selection']['automatic'] is True
    assert old_task and old_task != db.session.get(WorkspaceRun, b.id).expected_task_id


def test_cancellation_during_browser_turn_fences_late_result_and_cleans_files(
        external_comparison, monkeypatch, tmp_path):
    c = external_comparison
    c.client.application.config['AGENT_PYTHON_STORAGE_DIR'] = str(tmp_path / 'storage')
    a, b = start(c)
    def cancel_turn(**kwargs):
        comparisons.stop(db.session.get(WorkspaceRun, c.row.id), 'Cancelled', cancelled=True)
    fake_turn(monkeypatch, response='Late ChatGPT result', files=[('late.md', b'# Late')],
              on_turn=cancel_turn)
    assert advance_external(b) == {'stopped': True}
    db.session.expire_all()
    assert db.session.get(WorkspaceRun, c.row.id).status == 'cancelled'
    assert db.session.get(WorkspaceRun, b.id).status == 'cancelled'
    assert db.session.get(WorkspaceRun, b.id).result_json is None
    assert ExternalAgentSession.query.count() == 0
    assert ConversationTurn.query.count() == 0
    assert not list((tmp_path / 'storage').rglob('late.md'))
    assert AgentArtifact.query.filter_by(run_id=b.id, kind='external_file').count() == 0


@pytest.mark.parametrize('confirmed', [True, False])
def test_download_retry_keeps_the_saved_turn_and_activates_judge_only_after_capture(
        external_comparison, monkeypatch, tmp_path, confirmed):
    c = external_comparison
    comparisons.stop(c.row, 'Use the judged comparison fixture.', cancelled=True)
    c.client.application.config['AGENT_PYTHON_STORAGE_DIR'] = str(tmp_path / 'storage')
    monkeypatch.setattr(comparison_judges.advance, 'apply_async', lambda **kwargs: None)
    admitted = c.client.post(c.url + '/comparisons', json={
        **c.data, 'run_id': 'wf_capture_retry', 'judge_models': ['openai-sol']})
    assert admitted.status_code == 202, admitted.json
    c.row = db.session.get(WorkspaceRun, admitted.json['run_id'])
    a, b = start(c)
    finish(a, monkeypatch, 'A preserved')
    workspace_result = db.session.get(WorkspaceRun, a.id).result_json
    on_send = []
    stage_calls = []
    capture_calls = []
    url = 'https://chatgpt.com/c/recover-file'

    @contextmanager
    def stage(row, *, already_uploaded_file_ids, root_dir):
        stage_calls.append(root_dir)
        yield {'query': c.data['query'], 'files': [{'file_id': 'doc-1'}] if confirmed else []}

    def failed_after_send(*, checkpoint, download_dir, **kwargs):
        checkpoint({'send_started': True, 'prompt_sha256': 'saved-digest', 'boundary': []})
        on_send.append(db.session.get(WorkspaceRun, b.id).lease_token)
        if not confirmed:
            checkpoint({'observed_conversation_url': url, 'submission_failure': 'user_message_missing',
                        'pre_send': {'last_turn_key': None, 'matching_prompt_count': 0}})
            raise chatgpt_browser.ChatGPTBrowserError('submission_unconfirmed', 'Wait for the user turn.')
        checkpoint({'conversation_url': url, 'user_key': 'message:user'})
        checkpoint({'assistant_key': 'message:assistant', 'response': 'B saved answer',
                    'output_draft': None, 'expected_files': ['file:one']})
        download_dir.mkdir(parents=True)
        (download_dir / 'partial.md').write_bytes(b'incomplete')
        raise chatgpt_browser.ChatGPTBrowserError('download_failed', 'The viewer did not download the file.')

    def resume(*, state, download_dir, checkpoint, guard, timeout_seconds):
        capture_calls.append(state)
        with pytest.raises(WorkflowStopped):
            external_generators._save_capture_state(b.id, on_send[0], {'user_key': 'message:wrong'})
        db.session.rollback()
        if not confirmed:
            assert 'user_key' not in state and state['observed_conversation_url'] == url
            assert state['pre_send'] == {'last_turn_key': None, 'matching_prompt_count': 0}
            assert state['staged_ids'] == []
            checkpoint({'conversation_url': url, 'user_key': 'message:user', 'submission_failure': None})
        download_dir.mkdir(parents=True)
        path = download_dir / 'report.md'
        content = b'# Recovered file'
        path.write_bytes(content)
        return chatgpt_browser.TurnResult(response=state.get('response', 'B confirmed answer'),
            output_draft=state.get('output_draft'),
            generated_files=[{'filename': path.name, 'path': str(path), 'file_size': len(content),
                              'sha256': hashlib.sha256(content).hexdigest()}],
            chatgpt_conversation_url=url, capture_outcome='captured')

    monkeypatch.setattr(external_inputs, 'stage_turn_inputs', stage)
    monkeypatch.setattr(chatgpt_browser, 'run_turn', failed_after_send)
    monkeypatch.setattr(chatgpt_browser, 'resume_capture', resume)
    assert advance_external(b) == {'failed': True}
    failed = db.session.get(WorkspaceRun, b.id)
    public = external_generators.status(failed)
    assert public['retry_mode'] == ('capture' if confirmed else 'confirm')
    assert public['value'].get('capture_outcome') == ('capture_failed' if confirmed else None)
    assert 'chatgpt_conversation_url' not in public['value'] and 'capture_state' not in public
    assert comparison_judges.judges(c.row)[0].status == 'pending'
    view = c.client.get(c.url).json
    assert next(item for item in view['comparisons'] if item['run_id'] == c.row.id)['download_retry_available']
    assert [turn['status'] for turn in view['history']] == ['cancelled', 'failed']
    preview = view['history'][1]
    assert preview['query'] == c.data['query'] and preview['response'] == json.loads(workspace_result)['response']
    assert preview['metadata']['comparison_id'] == c.row.id
    assert ConversationTurn.query.count() == 0
    assert AgentArtifact.query.filter_by(run_id=b.id, kind='external_file').count() == 0
    assert not list((tmp_path / 'storage').rglob('partial.md'))

    endpoint = f'/api/workspace/comparisons/{c.row.id}/generators/{b.id}/retry'
    assert c.client.post(endpoint).status_code == 200
    assert c.client.post(endpoint).status_code == 400
    assert advance_external(b) == {'completed': True}
    assert len(on_send) == len(stage_calls) == len(capture_calls) == 1
    if confirmed:
        assert capture_calls[0]['expected_files'] == ['file:one']
        assert capture_calls[0]['user_key'] == 'message:user'
    assert json.loads(db.session.get(WorkspaceRun, b.id).result_json)['capture_outcome'] == 'captured'
    assert AgentArtifact.query.filter_by(run_id=b.id, kind='external_file').count() == 1
    assert db.session.get(WorkspaceRun, a.id).result_json == workspace_result
    history = c.client.get(c.url).json['history']
    assert [item['id'] for item in history] == [external_comparison.data['run_id'], preview['id']]
    assert history[1]['metadata']['adopted_comparison_id'] == c.row.id
    assert comparison_judges.judges(c.row)[0].status == 'running'
    assert json.loads(ExternalAgentSession.query.one().uploaded_file_ids_json) == (['doc-1'] if confirmed else [])


def test_unconfirmed_send_is_never_dispatched_again(external_comparison, monkeypatch):
    c = external_comparison
    _, b = start(c)

    def uncertain(**options):
        options['checkpoint']({'send_started': True, 'prompt_sha256': 'saved-digest'})
        raise chatgpt_browser.ChatGPTBrowserError('submission_unconfirmed', 'No confirmed user message.')

    monkeypatch.setattr(chatgpt_browser, 'run_turn', uncertain)
    assert advance_external(b) == {'failed': True}
    failed = db.session.get(WorkspaceRun, b.id)
    assert external_generators.status(failed)['retry_mode'] == 'blocked'
    endpoint = f'/api/workspace/comparisons/{c.row.id}/generators/{b.id}/retry'
    assert c.client.post(endpoint).status_code == 400
    assert external_generators.capture_state(failed)['send_started'] is True


def test_cancelled_worker_cannot_update_the_capture_checkpoint(external_comparison, monkeypatch):
    c = external_comparison
    _, b = start(c)

    def cancel_after_send(**options):
        options['checkpoint']({'send_started': True, 'user_key': 'message:original'})
        comparisons.stop(db.session.get(WorkspaceRun, c.row.id), 'Cancelled', cancelled=True)
        options['checkpoint']({'user_key': 'message:late'})

    monkeypatch.setattr(chatgpt_browser, 'run_turn', cancel_after_send)
    assert advance_external(b) == {'stopped': True}
    saved = db.session.get(WorkspaceRun, b.id)
    assert saved.status == 'cancelled'
    assert external_generators.capture_state(saved)['user_key'] == 'message:original'
    history = c.client.get(c.url).json['history']
    assert [(turn['query'], turn['status'], turn['response']) for turn in history] == [(c.data['query'], 'cancelled', None)]
    assert ConversationTurn.query.count() == 0


def test_auto_adoption_output_conflict_does_not_publish_and_requires_decision(
        external_comparison, monkeypatch, tmp_path):
    c = external_comparison
    c.client.application.config['AGENT_PYTHON_STORAGE_DIR'] = str(tmp_path / 'storage')
    a, b = start(c)
    finish(a, monkeypatch, 'A answer')
    give_draft(a, '# A draft')
    before = c.client.get(c.url).json
    changed = c.client.patch('/api/workspace/documents/' + before['document_id'], json={
        'draft': {**before['document'], 'markdown': '# Edited while running'},
        'expected_version': before['document_version']})
    assert changed.status_code == 200
    fake_turn(monkeypatch, response='ChatGPT answer')
    assert advance_external(b) == {'completed': True}
    db.session.expire_all()
    row = db.session.get(WorkspaceRun, c.row.id)
    assert row.status == 'failed'
    assert comparisons.details(row).get('selection') is None
    assert 'Output changed' in row.error_message
    assert 'Output changed' in comparisons.status(row)['error']
    result = json.loads(row.result_json)
    assert result['auto_adoption_error']['code'] == 'comparison_output_changed'
    view = c.client.get(c.url).json
    assert view['document']['markdown'] == '# Edited while running'
    assert [(item['query'], item['response']) for item in view['history']] == [(c.data['query'], 'A answer')]
    assert view['pending_comparison_id'] == row.id


def test_external_generated_file_download_is_owned_selected_and_verified(
        external_comparison, monkeypatch, tmp_path):
    c = external_comparison
    c.client.application.config['AGENT_PYTHON_STORAGE_DIR'] = str(tmp_path / 'storage')
    a, b = start(c)
    content = b'# Report\n\nDownloaded body.'
    fake_turn(monkeypatch, response='ChatGPT file', files=[('report.md', content)])
    assert advance_external(b) == {'completed': True}
    result = json.loads(db.session.get(WorkspaceRun, b.id).result_json)
    file_id = result['generated_files'][0]['file_id']
    url = f'/api/workspace/runs/{b.id}/artifacts/{file_id}/files/{file_id}'
    downloaded = c.client.get(url)
    assert downloaded.status_code == 200
    assert downloaded.data == content
    assert 'report.md' in downloaded.headers.get('Content-Disposition', '')
    wrong_run = c.client.get(f'/api/workspace/runs/{a.id}/artifacts/{file_id}/files/{file_id}')
    assert wrong_run.status_code == 404
    generator = db.session.get(WorkspaceRun, b.id)
    unselected = json.loads(generator.result_json)
    unselected['generated_files'] = []
    generator.result_json = json.dumps(unselected)
    db.session.commit()
    assert c.client.get(url).status_code == 404
    unselected['generated_files'] = result['generated_files']
    generator.result_json = json.dumps(unselected)
    db.session.commit()
    artifact = db.session.get(AgentArtifact, file_id)
    metadata = json.loads(artifact.content_json)
    stored = tmp_path / 'storage' / metadata['storage_key']
    stored.write_bytes(b'tampered')
    tampered = c.client.get(url)
    assert tampered.status_code == 400
    assert tampered.json['code'] == 'invalid_request'


def test_cancel_before_external_worker_claim_returns_stale(external_comparison, monkeypatch):
    c = external_comparison
    a, b = start(c)
    task_id = b.expected_task_id
    assert c.client.post(f'/api/workspace/comparisons/{c.row.id}/cancel').json['status'] == 'cancelled'
    db.session.expire_all()
    external_generators.advance.push_request(id=task_id)
    try:
        assert external_generators.advance.run(b.id) == {'stale': True}
    finally:
        external_generators.advance.pop_request()
    assert ExternalAgentSession.query.count() == 0
    assert AgentArtifact.query.filter_by(run_id=b.id).count() == 0
