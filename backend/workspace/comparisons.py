"""Independent generator runs and optional judges; no automatic adoption.

Internal links live in server-owned run data, using the existing SQL run/step
records. Ordinary admission strips underscore-prefixed input keys. One request
holds the conversation's active slot; its generators never publish to the chat.
"""
import copy
import json
import uuid
from datetime import datetime, timedelta, timezone

from celery import shared_task
from flask import current_app

from backend.database import db
from backend.models import WorkspaceRun, AgentArtifact, AgentStep, ChatThread
from backend.util import workspace_service as service
from backend.workspace.execution import TASK_OPTIONS, claim_workflow, locked_workflow, stop_owned_workflow, prompt_task_failed


def details(row):
    return json.loads(row.data_json).get('_comparison', {}) if row is not None else {}


def is_comparison(row):
    return details(row).get('kind') == 'comparison'


def is_generator(row):
    return details(row).get('kind') == 'generator'


def is_judge(row):
    return details(row).get('kind') == 'judge'


def is_external_generator(row):
    from backend.workspace.external_generators import is_external_generator as _is_external
    return _is_external(row)


def has_external_generator(row):
    return bool(details(row).get('external_generator') or details(row).get('external_generators'))


def comparison_for(row):
    value = details(row)
    return db.session.get(WorkspaceRun, value.get('comparison_id')) if value.get('kind') in ('generator', 'judge') else row


def summaries(rows, limit=20):
    """Compact saved-comparison records, newest first, for conversation reload."""
    from backend.workspace.external_generators import retry_mode

    by_id = {row.id: row for row in rows}
    values = []
    for row in rows:
        if not is_comparison(row):
            continue
        value = details(row)
        run_ids = value.get('run_ids', [])
        decision_required = (row.status in ('completed', 'failed') and len(run_ids) == 2
            and all(by_id.get(uid) is not None and by_id[uid].status == 'completed' for uid in run_ids)
            and not value.get('selection'))
        entry = {'run_id': row.id, 'status': row.status, 'phase': row.phase,
                 'models': value.get('models', []), 'created_at': row.created_at.isoformat(),
                 'selection': value.get('selection'), 'decision_required': decision_required}
        if (row.status == 'failed' and has_external_generator(row) and not value.get('selection')
                and any(
                generator.status == 'failed' and is_external_generator(generator)
                and retry_mode(generator) in {'capture', 'confirm'}
                for uid in run_ids if (generator := by_id.get(uid)) is not None)):
            entry['download_retry_available'] = True
        values.append(entry)
        if len(values) == limit:
            break
    return values


def pending_from_rows(rows):
    by_id = {row.id: row for row in rows}
    for row in reversed(rows):
        if not is_comparison(row) or row.status not in ('completed', 'failed'):
            continue
        value = details(row)
        run_ids = value.get('run_ids', [])
        if (len(run_ids) == 2 and all(by_id.get(uid) is not None and by_id[uid].status == 'completed'
                                      for uid in run_ids) and not value.get('selection')):
            return row
    return None


def pending_for_chat(chat_thread_id):
    """Return the newest finished comparison still waiting for a user decision."""
    rows = WorkspaceRun.query.filter_by(chat_thread_id=chat_thread_id).order_by(
        WorkspaceRun.created_at, WorkspaceRun.id).all()
    return pending_from_rows(rows)


def decision_required(row):
    return ({'code': 'comparison_decision_required', 'comparison_id': row.id,
             'msg': 'Choose a final Output or discard this comparison first.'}, 409)


class DecisionConflict(RuntimeError):
    def __init__(self, message, *, code='comparison_decision_conflict', **extra):
        super().__init__(message)
        self.payload = {'code': code, 'msg': message, **extra}
        self.status = 409


def generators_completed(row):
    runs = generators(row)
    return len(runs) == 2 and all(run is not None and run.status == 'completed' for run in runs)


