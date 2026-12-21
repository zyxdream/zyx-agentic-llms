"""Dedicated external web-agent generators for independent comparisons.

These runs are fenced by the same SQL run/lease state as ordinary Workspace
work. They never open an initial agent context, never publish directly, and
store only app-owned result artifacts plus a conversation-scoped web thread
reference. Browser cookies remain in the ignored dedicated Chrome profile.
"""
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
from datetime import timedelta
import uuid

from celery import shared_task
from flask import current_app

from backend.database import db
from backend.models import AgentArtifact, AgentStep, ExternalAgentSession, WorkspaceRun
from backend.util import workspace_service as service
from backend.workspace.execution import (TASK_OPTIONS, claim_workflow, locked_workflow,
                                         prompt_task_failed)

CHATGPT_WEB_KEY = 'chatgpt-web'
CHATGPT_WEB_LABEL = 'ChatGPT (Web)'
TURN_STEP_NAME = 'chatgpt_web_turn'
CAPTURE_KEY = 'chatgpt_capture'


def model_snapshot():
    from backend.workspace.chatgpt_browser import COMPARISON_MODEL, COMPARISON_EFFORT
    return {'key': CHATGPT_WEB_KEY, 'label': CHATGPT_WEB_LABEL,
            'provider': CHATGPT_WEB_KEY, 'model': COMPARISON_MODEL, 'effort': COMPARISON_EFFORT}


def public_entry():
    return {**model_snapshot(), 'available': True}


def is_external_key(key):
    return key == CHATGPT_WEB_KEY


def is_external_generator(row):
    if row is None or row.id is None:
        return False
    from backend.workspace.comparisons import details
    return details(row).get('generator_kind') == CHATGPT_WEB_KEY


def _session_row(chat_thread_id, *, lock=False):
    query = ExternalAgentSession.query.filter_by(chat_thread_id=chat_thread_id,
                                                  provider=CHATGPT_WEB_KEY)
    if lock:
        query = query.with_for_update()
    return query.first()


def session_state(chat_thread_id):
    """Return ``(conversation_url, uploaded_file_ids)`` from SQL session state."""
    session = _session_row(chat_thread_id)
    if session is None:
        return None, []
    try:
        values = json.loads(session.uploaded_file_ids_json or '[]')
    except (TypeError, ValueError):
        values = []
    uploaded = [item for item in values if isinstance(item, str)] if isinstance(values, list) else []
    return session.conversation_url, uploaded


def _upsert_session(row, conversation_url, uploaded_ids):
    session = _session_row(row.chat_thread_id, lock=True)
    now = service.now()
    if session is None:
        session = ExternalAgentSession(chat_thread_id=row.chat_thread_id, user_id=row.user_id,
            provider=CHATGPT_WEB_KEY, conversation_url=conversation_url,
            uploaded_file_ids_json=json.dumps(list(uploaded_ids), ensure_ascii=False),
            created_at=now, updated_at=now)
        db.session.add(session)
    else:
        session.conversation_url = conversation_url
        session.uploaded_file_ids_json = json.dumps(list(uploaded_ids), ensure_ascii=False)
        session.updated_at = now
    return session


def _ensure_step(row):
    step = AgentStep.query.filter_by(run_id=row.id, name=TURN_STEP_NAME).order_by(
        AgentStep.sequence).first()
    if step is not None:
        return step
    latest = db.session.query(db.func.max(AgentStep.sequence)).filter_by(run_id=row.id).scalar() or 0
    now = service.now()
    step = AgentStep(id=str(uuid.uuid4()), run_id=row.id, sequence=latest + 1,
        kind='tool', name=TURN_STEP_NAME, arguments_json='{}', state='queued',
        created_at=now, updated_at=now)
    db.session.add(step)
    db.session.flush()
    return step


def capture_state(row):
    return (json.loads(row.payload_json or '{}')).get(CAPTURE_KEY)


