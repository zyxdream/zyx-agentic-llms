"""Saved, independent judge work over completed comparison results.

Each worker executes at most one provider call. SQL owns the input, call order,
results and retry state; judging never publishes a document or conversation turn.
"""
import copy
import json
import uuid
from datetime import timedelta

from celery import shared_task
from flask import current_app

from backend.database import db
from backend.models import AgentArtifact, AgentStep, WorkspaceRun
from backend.util import workspace_service as service
from backend.workspace.execution import TASK_OPTIONS, claim_workflow, locked_workflow, prompt_task_failed


def selected(row):
    from backend.workspace.comparisons import details
    return details(row).get('judges', [])


def is_judge(row):
    from backend.workspace.comparisons import details
    return details(row).get('kind') == 'judge'


def judges(row):
    from backend.workspace.comparisons import details
    return [db.session.get(WorkspaceRun, uid) for uid in details(row).get('judge_ids', [])]


def add_runs(comparison):
    """Called inside admission's transaction, before any job can be sent."""
    accepted = json.loads(comparison.data_json)
    ids = []
    for selection in selected(comparison):
        uid = 'wf_' + uuid.uuid4().hex
        ids.append(uid)
        data = {key: copy.deepcopy(accepted[key]) for key in
                ('query', 'document_snapshot', 'conversation_id', 'chat_thread_id', 'draft_document_id')
                if key in accepted}
        data.update(user_id=comparison.user_id, judge_selection=selection,
                    _comparison={'kind': 'judge', 'comparison_id': comparison.id,
                                 'reverse_policy': 'close_results'})
        db.session.add(WorkspaceRun(id=uid, user_id=comparison.user_id,
            chat_thread_id=comparison.chat_thread_id, active_chat_thread_id=None,
            draft_document_id=comparison.draft_document_id,
            base_draft_version=comparison.base_draft_version, draft_hash=comparison.draft_hash,
            data_json=service.encode(data), status='pending', phase='judging',
            evidence_budget=comparison.evidence_budget, dispatch_pending=False,
            created_at=comparison.created_at, updated_at=comparison.updated_at,
            last_progress_at=comparison.last_progress_at, deadline=comparison.deadline))
    accepted['_comparison']['judge_ids'] = ids
    comparison.data_json = service.encode(accepted)


def activate(comparison):
    """Start only pending judges, while the comparison lock is held."""
    for row in judges(comparison):
        if row.status == 'pending':
            row.status, row.phase = 'running', 'judging'
            row.last_progress_at = service.now()
            service.prepare_agent_dispatch(row)


def validate(row):
    from backend.workspace import comparisons
    comparison = comparisons.comparison_for(row)
    if (not is_judge(row) or comparison is None
            or row.id not in comparisons.details(comparison).get('judge_ids', [])
            or comparison.user_id != row.user_id or comparison.chat_thread_id != row.chat_thread_id
            or comparison.status not in service.ACTIVE
            or comparison.active_chat_thread_id != row.chat_thread_id
            or comparison.deadline <= service.now()
            or not all(g.status == 'completed' for g in comparisons.generators(comparison))):
        raise service.WorkflowStopped('This comparison is no longer ready for judging.')


def calls(row):
    return AgentStep.query.filter_by(run_id=row.id, name='judge_comparison').order_by(AgentStep.sequence).all()


def _step(row, kind, name, **values):
    latest = db.session.query(db.func.max(AgentStep.sequence)).filter_by(run_id=row.id).scalar() or 0
    step = AgentStep(id=str(uuid.uuid4()), run_id=row.id, sequence=latest + 1,
                     kind=kind, name=name, arguments_json='{}', state='queued',
                     created_at=service.now(), updated_at=service.now(), **values)
    db.session.add(step)
    db.session.flush()
    return step


def _error(step, message, **details):
    step.state, step.updated_at = 'failed', service.now()
    step.summary_json = service.encode({'message': message, **details})