def _adopt_generator(row, generator_id, user_id=None, *, automatic=False, allow_running=False):
    """Stage adoption of one completed generator result under held locks.

    The caller owns the transaction and commits after this helper returns.
    """
    from backend.util import workspace_store
    from backend.models import AgentArtifact

    def conflict(message, **kwargs):
        raise DecisionConflict(message, **kwargs)

    service.lock_publication_chat(row.chat_thread_id)
    row = WorkspaceRun.query.filter_by(id=row.id).populate_existing().with_for_update().one()
    if user_id is not None and row.user_id != user_id:
        raise service.WorkflowNotFound('Comparison not found')
    value = details(row)
    generator_id = str(generator_id or '')
    chosen = value.get('selection')
    if chosen:
        if chosen.get('kind') == 'adopted' and chosen.get('generator_run_id') == generator_id:
            return row
        conflict('This comparison already has a final decision.')
    if not allow_running and row.status not in ('completed', 'failed'):
        conflict('Wait for the comparison and judges to finish.')
    if not generators_completed(row):
        conflict('Both models must finish before you choose a final Output.')
    if generator_id not in value.get('run_ids', []):
        conflict('Choose one of this comparison’s models.')
    generator = db.session.get(WorkspaceRun, generator_id)
    if (generator is None or generator.chat_thread_id != row.chat_thread_id
            or generator.status != 'completed'
            or (user_id is not None and generator.user_id != user_id)):
        conflict('The selected model result is not available.')
    if is_external_generator(generator):
        conflict('ChatGPT (Web) results are advisory and cannot be adopted as Workspace Output.',
                 code='external_result_not_adoptable')
    if not automatic and WorkspaceRun.query.filter_by(active_chat_thread_id=row.chat_thread_id).first() is not None:
        conflict('Wait for the active request to finish.')
    result = json.loads(generator.result_json or '{}')
    response = result.get('response')
    if not isinstance(response, str) or not response.strip():
        conflict('The selected model has no saved response.')
    candidate_id = result.get('candidate_id')
    draft = result.get('text')
    saved_draft_review = result.get('draft_review')
    if candidate_id:
        saved = AgentArtifact.query.filter_by(id=candidate_id, run_id=generator.id, kind='draft').first()
        if saved is None:
            conflict('The selected model draft is not available.')
        candidate = json.loads(saved.content_json or '{}')
        draft = candidate.get('draft') or draft
        from backend.util.document_drafts import is_markdown_draft
        if isinstance(draft, dict) and is_markdown_draft(draft) and draft.get('revision_id') != saved.id:
            conflict('The selected model draft is no longer valid.')
        if not isinstance(draft, dict) or not draft:
            conflict('The selected model draft is empty.')
        from backend.util import draft_review
        try:
            draft_review.validate_adoption(generator, saved_draft_review, saved)
        except ValueError as exc:
            conflict(str(exc), code='draft_review_invalid')
    else:
        draft = None
    try:
        document = service.validate_document_target(row)
    except service.WorkflowStopped as exc:
        conflict(str(exc))
    if row.base_draft_version is not None and document.draft_version != row.base_draft_version:
        conflict('Output changed while the comparison was running. Discard this comparison and rerun.',
                 code='comparison_output_changed', document_version=document.draft_version)
    data = json.loads(row.data_json)
    query = data.get('query') if isinstance(data.get('query'), str) else ''
    meta = {'run_id': row.id, 'adopted_comparison_id': row.id,
            'adopted_generator_run_id': generator.id, 'output_run_id': generator.id,
            'candidate_id': candidate_id, 'output_files': result.get('output_files', []),
            'comparison_models': value.get('models', []),
            'document_scope': json.loads(generator.data_json).get('document_snapshot')}
    review = result.get('citation_review') or {}
    if review.get('review_scope_ids'):
        meta['citation_review'] = review
    if saved_draft_review:
        meta['draft_review'] = saved_draft_review
    from backend.util import completion_presentation
    if completion_presentation.enabled(generator):
        try:
            completion_presentation.validate_saved(generator, result.get('research_application'), response,
                                                   candidate_id, draft)
        except completion_presentation.CompletionPresentationError as exc:
            conflict(str(exc), code=exc.details['code'])
        meta['research_application'] = result['research_application']
    if automatic:
        meta['auto_adopted'] = True
    draft_version = document.draft_version
    if candidate_id:
        state = workspace_store.load(row.chat_thread_id)
        prior = copy.deepcopy(state.get('draft', {}))
        try:
            draft_version = workspace_store.update_document(
                row.chat_thread_id, document.id, draft, expected_version=document.draft_version,
                draft_before=prior, source='comparison', candidate_id=candidate_id)
        except workspace_store.WorkspaceConflict as exc:
            conflict('Output changed while the comparison was running. Discard this comparison and rerun.',
                     code='comparison_output_changed', document_version=exc.current_version)
        meta['draft_version'] = draft_version
    turn = workspace_store.append_turn(row.chat_thread_id, query, response, meta=meta, workflow_id=row.id)
    data = json.loads(row.data_json)
    selection = {
        'kind': 'adopted', 'generator_run_id': generator.id,
        'selected_at': service.now().isoformat(), 'draft_version': draft_version,
        'turn_id': turn.id, 'output_run_id': generator.id}
    if automatic:
        selection['automatic'] = True
    data['_comparison']['selection'] = selection
    row.data_json = service.encode(data)
    return row


def select(row, generator_id, user_id):
    """Adopt one completed generator result as the conversation's final Output."""
    lock_comparison(row)
    row = WorkspaceRun.query.filter_by(id=row.id).populate_existing().with_for_update().one()
    if row.user_id != user_id:
        raise service.WorkflowNotFound('Comparison not found')
    row = _adopt_generator(row, generator_id, user_id, automatic=False)
    db.session.commit()
    return row