def retry_mode(row):
    state = capture_state(row)
    if state is not None:
        if state.get('user_key') and state.get('conversation_url'):
            return 'capture'
        if (state.get('send_started') and state.get('observed_conversation_url')
                and state.get('prompt_sha256') and 'boundary' in state):
            return 'confirm'
        return 'blocked' if state.get('send_started') else 'send'
    # Older failures have no send fence. Only phases known to precede Send can be replayed.
    value = json.loads(row.result_json or '{}')
    return 'send' if value.get('error_code') in {
        'upload_failed', 'external_input_failed', 'profile_busy', 'browser_unavailable',
    } else 'blocked'


def _save_capture_state(generator_id, token, changes):
    from backend.workspace import comparisons
    row = db.session.get(WorkspaceRun, generator_id)
    if row is None:
        raise service.WorkflowStopped('External generator not found.')
    comparisons.lock_comparison(row)
    row = locked_workflow(generator_id, token)
    payload = json.loads(row.payload_json or '{}')
    payload[CAPTURE_KEY] = {**payload.get(CAPTURE_KEY, {}), **changes}
    row.payload_json = service.encode(payload)
    row.last_progress_at = row.updated_at = service.now()
    db.session.commit()


def _start_attempt(generator_id, token):
    from backend.workspace import comparisons
    row = db.session.get(WorkspaceRun, generator_id)
    if row is None:
        raise service.WorkflowStopped('External generator not found.')
    comparisons.lock_comparison(row)
    row = locked_workflow(generator_id, token)
    step = _ensure_step(row)
    now = service.now()
    step.state = 'running'
    step.updated_at = now
    step.result_json = None
    payload = json.loads(row.payload_json or '{}')
    capture = payload.setdefault(CAPTURE_KEY, {'send_started': False})
    row.payload_json = service.encode(payload)
    step.summary_json = service.encode({'live': {
        'kind': 'external_agent',
        'text': 'Capturing files from the saved ChatGPT turn…' if capture.get('send_started') else 'Running ChatGPT (Web)…',
        'updated_at': now.isoformat()}})
    row.status = 'running'
    row.phase = 'external'
    row.error_message = None
    row.last_progress_at = row.updated_at = now
    conversation_url, uploaded_ids = session_state(row.chat_thread_id)
    db.session.commit()
    return row.id, step.id, conversation_url, uploaded_ids, capture


def _persist_downloads(row, files, attempt_root):
    from backend.util.agent_python import storage_root
    from backend.util.python_execution import MAX_OUTPUT_BYTES
    if not files:
        return []
    root = storage_root().resolve()
    attempt_root = Path(attempt_root).resolve()
    prepared = []
    try:
        for item in files:
            if not isinstance(item, dict):
                raise ValueError('ChatGPT returned an invalid generated file descriptor.')
            source = Path(str(item.get('path') or ''))
            if not source.is_absolute() or source.is_symlink():
                raise ValueError('ChatGPT generated file path is invalid.')
            resolved = source.resolve()
            if attempt_root not in resolved.parents or not resolved.is_file():
                raise ValueError('ChatGPT generated file is outside the attempt download directory.')
            filename = str(item.get('filename') or '')
            if (not filename or Path(filename).name != filename or '/' in filename
                    or '\\' in filename or '\x00' in filename):
                raise ValueError('ChatGPT generated file has an invalid filename.')
            size = resolved.stat().st_size
            if size <= 0 or size > MAX_OUTPUT_BYTES:
                raise ValueError('ChatGPT generated file exceeds the local size limit.')
            digest = hashlib.sha256()
            with resolved.open('rb') as handle:
                for block in iter(lambda: handle.read(1024 * 1024), b''):
                    digest.update(block)
            sha256 = digest.hexdigest()
            if (size != item.get('file_size') or sha256 != item.get('sha256')):
                raise ValueError('ChatGPT generated file changed before it could be saved.')
            relative = Path('chatgpt') / row.id / uuid.uuid4().hex / filename
            destination = root / relative
            destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(destination.parent, 0o700)
            shutil.copyfile(resolved, destination)
            os.chmod(destination, 0o600)
            check = hashlib.sha256()
            with destination.open('rb') as handle:
                for block in iter(lambda: handle.read(1024 * 1024), b''):
                    check.update(block)
            if destination.stat().st_size != size or check.hexdigest() != sha256:
                raise ValueError('Saved ChatGPT generated file could not be verified.')
            metadata = {
                'filename': filename,
                'file_size': size,
                'sha256': sha256,
                'storage_key': relative.as_posix(),
                'source_format': item.get('source_format'),
                'extraction': copy.deepcopy(item.get('extraction')),
            }
            prepared.append((metadata, destination))
    except Exception:
        _cleanup_prepared(prepared)
        raise
    return prepared