def _add_call(row, evidence, scope, reverse=False, fallback=None):
    from backend.ai import comparison_judge as provider
    call_id = scope + ('-reversed' if reverse else '-original')
    existing = AgentStep.query.filter_by(run_id=row.id, call_id=call_id, name='judge_comparison').first()
    if existing:
        return existing
    selection = json.loads(row.data_json)['judge_selection']
    prepared = provider.prepare(evidence, selection, scope=scope, reverse=reverse)
    step = _step(row, 'model', 'judge_comparison', call_id=call_id)
    arguments = {'scope': scope, 'reverse': reverse, 'prepared': prepared}
    if fallback is not None:
        arguments['fallback'] = copy.deepcopy(fallback)
    step.arguments_json = service.encode(arguments)
    if prepared['tokens'] > prepared['budget']:
        _error(step, 'This comparison exceeds the judge input limit.',
               tokens=prepared['tokens'], budget=prepared['budget'])
    return step


def _has_output(evidence):
    return any(result.get('output') is not None or result.get('generated_files')
               for result in evidence['results'])


def _is_black_box(evidence):
    return isinstance(evidence, dict) and evidence.get('format_version') == 4


def _response_fallback_metadata(evidence):
    omitted = []
    for label, result in zip(('A', 'B'), evidence.get('results', [])):
        output = result.get('output')
        files = result.get('generated_files') or []
        names = []
        for item in files:
            if isinstance(item, dict):
                name = item.get('filename') or item.get('name') or 'generated file'
                names.append(str(name))
        entry = {
            'label': label,
            'generator_run_id': result.get('generator_run_id'),
            'output_omitted': output is not None,
            'generated_files_omitted': names,
        }
        if isinstance(output, dict) and isinstance(output.get('title'), str) and output['title'].strip():
            entry['output_title'] = output['title'].strip()
        omitted.append(entry)
    return {
        'used': True,
        'compared_scope': 'response',
        'reason': 'combined_deliverable_exceeds_judge_limit',
        'message': ('The complete deliverable package was too large for the judge context window. '
                    'Only the final responses from both models were compared; outputs and generated '
                    'files were omitted.'),
        'omitted': omitted,
    }


def _response_fallback(row, evidence, combined):
    previous = json.loads(combined.summary_json or '{}')
    metadata = _response_fallback_metadata(evidence)
    combined.state = 'superseded'
    summary = {'message': metadata['message'], 'fallback': copy.deepcopy(metadata)}
    for key in ('tokens', 'budget'):
        if key in previous:
            summary[key] = previous[key]
    combined.summary_json = service.encode(summary)
    return _add_call(row, evidence, 'response', fallback=metadata)


def _first_call(row, evidence):
    if _is_black_box(evidence):
        combined = _add_call(row, evidence, 'combined')
        if combined.state == 'failed':
            return _response_fallback(row, evidence, combined)
        return combined
    first = _add_call(row, evidence, 'combined' if _has_output(evidence) else 'response')
    if first.state == 'failed' and json.loads(first.arguments_json)['scope'] == 'combined':
        _split(row, evidence, first)
    return first


def _split(row, evidence, combined):
    if _is_black_box(evidence):
        raise ValueError('Black-box comparisons use the response-only fallback, not response/output splitting.')
    combined.state = 'superseded'
    combined.summary_json = service.encode({'message':
        'The combined input exceeds the judge limit; comparing responses and Outputs separately.'})
    _add_call(row, evidence, 'response')
    if _has_output(evidence):
        _add_call(row, evidence, 'output')