def discard(row, user_id):
    """Dismiss a finished comparison without changing Output or canonical history."""
    lock_comparison(row)
    row = WorkspaceRun.query.filter_by(id=row.id).populate_existing().with_for_update().one()
    if row.user_id != user_id:
        raise service.WorkflowNotFound('Comparison not found')
    value = details(row)
    chosen = value.get('selection')
    if chosen:
        if chosen.get('kind') == 'discarded':
            return row
        raise DecisionConflict('This comparison already has a final Output.')
    if row.status not in ('completed', 'failed'):
        raise DecisionConflict('Wait for the comparison and judges to finish.')
    if not generators_completed(row):
        raise DecisionConflict('Only a finished comparison can be discarded.')
    data = json.loads(row.data_json)
    data['_comparison']['selection'] = {'kind': 'discarded', 'selected_at': service.now().isoformat()}
    row.data_json = service.encode(data)
    db.session.commit()
    return row


def lock_comparison(row):
    # A write lock also serializes completion/cancellation on SQLite, where
    # SELECT FOR UPDATE alone would not protect the aggregate state.
    from backend.workspace.project_access import lock_project
    chat = db.session.get(ChatThread, row.chat_thread_id)
    lock_project(chat.projectId, row.user_id)
    service.lock_publication_chat(row.chat_thread_id)


def generators(row):
    value = details(row)
    return [db.session.get(WorkspaceRun, uid) for uid in value['run_ids']]


def _adopted_run_ids(row, rows):
    """Results chosen before this request, never its competing generators."""
    by_id = {other.id: other for other in rows}
    adopted = set()
    for parent in rows:
        value = details(parent)
        chosen = value.get('selection') or {}
        if value.get('kind') != 'comparison' or chosen.get('kind') != 'adopted':
            continue
        try:
            selected_at = datetime.fromisoformat(chosen['selected_at'])
            if selected_at.tzinfo is not None:
                selected_at = selected_at.astimezone(timezone.utc).replace(tzinfo=None)
        except (KeyError, TypeError, ValueError):
            continue
        other = by_id.get(chosen.get('generator_run_id'))
        if (selected_at <= row.created_at and other is not None and other.status == 'completed'
                and other.id in value.get('run_ids', []) and is_generator(other)
                and details(other).get('comparison_id') == parent.id):
            adopted.add(other.id)
    return adopted


def visible_run_ids(row):
    """Include chosen earlier work; exclude unchosen and competing results."""
    value = details(row)
    allowed = set(value.get('prior_run_ids', [])) if value else None
    rows = WorkspaceRun.query.with_entities(WorkspaceRun.id, WorkspaceRun.data_json, WorkspaceRun.status).filter_by(
        user_id=row.user_id, chat_thread_id=row.chat_thread_id).all()
    adopted = _adopted_run_ids(row, rows)
    return [other.id for other in rows if other.id == row.id or
            ((not details(other) or other.id in adopted) and (allowed is None or other.id in allowed))]


def can_read_run(row, other):
    if other is None or other.user_id != row.user_id or other.chat_thread_id != row.chat_thread_id:
        return False
    if other.id == row.id:
        return True
    value = details(row)
    if value and other.id not in value.get('prior_run_ids', []):
        return False
    if not details(other):
        return True
    rows = WorkspaceRun.query.with_entities(WorkspaceRun.id, WorkspaceRun.data_json, WorkspaceRun.status).filter_by(
        user_id=row.user_id, chat_thread_id=row.chat_thread_id).all()
    return other.id in _adopted_run_ids(row, rows)


def validate_generator(row):
    if is_judge(row):
        from backend.workspace import comparison_judges
        return comparison_judges.validate(row)
    if not is_generator(row):
        return
    comparison = comparison_for(row)
    if (comparison is None or not is_comparison(comparison)
            or row.id not in details(comparison)['run_ids']
            or comparison.user_id != row.user_id or comparison.chat_thread_id != row.chat_thread_id
            or comparison.status not in service.ACTIVE
            or comparison.active_chat_thread_id != row.chat_thread_id
            or comparison.deadline <= service.now()):
        raise service.WorkflowStopped('This comparison is no longer active.')