def _cleanup_prepared(prepared):
    for _, destination in prepared:
        try:
            destination.unlink(missing_ok=True)
            parent = destination.parent
            if parent.exists() and not any(parent.iterdir()):
                parent.rmdir()
        except Exception:
            pass


def _save_completion(generator_id, token, step_id, uploaded_ids,
                     staged_ids, result, prepared):
    from backend.workspace import comparisons
    row = db.session.get(WorkspaceRun, generator_id)
    comparisons.lock_comparison(row)
    row = locked_workflow(generator_id, token)
    step = db.session.get(AgentStep, step_id)
    if step is None or step.run_id != row.id:
        raise service.WorkflowStopped('The ChatGPT progress step is no longer available.')
    now = service.now()
    artifacts = []
    for metadata, _ in prepared:
        artifact = AgentArtifact(id=str(uuid.uuid4()), run_id=row.id, step_id=step.id,
            kind='external_file', content_json=service.encode(metadata), created_at=now)
        db.session.add(artifact)
        artifacts.append({
            'file_id': artifact.id,
            'filename': metadata['filename'],
            'file_size': metadata['file_size'],
            'sha256': metadata['sha256'],
            'extraction': metadata.get('extraction'),
        })
    cumulative = list(dict.fromkeys([*uploaded_ids, *staged_ids]))
    _upsert_session(row, result.chatgpt_conversation_url, cumulative)
    row.result_json = service.encode({
        'response': result.response,
        'text': result.output_draft,
        'candidate_id': None,
        'output_files': [],
        'generated_files': artifacts,
        'capture_outcome': result.capture_outcome or ('captured' if artifacts else 'no_output_found'),
        'chatgpt_conversation_url': result.chatgpt_conversation_url,
        'uploaded_file_ids': cumulative,
        'external_generator': CHATGPT_WEB_KEY,
    })
    row.status, row.phase = 'completed', 'finalize'
    row.error_message = None
    row.lease_token = row.lease_until = None
    row.dispatch_pending = False
    row.expected_task_id = None
    row.updated_at = row.last_progress_at = now
    step.state = 'ready'
    step.updated_at = now
    step.result_json = service.encode({'saved': True, 'generated_files': artifacts,
                                       'chatgpt_conversation_url': result.chatgpt_conversation_url})
    step.summary_json = service.encode({'message': 'ChatGPT (Web) result saved.'})
    db.session.commit()


def _fail_owned(generator_id, token, message, *, code=None):
    row = db.session.get(WorkspaceRun, generator_id)
    if row is None:
        return False
    db.session.rollback()
    row = db.session.get(WorkspaceRun, generator_id)
    if row is None or row.status != 'running' or row.lease_token != token:
        return False
    from backend.workspace import comparisons
    comparisons.stop_generator(row, str(message or 'ChatGPT (Web) failed. Retry this comparison.'),
                               error_code=code, lease_token=token)
    return True


def external_generated_file(row, artifact_id, file_id):
    """Resolve one saved external-file artifact selected by this run's result."""
    from backend.util.agent_python import stored_file
    if artifact_id != file_id or not isinstance(file_id, str):
        return None
    artifact = AgentArtifact.query.filter_by(id=file_id, run_id=row.id, kind='external_file').first()
    if artifact is None:
        return None
    try:
        result = json.loads(row.result_json or '{}')
    except (TypeError, ValueError):
        result = {}
    selected = result.get('generated_files') if isinstance(result, dict) else None
    if not isinstance(selected, list) or not any(
            isinstance(item, dict) and item.get('file_id') == file_id for item in selected):
        raise service.WorkflowNotFound('Generated file not found')
    try:
        metadata = json.loads(artifact.content_json or '{}')
    except (TypeError, ValueError):
        raise service.WorkflowNotFound('Generated file not found') from None
    if not isinstance(metadata, dict) or not isinstance(metadata.get('filename'), str):
        raise service.WorkflowNotFound('Generated file not found')
    return stored_file(metadata), metadata['filename']