def _input(row):
    saved = AgentArtifact.query.filter_by(run_id=row.id, kind='judge_input').first()
    if saved:
        return json.loads(saved.content_json)
    from backend.workspace import comparison_judge_input, comparisons
    step = AgentStep.query.filter_by(run_id=row.id, name='assemble_judge_input').first()
    if step is None:
        step = _step(row, 'tool', 'assemble_judge_input')
    step.state = 'running'
    db.session.commit()
    evidence = comparison_judge_input.build(comparisons.comparison_for(row))
    comparisons.lock_comparison(row)
    service.validate_execution(lock=True)
    db.session.add(AgentArtifact(id=str(uuid.uuid4()), run_id=row.id, step_id=step.id,
        # Preserve context field order across the first call and later reloads.
        kind='judge_input', content_json=json.dumps(evidence, ensure_ascii=False), created_at=service.now()))
    step.state, step.updated_at = 'ready', service.now()
    step.result_json = service.encode({'saved': True})
    _first_call(row, evidence)
    db.session.commit()
    return evidence


def _save_result(step, result):
    data = json.loads(step.arguments_json)
    mapping = data['prepared']['mapping']
    value = copy.deepcopy(result)
    choice = value['choice']
    if choice not in ('A', 'B', 'tie', 'insufficient_evidence'):
        raise ValueError('The judge returned an invalid comparison choice.')
    if value.get('difference_tier') not in (
            'identical', 'very_similar', 'moderately_different', 'significantly_different'):
        raise ValueError('The judge returned an invalid degree of difference.')
    value['preferred_generator_run_id'] = mapping.get(choice)
    step.result_json = service.encode(value)
    step.state, step.updated_at, step.summary_json = 'ready', service.now(), None


def _continue(row):
    """Save the next task together with the preceding result."""
    pending = any(step.state == 'queued' for step in calls(row))
    errors = [step for step in calls(row) if step.state == 'failed']
    row.last_progress_at = row.updated_at = service.now()
    if pending:
        service.prepare_agent_dispatch(row)
    else:
        row.status = 'failed' if errors else 'completed'
        row.phase = 'finalize'
        row.lease_token = row.lease_until = None
        row.dispatch_pending = False
        row.expected_task_id = None
        row.error_message = 'Some judge comparisons failed. Retry resumes only failed work.' if errors else None
    fallback = None
    for step in calls(row):
        args = json.loads(step.arguments_json)
        if isinstance(args.get('fallback'), dict):
            fallback = copy.deepcopy(args['fallback'])
            break
    payload = {'results': [json.loads(step.result_json) for step in calls(row)
                           if step.state == 'ready']}
    if fallback is not None:
        payload['fallback'] = fallback
    row.result_json = service.encode(payload)
    db.session.commit()
    from backend.workspace import comparisons
    comparisons.refresh(comparisons.comparison_for(row))
    if pending:
        dispatch(row)
    return {'continued': True} if pending else {row.status: True}


def _should_reverse(row, args, result):
    if args['reverse']:
        return False
    policy = json.loads(row.data_json)['_comparison'].get('reverse_policy')
    if policy == 'close_results':
        if result['choice'] == 'insufficient_evidence' or result['difference_tier'] == 'identical':
            return False
        return result['choice'] == 'tie' or result['difference_tier'] == 'very_similar'
    # Preserve the admitted behavior of saved judge runs without the new policy.
    prepared = args['prepared']
    return prepared['tokens'] >= .8 * prepared['budget']