def submit(user_id, incoming):
    """Atomically admit one comparison and exactly two pending generator runs."""
    from backend.ai import model_catalog, model_settings
    from backend.util import workspace_store, conversation_context, agent_catalogue
    from backend.workspace import state, project_context
    from backend.util.db import DBMemory
    from backend.domains.legal.authority_research import catalogue

    data = {k: copy.deepcopy(v) for k, v in incoming.items() if not k.startswith('_')}
    selected = data.pop('generator_models', None)
    from backend.ai import comparison_judge
    judge_keys = data.pop('judge_models', None)
    if judge_keys is not None and (not isinstance(judge_keys, list) or not judge_keys
            or any(not isinstance(key, str) for key in judge_keys) or len(set(judge_keys)) != len(judge_keys)):
        raise ValueError('Choose one or more distinct judge models.')
    if (not isinstance(selected, list) or len(selected) != 2
            or any(not isinstance(key, str) for key in selected) or len(set(selected)) != 2):
        raise ValueError('Choose exactly two distinct generator models.')
    from backend.workspace import external_generators
    external_selected = external_generators.CHATGPT_WEB_KEY in selected
    if external_selected:
        if selected[1] != external_generators.CHATGPT_WEB_KEY:
            raise ValueError('Choose one of our models as Result A and ChatGPT (Web) as Result B.')
        model_catalog.entry(selected[0])
    else:
        for key in selected:
            model_catalog.entry(key)
    data['model_selection'] = selected[0]
    data.pop('model_settings', None)  # Caller cannot override the saved helper roles.
    existing = db.session.get(WorkspaceRun, data.get('run_id')) if data.get('run_id') else None
    if existing is not None:
        prior = json.loads(existing.data_json)
        if (not is_comparison(existing) or existing.user_id != user_id
                or existing.chat_thread_id != service.resolve_chat_identity(data)
                or details(existing)['models'] != selected
                or [j['key'] for j in details(existing).get('judges', [])] != (judge_keys or [])
                or any(prior.get(k) != data.get(k) for k in ('query', 'selected_section', 'draft_mode'))
                or prior.get('gap_plan_scope', 'auto') != data.get('gap_plan_scope', 'auto')):
            raise ValueError('The submitted comparison identifier is already in use.')
        from backend.util.prepared_retrieval import evidence_scope
        from backend.util.document_preparation import validate_snapshot
        validate_snapshot(user_id, existing.chat_thread_id, data['document_snapshot'])
        if evidence_scope(prior['document_snapshot']) != evidence_scope(data['document_snapshot']):
            raise ValueError('The submitted comparison identifier targets different documents.')
        if data.get('draft_document_id') is not None:
            document = workspace_store.document_for_chat(existing.chat_thread_id, data['draft_document_id'])
            if document.id != existing.draft_document_id:
                raise ValueError('The submitted comparison targets another Output document.')
        return existing
    judge_selection = comparison_judge.selections(judge_keys)
    settings = [model_settings.selected_model_settings(selected[0])]
    if not external_selected:
        settings.append(model_settings.selected_model_settings(selected[1]))
    comparison = service.submit(user_id, data, commit=False)
    db.session.flush()
    accepted = json.loads(comparison.data_json)
    prior_ids = visible_run_ids(comparison)
    prior_ids.remove(comparison.id)
    saved_state = state.load_state_from_memory(DBMemory(db, comparison.chat_thread_id))
    chat = db.session.get(ChatThread, comparison.chat_thread_id)
    previous = None
    for prior in WorkspaceRun.query.filter(WorkspaceRun.id.in_(prior_ids), WorkspaceRun.status == 'completed').order_by(
            WorkspaceRun.created_at.desc(), WorkspaceRun.id.desc()):
        payload = json.loads(prior.payload_json or '{}')
        if payload.get('agent_sources') or payload.get('intent_decision', {}).get('selected_files'):
            previous = prior.id
            break
    starting = {'state': copy.deepcopy(saved_state),
                'previous_workflow_id': previous,
                'turns': conversation_context.available_turns(saved_state, comparison.chat_thread_id),
                'sections': agent_catalogue.document_sections(comparison),
                'project': project_context.payload(chat.projectId) if chat.projectId else project_context.empty_payload(),
                'authority': catalogue(comparison), 'generated': agent_catalogue.generated_files(comparison),
                'date': datetime.now(timezone.utc).date().isoformat()}
    run_ids = ['wf_' + uuid.uuid4().hex for _ in selected]
    external_links = {run_ids[1]: external_generators.CHATGPT_WEB_KEY} if external_selected else {}
    judge_version = 4 if external_selected else 3
    accepted['_comparison'] = {'kind': 'comparison', 'models': selected, 'run_ids': run_ids,
                               'prior_run_ids': prior_ids, 'judges': judge_selection,
                               'judge_input_version': judge_version}
    if external_selected:
        accepted['_comparison']['external_generator'] = external_generators.CHATGPT_WEB_KEY
        accepted['_comparison']['external_generators'] = external_links
    accepted['_comparison_start'] = starting
    comparison.data_json = service.encode(accepted)
    if judge_selection:
        from backend.workspace import comparison_judge_input
        accepted['_comparison_uploads'] = comparison_judge_input.capture_uploads(comparison)
        comparison.data_json = service.encode(accepted)
    comparison.phase = 'preparing'
    for index, uid in enumerate(run_ids):
        generator_data = copy.deepcopy(accepted)
        generator_data['run_id'] = uid
        if external_selected and index == 1:
            generator_data.pop('model_settings', None)
            generator_data['model_selection'] = external_generators.model_snapshot()
            generator_link = {'kind': 'generator', 'comparison_id': comparison.id,
                              'prior_run_ids': prior_ids, 'judge_input_version': judge_version,
                              'generator_kind': external_generators.CHATGPT_WEB_KEY}
        else:
            table, selection = settings[index]
            generator_data.update(model_settings=table, model_selection=selection)
            generator_link = {'kind': 'generator', 'comparison_id': comparison.id,
                              'prior_run_ids': prior_ids, 'judge_input_version': judge_version}
        generator_data.pop('_comparison_start')
        generator_data.pop('_comparison_uploads', None)
        generator_data['_comparison'] = generator_link
        db.session.add(WorkspaceRun(id=uid, user_id=user_id, chat_thread_id=comparison.chat_thread_id,
            active_chat_thread_id=None, draft_document_id=comparison.draft_document_id,
            base_draft_version=comparison.base_draft_version, draft_hash=comparison.draft_hash,
            data_json=service.encode(generator_data), status='pending', phase='preparing',
            evidence_budget=comparison.evidence_budget, dispatch_pending=False,
            created_at=comparison.created_at, updated_at=comparison.updated_at,
            last_progress_at=comparison.last_progress_at, deadline=comparison.deadline))
    if judge_selection:
        from backend.workspace import comparison_judges
        comparison_judges.add_runs(comparison)
    db.session.commit()
    return comparison