def _turn_timeout_seconds(row):
    remaining = max(0.0, (row.deadline - service.now()).total_seconds())
    configured = float(current_app.config.get('CHATGPT_BROWSER_TIMEOUT_SECONDS', 600))
    return min(max(1.0, configured), max(1.0, remaining), 1140.0)


@shared_task(**TASK_OPTIONS)
def advance(self, generator_id):
    token = claim_workflow(generator_id, task_id=self.request.id)
    if not token:
        return {'stale': True}
    from backend.workspace import chatgpt_browser, comparisons, external_inputs
    from backend.util.document_preparation import PreparationError
    row = db.session.get(WorkspaceRun, generator_id)
    attempt_root = None
    prepared = []
    try:
        with service.execution(generator_id, token):
            generator_id, step_id, conversation_url, uploaded_ids, capture = _start_attempt(generator_id, token)
            row = db.session.get(WorkspaceRun, generator_id)
            from backend.util.agent_python import storage_root
            attempt_root = Path(tempfile.mkdtemp(prefix='chatgpt-turn-', dir=str(storage_root())))
            os.chmod(attempt_root, 0o700)
            try:
                def checkpoint(changes):
                    if changes.get('send_started'):
                        changes = {**changes, 'uploaded_ids': uploaded_ids, 'staged_ids': staged_ids}
                    _save_capture_state(generator_id, token, changes)

                options = {'download_dir': attempt_root / 'downloads',
                           'timeout_seconds': _turn_timeout_seconds(row), 'checkpoint': checkpoint,
                           'guard': service.before_call}
                if capture.get('send_started'):
                    if retry_mode(row) not in {'capture', 'confirm'}:
                        raise chatgpt_browser.ChatGPTBrowserError('submission_unconfirmed',
                            'Workspace could not verify which ChatGPT turn accepted the prompt.')
                    if not capture.get('prompt_length'):
                        capture['prompt_length'] = chatgpt_browser.prompt_length(json.loads(row.data_json)['query'])
                    uploaded_ids = capture['uploaded_ids']
                    staged_ids = capture['staged_ids']
                    result = chatgpt_browser.resume_capture(state=capture, **options)
                else:
                    with external_inputs.stage_turn_inputs(
                            row, already_uploaded_file_ids=uploaded_ids,
                            root_dir=attempt_root / 'staged') as staged:
                        staged_files = staged['files']
                        staged_ids = [item['file_id'] for item in staged_files]
                        selection = json.loads(row.data_json).get('model_selection') or {}
                        selection_options = ({'model': selection['model'], 'reasoning_effort': selection['effort']}
                                             if selection.get('model') != CHATGPT_WEB_KEY and selection.get('model') else {})
                        result = chatgpt_browser.run_turn(prompt=staged['query'], files=staged_files,
                                                          conversation_url=conversation_url, **selection_options, **options)
                prepared = _persist_downloads(row, result.generated_files, attempt_root)
                _save_completion(generator_id, token, step_id, uploaded_ids, staged_ids, result, prepared)
            except Exception:
                _cleanup_prepared(prepared)
                raise
        try:
            comparison = comparisons.comparison_for(row)
            refreshed = comparisons.refresh(comparison)
            if refreshed.status == 'running' and refreshed.phase == 'judging':
                comparisons.dispatch(refreshed)
        except Exception:
            db.session.rollback()
            current_app.logger.exception('Could not refresh comparison after ChatGPT generator completion')
        return {'completed': True}
    except (service.WorkflowStopped, PreparationError) as exc:
        db.session.rollback()
        _cleanup_prepared(prepared)
        _fail_owned(generator_id, token, str(exc) or 'The ChatGPT comparison changed or expired.', code='workflow_stopped')
        return {'stopped': True}
    except chatgpt_browser.ChatGPTBrowserError as exc:
        db.session.rollback()
        _cleanup_prepared(prepared)
        _fail_owned(generator_id, token, exc.message, code=exc.code)
        return {'failed': True}
    except ValueError as exc:
        db.session.rollback()
        _cleanup_prepared(prepared)
        _fail_owned(generator_id, token, str(exc) or 'ChatGPT (Web) could not prepare this turn.',
                    code='external_input_failed')
        return {'failed': True}
    except Exception:
        db.session.rollback()
        _cleanup_prepared(prepared)
        current_app.logger.exception('ChatGPT external generator failed: %s', generator_id)
        _fail_owned(generator_id, token, 'ChatGPT (Web) processing failed. Retry this comparison.',
                    code='external_worker_failed')
        return {'failed': True}
    finally:
        if attempt_root is not None:
            shutil.rmtree(attempt_root, ignore_errors=True)