@shared_task(**TASK_OPTIONS)
def advance(self, judge_id):
    token = claim_workflow(judge_id, task_id=self.request.id)
    if not token:
        return {'stale': True}
    row = db.session.get(WorkspaceRun, judge_id)
    from backend.workspace import comparisons
    from backend.ai import comparison_judge as provider
    from backend.ai.token_budget import ContextBudgetExceeded
    from backend.util.task_analytics import task_llm_usage_scope, LLM_USAGE_CHAT
    try:
        with service.execution(row.id, token), task_llm_usage_scope(row.chat_thread_id, LLM_USAGE_CHAT):
            service.before_call()
            evidence = _input(row)
            comparisons.lock_comparison(row)
            row = locked_workflow(row.id, token)
            step = next((step for step in calls(row) if step.state == 'queued'), None)
            if step is None:
                return _continue(row)
            args = json.loads(step.arguments_json)
            step.state, step.updated_at = 'running', service.now()
            db.session.commit()
            service.before_call()
            try:
                result = provider.invoke(args['prepared'], json.loads(row.data_json)['judge_selection'])
            except ContextBudgetExceeded as exc:
                comparisons.lock_comparison(row)
                row = locked_workflow(row.id, token)
                if args['scope'] == 'combined' and not args['reverse']:
                    if _is_black_box(evidence):
                        _response_fallback(row, evidence, step)
                    else:
                        _split(row, evidence, step)
                else:
                    _error(step, 'This comparison exceeds the judge input limit.',
                           tokens=exc.tokens, budget=exc.budget)
            except service.WorkflowStopped:
                raise
            except Exception as exc:
                comparisons.lock_comparison(row)
                row = locked_workflow(row.id, token)
                _error(step, 'The judge call failed or returned an invalid answer. Retry this comparison.',
                       failure_type=type(exc).__name__)
            else:
                comparisons.lock_comparison(row)
                row = locked_workflow(row.id, token)
                try:
                    _save_result(step, result)
                except (KeyError, TypeError, ValueError):
                    _error(step, 'The judge returned an invalid answer. Retry this comparison.')
                else:
                    if _should_reverse(row, args, result):
                        _add_call(row, evidence, args['scope'], reverse=True,
                                  fallback=args.get('fallback'))
            return _continue(row)
    except service.WorkflowStopped:
        db.session.rollback()
        # Cancellation/replacement already owns the state. A source-version
        # failure with a still-current lease must instead become retryable.
        current = db.session.get(WorkspaceRun, judge_id)
        if current and current.status == 'running' and current.lease_token == token:
            stop(current, 'The saved judge input is no longer available or authorized.')
        return {'stale': True}
    except Exception:
        db.session.rollback()
        current = db.session.get(WorkspaceRun, judge_id)
        if current and current.status == 'running' and current.lease_token == token:
            stop(current, 'Could not prepare or save judge work. Retry to resume saved results.')
        current_app.logger.exception('Comparison judge work failed')
        return {'failed': True}


def dispatch(row, *, task_id=None, recover=False):
    service.check_failure(row)
    task_id = task_id or row.expected_task_id
    if (row.status != 'running' or row.lease_token or not row.dispatch_pending
            or not task_id or task_id != row.expected_task_id or row.deadline <= service.now()):
        return False
    if recover:
        reserved = WorkspaceRun.query.filter_by(id=row.id, status='running', lease_token=None,
            dispatch_pending=True, expected_task_id=task_id).filter(
                WorkspaceRun.updated_at <= service.now() - timedelta(seconds=30),
                WorkspaceRun.deadline > service.now()).update({'updated_at': service.now()}, synchronize_session=False)
        db.session.commit()
        if not reserved:
            return False
    try:
        advance.apply_async(args=[row.id], task_id=task_id, retry=False, link_error=prompt_task_failed.s())
    except Exception:
        current_app.logger.exception('Judge task delivery failed; SQL delivery remains pending')
        return False
    return True


def stop(row, message=None, *, cancelled=False):
    """Fail this judge without discarding any successful calls."""
    from backend.workspace import comparisons
    comparisons.lock_comparison(row)
    row = WorkspaceRun.query.filter_by(id=row.id).populate_existing().with_for_update().one()
    if row.status not in service.ACTIVE:
        db.session.commit()
        return
    row.status, row.phase = ('cancelled' if cancelled else 'failed'), 'finalize'
    row.error_message = message
    row.lease_token = row.lease_until = None
    row.dispatch_pending = False
    row.updated_at = service.now()
    for step in AgentStep.query.filter_by(run_id=row.id).filter(AgentStep.state.in_(('running', 'queued'))):
        _error(step, message or 'Judge work stopped. Retry to resume saved results.')
        if cancelled:
            step.state = 'cancelled'
    db.session.commit()
    comparisons.refresh(comparisons.comparison_for(row))