def dispatch(row, *, task_id=None, recover=False):
    """Deliver preparation once, then let both saved generator runs advance."""
    from backend.agent_tasks import dispatch as dispatch_generator
    if json.loads(row.payload_json or '{}').get('comparison_started'):
        refresh(row)
        if row.status in service.ACTIVE:
            for generator in generators(row):
                if generator.status == 'running':
                    dispatch_generator(generator, recover=recover)
            from backend.workspace import comparison_judges
            for judge in comparison_judges.judges(row):
                if judge.status == 'running':
                    comparison_judges.dispatch(judge, recover=recover)
        return True
    service.check_failure(row)
    if row.status != 'running' or row.lease_token or not row.dispatch_pending:
        return False
    task_id = task_id or row.expected_task_id
    if not task_id or task_id != row.expected_task_id:
        return False
    if recover and row.updated_at > service.now() - timedelta(seconds=30):
        return False
    try:
        start.apply_async(args=[row.id], task_id=task_id, retry=False,
                          link_error=prompt_task_failed.s())
    except Exception:
        current_app.logger.exception('Comparison preparation delivery failed; saved SQL work remains pending')
        return False
    return True


@shared_task(**TASK_OPTIONS)
def start(self, comparison_id):
    token = claim_workflow(comparison_id, task_id=self.request.id)
    if not token:
        return {'stale': True}
    from backend.agent_tasks import initialize, dispatch as dispatch_generator
    from backend.util.task_analytics import task_llm_usage_scope, LLM_USAGE_CHAT
    row = db.session.get(WorkspaceRun, comparison_id)
    try:
        with service.execution(row.id, token), task_llm_usage_scope(row.chat_thread_id, LLM_USAGE_CHAT):
            initialize(row)
            lock_comparison(row)
            row = locked_workflow(row.id, token)
            payload = json.loads(row.payload_json)
            accepted = json.loads(row.data_json)
            for generator in generators(row):
                if is_external_generator(generator):
                    generator.payload_json = None
                    generator.status, generator.phase = 'running', 'external'
                else:
                    generator.payload_json = service.encode(copy.deepcopy(payload))
                    data = json.loads(generator.data_json)
                    data['_conversation_context'] = payload['agent_context']['conversation']
                    data['_comparison_turns'] = accepted['_comparison_start']['turns']
                    generator.data_json = service.encode(data)
                    generator.status, generator.phase = 'running', 'agent'
                service.prepare_agent_dispatch(generator)
            payload['comparison_started'] = True
            row.payload_json = service.encode(payload)
            row.phase = 'generators'
            row.lease_token = row.lease_until = None
            row.expected_task_id = None
            row.dispatch_pending = False
            row.updated_at = row.last_progress_at = service.now()
            db.session.commit()
        for generator in generators(row):
            dispatch_generator(generator)
        return {'started': True}
    except Exception as exc:
        db.session.rollback()
        lock_comparison(row)
        stop_owned_workflow(comparison_id, token, str(exc))
        raise