def dispatch(row, *, task_id=None, recover=False):
    service.check_failure(row)
    task_id = task_id or row.expected_task_id
    instant = service.now()
    if (row.status != 'running' or row.lease_token or not row.dispatch_pending
            or not task_id or task_id != row.expected_task_id or row.deadline <= instant):
        return False
    if recover:
        reserved = WorkspaceRun.query.filter_by(id=row.id, status='running', lease_token=None,
            dispatch_pending=True, expected_task_id=task_id).filter(
                WorkspaceRun.updated_at <= instant - timedelta(seconds=30),
                WorkspaceRun.deadline > instant).update({'updated_at': instant}, synchronize_session=False)
        db.session.commit()
        if not reserved:
            return False
    try:
        advance.apply_async(args=[row.id], task_id=task_id, retry=False,
                            link_error=prompt_task_failed.s())
    except Exception:
        current_app.logger.exception('ChatGPT external generator dispatch failed; SQL state remains pending')
        return False
    return True


def status(row):
    from backend.models import ChatThread
    from backend.util import workspace_store
    chat = db.session.get(ChatThread, row.chat_thread_id)
    document = workspace_store.document_for_chat(row.chat_thread_id, row.draft_document_id)
    step = AgentStep.query.filter_by(run_id=row.id, name=TURN_STEP_NAME).order_by(
        AgentStep.sequence.desc()).first()
    history = []
    if step is not None:
        history.append({'id': step.id, 'sequence': step.sequence, 'operation': step.name,
            'status': step.state,
            'result': json.loads(step.summary_json) if step.state == 'ready' and step.summary_json else None})
    if row.status == 'completed':
        label = 'Finished'
    elif row.status == 'failed':
        label = row.error_message or 'Failed'
    elif row.status == 'cancelled':
        label = 'Request cancelled'
    elif step is not None and step.state in ('running', 'queued'):
        capture = capture_state(row) or {}
        label = 'Running ChatGPT (Web)'
        if capture.get('assistant_key'):
            label = 'Capturing files from the saved ChatGPT turn'
        elif capture.get('user_key'):
            label = 'Waiting for the confirmed ChatGPT response'
        if step.state == 'queued':
            label = 'Waiting for ChatGPT (Web)'
    else:
        label = 'Waiting for ChatGPT (Web)'
    value = json.loads(row.result_json) if row.result_json else None
    current = None
    if step is not None and step.state != 'ready':
        current = {'step_id': step.id, 'operation': TURN_STEP_NAME, 'state': step.state,
                   'started_at': step.updated_at.isoformat() if step.updated_at else None,
                   'preview': {'label': label}}
    info = {'status': label, 'agent': {
        'steps': history,
        'artifacts': [{'id': item.id, 'kind': item.kind,
                       'url': f'workspace/runs/{row.id}/artifacts/{item.id}'}
                      for item in AgentArtifact.query.filter_by(run_id=row.id).all()],
        'current_operation': TURN_STEP_NAME, 'current': current,
        'stopping_reason': row.error_message}}
    return {
        'run_id': row.id,
        'conversation_id': chat.public_id,
        'document_id': document.public_id,
        'status': row.status,
        'phase': row.phase,
        'ready': row.status not in ('running', 'pending'),
        'successful': row.status == 'completed',
        'state': 'REVOKED' if row.status == 'cancelled' else row.status,
        'info': info,
        'value': value,
        'model': json.loads(row.data_json).get('model_selection') or model_snapshot(),
        'retry_mode': retry_mode(row) if row.status == 'failed' else None,
    }