def rerun(row, run_id):
    """Explicitly judge the same frozen input again; retain all earlier work."""
    from backend.workspace import comparisons
    from backend.util.document_preparation import validate_snapshot
    comparison = comparisons.comparison_for(row)
    comparisons.lock_comparison(comparison)
    comparison = WorkspaceRun.query.filter_by(id=comparison.id).populate_existing().with_for_update().one()
    row = WorkspaceRun.query.filter_by(id=row.id).populate_existing().with_for_update().one()
    if (not is_judge(row) or row.id not in comparisons.details(comparison).get('judge_ids', [])
            or row.user_id != comparison.user_id or row.chat_thread_id != comparison.chat_thread_id):
        raise ValueError('Judge does not belong to this comparison.')
    existing = db.session.get(WorkspaceRun, run_id)
    if existing is not None:
        if (is_judge(existing) and comparisons.details(existing).get('rerun_of') == row.id
                and existing.user_id == row.user_id and existing.chat_thread_id == row.chat_thread_id
                and existing.id in comparisons.details(comparison).get('judge_ids', [])):
            return existing
        raise ValueError('The requested run identifier is already in use.')
    if (row.status != 'completed' or comparison.status not in ('completed', 'failed')
            or comparisons.details(comparison).get('selection')
            or not comparisons.generators_completed(comparison)):
        raise ValueError('Only a completed judge in an unselected finished comparison can be rerun.')
    if WorkspaceRun.query.filter_by(active_chat_thread_id=row.chat_thread_id).first() is not None:
        raise ValueError('Another request is active in this conversation.')
    validate_snapshot(row.user_id, row.chat_thread_id, json.loads(row.data_json)['document_snapshot'])
    service.validate_document_target(comparison, check_version=True)
    saved = AgentArtifact.query.filter_by(run_id=row.id, kind='judge_input').one_or_none()
    if saved is None:
        raise ValueError('The original frozen judge input is unavailable; it will not be reconstructed.')
    now = service.now()
    deadline = now + timedelta(seconds=int(current_app.config.get('WORKSPACE_REQUEST_SECONDS', 21600)))
    data = json.loads(row.data_json)
    data['_comparison']['rerun_of'] = row.id
    fresh = WorkspaceRun(id=run_id, user_id=row.user_id, chat_thread_id=row.chat_thread_id,
        active_chat_thread_id=None, draft_document_id=row.draft_document_id,
        base_draft_version=row.base_draft_version, draft_hash=row.draft_hash,
        data_json=service.encode(data), status='running', phase='judging',
        evidence_budget=row.evidence_budget, dispatch_pending=False,
        created_at=now, updated_at=now, last_progress_at=now, deadline=deadline)
    db.session.add(fresh)
    db.session.flush()
    assembly = _step(fresh, 'tool', 'assemble_judge_input')
    assembly.state = 'ready'
    assembly.result_json = service.encode({'saved': True, 'copied_from_judge_run_id': row.id})
    db.session.add(AgentArtifact(id=str(uuid.uuid4()), run_id=fresh.id, step_id=assembly.id,
        kind='judge_input', content_json=saved.content_json, created_at=now))
    evidence = json.loads(saved.content_json)
    _first_call(fresh, evidence)
    accepted = json.loads(comparison.data_json)
    accepted['_comparison']['judge_ids'].append(fresh.id)
    comparison.data_json = service.encode(accepted)
    comparison.status, comparison.phase = 'running', 'judging'
    comparison.active_chat_thread_id = row.chat_thread_id
    comparison.deadline = max(comparison.deadline, deadline)
    service.prepare_agent_dispatch(fresh)
    db.session.commit()
    return fresh