def refresh(row):
    """Save aggregate progress without treating it as permission to publish."""
    from backend.workspace import comparison_judges
    lock_comparison(row)
    row = WorkspaceRun.query.filter_by(id=row.id).populate_existing().with_for_update().one()
    if row.status in ('cancelled', 'completed'):
        db.session.commit()
        return row
    runs = generators(row)
    if not json.loads(row.payload_json or '{}').get('comparison_started'):
        db.session.commit()
        return row
    if all(g.status == 'completed' for g in runs):
        if has_external_generator(row) and not details(row).get('selection'):
            try:
                with db.session.begin_nested():
                    row = _adopt_generator(row, runs[0].id, automatic=True, allow_running=True)
            except DecisionConflict as exc:
                row = WorkspaceRun.query.filter_by(id=row.id).populate_existing().with_for_update().one()
                row.status, row.phase = 'failed', 'finalize'
                row.active_chat_thread_id = None
                row.error_message = exc.payload.get('msg') or str(exc)
                row.result_json = service.encode({
                    'generators_completed': True, 'run_ids': [g.id for g in runs],
                    'auto_adoption_error': exc.payload})
                row.updated_at = row.last_progress_at = service.now()
                db.session.commit()
                return row
        comparison_judges.activate(row)
        judge_runs = comparison_judges.judges(row)
        if any(j.status == 'running' for j in judge_runs):
            row.status, row.phase = 'running', 'judging'
        else:
            row.status = 'failed' if any(j.status != 'completed' for j in judge_runs) else 'completed'
            row.active_chat_thread_id = None
            row.phase = 'finalize'
        row.result_json = service.encode({'generators_completed': True,
            'run_ids': [g.id for g in runs], 'judges_completed': all(j.status == 'completed' for j in judge_runs)})
    elif any(g.status in ('running', 'pending') for g in runs):
        row.status, row.phase = 'running', 'generators'
    elif any(g.status == 'awaiting_user_confirmation' for g in runs):
        row.status, row.phase = 'awaiting_user_confirmation', 'confirm'
    else:
        row.status, row.phase, row.active_chat_thread_id = 'failed', 'finalize', None
    row.updated_at = service.now()
    row.last_progress_at = max(g.last_progress_at for g in [*runs, *comparison_judges.judges(row)])
    db.session.commit()
    return row


def refresh_for_generator(row):
    if is_generator(row) or is_judge(row):
        refresh(comparison_for(row))


def check_failure(row):
    if row.status in service.ACTIVE:
        if row.deadline <= service.now():
            stop(row, 'The comparison reached its request deadline.')
        else:
            for generator in generators(row):
                service.check_failure(generator)
            from backend.workspace import comparison_judges
            for judge in comparison_judges.judges(row):
                if judge.status == 'running':
                    service.check_failure(judge)
            refresh(row)
    return row


def status(row):
    check_failure(row)
    from backend.workspace import comparison_judges
    return {'run_id': row.id, 'comparison': True, 'status': row.status, 'phase': row.phase,
            'ready': row.status not in service.ACTIVE,
            'successful': row.status == 'completed',
            'error': row.error_message,
            'selection': details(row).get('selection'),
            'generators_completed': all(g.status == 'completed' for g in generators(row)),
            'generators': [service.status(g) for g in generators(row)],
            'judges': [comparison_judges.status(j) for j in comparison_judges.judges(row)]}


def complete_generator(row, args, step, verification, review):
    from backend.agent_tasks import check_editor_write, preflight_saved_draft
    from backend.util import working_draft, output_files, document_reading, skill_state, research_follow_up
    from backend.workspace import state as workspace_state
    comparison = comparison_for(row)
    lock_comparison(row)
    WorkspaceRun.query.filter_by(id=comparison.id).populate_existing().with_for_update().one()
    row = service.validate_execution(lock=True)
    candidate_id = working_draft.publication_target(row, args.candidate_id)
    context = json.loads(row.payload_json)['agent_context']
    draft = copy.deepcopy(context['state']['draft'])
    if candidate_id:
        saved = AgentArtifact.query.filter_by(id=candidate_id, run_id=row.id, kind='draft').first()
        if saved is None:
            raise ValueError('Completion must select this generator\'s saved draft.')
        value = json.loads(saved.content_json)
        document = service.validate_document_target(row)
        chat = db.session.get(ChatThread, row.chat_thread_id)
        if (value.get('chat_thread_id') not in (None, chat.public_id)
                or value.get('draft_document_id') not in (None, document.public_id)):
            raise ValueError('The generator draft belongs to another conversation or document.')
        check_editor_write(row, step, candidate=saved)
        draft = value['draft']
        if draft.get('format_version') == 2 and draft.get('revision_id') != saved.id:
            raise ValueError('The generator draft revision does not match its saved result.')
    response, _, _ = workspace_state.finalize_llm_response_for_display(
        args.response, {**copy.deepcopy(context['state']), 'draft': draft}, None, verify_citations=False)
    if not response.strip():
        raise ValueError('The generator returned an empty response.')
    lock_comparison(row)
    WorkspaceRun.query.filter_by(id=comparison.id).populate_existing().with_for_update().one()
    row = service.validate_execution(lock=True)
    candidate_id = working_draft.publication_target(row, candidate_id)
    saved_draft_review = preflight_saved_draft(row, args, step, candidate_id)
    withheld = bool(saved_draft_review and saved_draft_review.get('withheld'))
    from backend.util import completion_presentation
    research_application = None
    if completion_presentation.enabled(row):
        research_application = completion_presentation.prepare(
            row, args, response, candidate_id, draft if candidate_id else None, withheld=withheld)
    else:
        response += research_follow_up.completion_text(row)
    response += document_reading.completion_text(row, json.loads(row.data_json)['document_snapshot'])
    if research_application is not None:
        research_application['published_response_digest'] = service.fingerprint(response)
    files = output_files.resolve_output_files(row, args.output_file_ids, verification=verification)
    completion = {}
    if details(row).get('judge_input_version') == 3:
        decision = (AgentStep.query.filter_by(run_id=row.id, kind='model', state='ready')
                    .filter(AgentStep.sequence < step.sequence).order_by(AgentStep.sequence.desc()).first())
        calls = json.loads(decision.result_json).get('output', []) if decision else []
        prompt = AgentArtifact.query.filter_by(run_id=row.id, step_id=decision.id,
            kind='completion_prompt').first() if decision else None
        if prompt is None or not any(c.get('name') == 'complete_task' and c.get('call_id') == step.call_id for c in calls):
            raise ValueError('The successful completion must have its own captured model prompt.')
        completion['completion_prompt_id'] = prompt.id
    result = {'response': response, 'text': None if withheld else draft,
              'candidate_id': candidate_id, 'output_files': files, 'file_verification': verification,
              'citation_review': review, 'comparison_id': comparison.id, **completion}
    if saved_draft_review:
        result['draft_review'] = saved_draft_review
    if research_application is not None:
        result['research_application'] = research_application
    if withheld:
        result.update(error_code='draft_withheld',
                      error_message=saved_draft_review.get('summary') or 'Draft withheld because required evidence is missing.')
    row.result_json = service.encode(result)
    row.status, row.phase = ('failed' if withheld else 'completed'), 'finalize'
    row.lease_token = row.lease_until = None
    row.dispatch_pending = False
    row.error_message = result.get('error_message')
    row.updated_at = row.last_progress_at = service.now()
    step.state, step.updated_at = 'ready', service.now()
    saved = {'saved': True, 'published': False, 'candidate_id': candidate_id,
             'output_files': files, 'file_verification': verification}
    if saved_draft_review:
        saved['draft_review'] = saved_draft_review
    if research_application is not None:
        saved['research_application'] = research_application
    step.result_json = service.encode(saved)
    step.summary_json = service.encode({'message': row.error_message or 'Generator result saved; Output unchanged.'})
    skill_state.clear(row)
    db.session.commit()
    refresh(comparison)
    if comparison.phase == 'judging':
        dispatch(comparison)


def stop(row, message=None, *, cancelled=False):
    """Stop all unfinished work in one transaction, retaining completed results."""
    from celery import current_app as celery_app
    row = comparison_for(row)
    lock_comparison(row)
    row = WorkspaceRun.query.filter_by(id=row.id).populate_existing().with_for_update().one()
    if row.status in ('cancelled', 'completed'):
        db.session.commit()
        return
    task_ids = []
    from backend.workspace import comparison_judges
    for run in [row, *generators(row), *comparison_judges.judges(row)]:
        run = WorkspaceRun.query.filter_by(id=run.id).populate_existing().with_for_update().one()
        if run is not row and run.status == 'completed':
            continue
        if run.expected_task_id:
            task_ids.append(run.expected_task_id)
        run.status, run.phase = ('cancelled' if cancelled else 'failed'), 'finalize'
        run.active_chat_thread_id = None
        run.lease_token = run.lease_until = None
        run.dispatch_pending = False
        run.updated_at = service.now()
        run.error_message = message
        AgentStep.query.filter_by(run_id=run.id).filter(AgentStep.state.in_(('queued', 'running', 'waiting'))).update(
            {'state': 'cancelled' if cancelled else 'failed', 'summary_json': service.encode({'message': message or 'Comparison stopped.'})}, synchronize_session='fetch')
    db.session.commit()
    for uid in task_ids:
        try:
            celery_app.control.revoke(uid)
        except Exception:
            current_app.logger.warning('Could not revoke comparison task; SQL ownership already invalidated')


def stop_generator(row, message=None, *, cancelled=False, error_code=None, lease_token=None):
    """Fail/cancel only one generator while preserving a completed sibling."""
    comparison = comparison_for(row)
    if comparison is None or not is_generator(row):
        return
    lock_comparison(comparison)
    WorkspaceRun.query.filter_by(id=comparison.id).populate_existing().with_for_update().one()
    row = WorkspaceRun.query.filter_by(id=row.id).populate_existing().with_for_update().one()
    if lease_token is not None and (row.lease_token != lease_token or not row.lease_until
                                    or row.lease_until <= service.now()):
        db.session.rollback()
        return
    if row.status not in service.ACTIVE:
        db.session.commit()
        return
    row.status, row.phase = ('cancelled' if cancelled else 'failed'), 'finalize'
    row.error_message = message
    result = ({'cancelled': True, 'response': 'Request cancelled.'} if cancelled else
              {'error': True, 'error_message': message,
               'response': message or 'Request failed. Click Retry to resume saved work.'})
    if error_code:
        result['error_code'] = error_code
    if is_external_generator(row):
        from backend.workspace.external_generators import capture_state
        result.update(external_generator='chatgpt-web')
        if (capture_state(row) or {}).get('user_key') and not cancelled:
            result['capture_outcome'] = 'capture_failed'
    row.result_json = service.encode(result)
    row.lease_token = row.lease_until = None
    row.dispatch_pending = False
    now = service.now()
    row.updated_at = now
    reason = message or ('Request cancelled.' if cancelled else 'Request failed. Click Retry to resume saved work.')
    for step in AgentStep.query.filter_by(run_id=row.id).filter(AgentStep.state.in_(('queued', 'running', 'waiting'))):
        step.state, step.updated_at = ('cancelled' if cancelled else 'failed'), now
        details = bool(json.loads(step.result_json or '{}').get('diagnostics'))
        step.summary_json = service.encode({'message': reason, **({'error': not cancelled, 'has_error_details': True} if details else {})})
    db.session.commit()
    refresh_for_generator(row)