def retry(row):
    from backend.workspace import comparisons
    comparison = comparisons.comparison_for(row)
    comparisons.lock_comparison(comparison)
    comparison = WorkspaceRun.query.filter_by(id=comparison.id).populate_existing().with_for_update().one()
    row = WorkspaceRun.query.filter_by(id=row.id).populate_existing().with_for_update().one()
    if comparison.status == 'cancelled' or row.status != 'failed':
        raise ValueError('Only failed judge work in a non-cancelled comparison can be retried.')
    active = WorkspaceRun.query.filter_by(active_chat_thread_id=row.chat_thread_id).first()
    if active is not None and active.id != comparison.id:
        raise ValueError('Another request is active in this conversation.')
    from backend.util.document_preparation import validate_snapshot
    validate_snapshot(row.user_id, row.chat_thread_id, json.loads(row.data_json)['document_snapshot'])
    service.validate_document_target(row)
    deadline = service.now() + timedelta(seconds=int(current_app.config.get('WORKSPACE_REQUEST_SECONDS', 21600)))
    row.status, row.phase, row.error_message = 'running', 'judging', None
    row.deadline, row.last_progress_at = deadline, service.now()
    comparison.status, comparison.phase = 'running', 'judging'
    comparison.active_chat_thread_id = row.chat_thread_id
    comparison.deadline = max(comparison.deadline, deadline)
    for step in AgentStep.query.filter_by(run_id=row.id, state='failed'):
        step.state, step.summary_json, step.result_json = 'queued', None, None
    service.prepare_agent_dispatch(row)
    db.session.commit()


def status(row):
    results, failed, views = [], [], []
    by_scope = {}
    fallback = None
    for step in calls(row):
        args = json.loads(step.arguments_json)
        prepared = args['prepared']
        result = json.loads(step.result_json) if step.result_json else None
        summary = json.loads(step.summary_json or '{}')
        error = summary.get('message')
        views.append({'call_id': step.call_id, 'scope': args['scope'], 'reverse': args['reverse'],
            'state': step.state, 'mapping': prepared['mapping'], 'tokens': prepared['tokens'],
            'budget': prepared['budget'], 'result': result, 'error': error,
            'failure_type': summary.get('failure_type')})
        if isinstance(args.get('fallback'), dict):
            views[-1]['fallback'] = copy.deepcopy(args['fallback'])
            if fallback is None:
                fallback = copy.deepcopy(args['fallback'])
        if 'input_token_breakdown' in prepared:
            views[-1]['input_token_breakdown'] = prepared['input_token_breakdown']
        if step.state == 'ready':
            results.append(result)
            by_scope.setdefault(args['scope'], []).append(result)
        elif step.state in ('failed', 'cancelled'):
            failed.append(step)
    def comparison_value(value):
        return (value.get('preferred_generator_run_id') or value['choice'], value['difference_tier'])
    disagreements = [scope for scope, values in by_scope.items() if len(values) == 2
                     and comparison_value(values[0]) != comparison_value(values[1])]
    scope_disagreement = False
    for reverse in (False, True):
        pair = [view['result'] for view in views if view['scope'] in ('response', 'output')
                and view['reverse'] == reverse and view['state'] == 'ready']
        if len(pair) == 2 and (pair[0].get('preferred_generator_run_id') or pair[0]['choice']) != (
                pair[1].get('preferred_generator_run_id') or pair[1]['choice']):
            scope_disagreement = True
    value = {'run_id': row.id, 'model': json.loads(row.data_json)['judge_selection'],
             'rerun_of': json.loads(row.data_json)['_comparison'].get('rerun_of'),
             'status': row.status, 'ready': row.status not in ('pending', *service.ACTIVE),
             'successful': row.status == 'completed', 'partial': bool(results) and bool(failed),
             'calls': views, 'results': results, 'error': row.error_message,
             'order_disagreement': disagreements, 'response_output_disagreement': scope_disagreement}
    if fallback is not None:
        value['fallback'] = fallback
        value['compared_scope'] = fallback.get('compared_scope')
    return value