def retry_generator(row):
    from backend.workspace.project_access import lock_project
    comparison = comparison_for(row)
    if not is_generator(row):
        raise ValueError('Select the failed generator to retry.')
    if not json.loads(comparison.payload_json or '{}').get('comparison_started'):
        raise ValueError('Retry comparison preparation before retrying a generator.')
    chat = db.session.get(ChatThread, row.chat_thread_id)
    lock_project(chat.projectId, row.user_id)
    service.lock_publication_chat(row.chat_thread_id)
    comparison = WorkspaceRun.query.filter_by(id=comparison.id).populate_existing().with_for_update().one()
    row = WorkspaceRun.query.filter_by(id=row.id).populate_existing().with_for_update().one()
    if comparison.status == 'cancelled' or row.status != 'failed':
        raise ValueError('Only a failed generator in a non-cancelled comparison can be retried.')
    if json.loads(row.result_json or '{}').get('error_code') == 'draft_withheld':
        raise ValueError('Send a new request with the missing evidence to produce this draft.')
    if is_external_generator(row):
        from backend.workspace.external_generators import retry_mode
        if retry_mode(row) == 'blocked':
            raise ValueError('Workspace cannot safely retry because it could not verify the submitted ChatGPT turn.')
    active = WorkspaceRun.query.filter_by(active_chat_thread_id=row.chat_thread_id).first()
    if active is not None and active.id != comparison.id:
        raise ValueError('Another request is active in this conversation.')
    from backend.util.document_preparation import validate_snapshot
    validate_snapshot(row.user_id, row.chat_thread_id, json.loads(row.data_json)['document_snapshot'])
    service.validate_document_target(row, check_version=True)
    if service.fingerprint(service.draft_value(row.chat_thread_id)) != row.draft_hash:
        raise ValueError('Output changed. Submit a new comparison against the current Output.')
    deadline = service.now() + timedelta(seconds=int(current_app.config.get('WORKSPACE_REQUEST_SECONDS', 21600)))
    comparison.status, comparison.phase = 'running', 'generators'
    comparison.active_chat_thread_id = row.chat_thread_id
    comparison.deadline = max(comparison.deadline, deadline)
    retry_phase = 'external' if is_external_generator(row) else 'agent'
    row.status, row.phase, row.result_json, row.error_message = 'running', retry_phase, None, None
    row.deadline, row.last_progress_at = deadline, service.now()
    service.reset_completion_rejection(row)
    from backend.util.tool_errors import retry_result
    for step in AgentStep.query.filter_by(run_id=row.id).filter(AgentStep.state.in_(('failed', 'running'))):
        step.state, step.summary_json = 'queued', None
        step.result_json = None if is_external_generator(row) else retry_result(step.result_json)
    service.prepare_agent_dispatch(row)
    db.session.commit()


def retry_preparation(row):
    """Recover setup only; completed generators must never be regenerated here."""
    from backend.workspace.project_access import lock_project
    from backend.util.document_preparation import validate_snapshot
    chat = db.session.get(ChatThread, row.chat_thread_id)
    lock_project(chat.projectId, row.user_id)
    service.lock_publication_chat(row.chat_thread_id)
    row = WorkspaceRun.query.filter_by(id=row.id).populate_existing().with_for_update().one()
    if row.status != 'failed' or json.loads(row.payload_json or '{}').get('comparison_started'):
        raise ValueError('Select the failed generator to retry; preparation is not awaiting retry.')
    if WorkspaceRun.query.filter_by(active_chat_thread_id=row.chat_thread_id).first():
        raise ValueError('Another request is active in this conversation.')
    validate_snapshot(row.user_id, row.chat_thread_id, json.loads(row.data_json)['document_snapshot'])
    service.validate_document_target(row, check_version=True)
    if service.fingerprint(service.draft_value(row.chat_thread_id)) != row.draft_hash:
        raise ValueError('Output changed. Submit a new comparison.')
    row.status, row.phase, row.active_chat_thread_id = 'running', 'preparing', row.chat_thread_id
    row.deadline = service.now() + timedelta(seconds=int(current_app.config.get('WORKSPACE_REQUEST_SECONDS', 21600)))
    row.last_progress_at = service.now()
    row.error_message = row.result_json = None
    service.prepare_agent_dispatch(row)
    for generator in generators(row):
        generator.status, generator.phase = 'pending', 'preparing'
        generator.deadline, generator.last_progress_at = row.deadline, service.now()
        generator.error_message = None
    db.session.commit()
