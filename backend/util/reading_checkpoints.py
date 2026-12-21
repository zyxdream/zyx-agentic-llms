"""Receipt and review bookkeeping for reading sessions, independent of source coverage."""
import json
import uuid

from sqlalchemy.orm import load_only

from backend.models import AgentArtifact, AgentStep
from backend.util import workspace_service as service
from backend.util import document_reading as reading
from backend.util.tool_errors import controller_output

OBSERVATION_TOOLS = frozenset({
    'read_documents', 'read_sources', 'search_sources', 'lookup_authorities',
    'lookup_courtlistener_citations',
    'search_legal_sources', 'read_authority', 'web_search', 'analyze_material',
    'python_run',
})
REVIEW = 'reading_notes_review'


def tool_observation(row, step, result):
    if step.name not in OBSERVATION_TOOLS or not reading.sessions(row):
        return None
    try:
        args = json.loads(step.arguments_json or '{}')
        args = json.loads(args['raw']) if isinstance(args, dict) and 'raw' in args else args
    except (TypeError, ValueError):
        args = {}  # Invalid calls still produce inspectable failure observations.
    if not isinstance(args, dict):
        args = {}
    if step.name == 'read_documents' and args.get('action') == 'status':
        return None
    if step.name == 'read_sources' and args.get('artifact_id'):
        artifact = service.db.session.get(AgentArtifact, args['artifact_id'])
        if artifact and artifact.run_id == row.id and artifact.kind in {
                reading.NOTES, reading.NOTE, REVIEW, reading.SESSION, reading.CURSOR, 'reading_report', 'passage_catalogue', 'source_expansion'}:
            return None
    return {'observation_id': step.id, 'operation': step.name,
            'references': result.get('references', []),
            'artifact_id': result.get('artifact_id'),
            'material_references': {k: result[k] for k in
                ('research_id', 'source_artifact_id', 'passage_artifact_id', 'target') if k in result},
            'error': bool(result.get('error'))}


def activity(row):
    """Legacy observations are conservative; new receipts require exact returned bodies."""
    found = reading.records(row, reading.SESSION)
    if not found:
        return {}, set(), set()
    first = (AgentStep.query.filter(AgentStep.id.in_([a.step_id for a in found]))
             .with_entities(AgentStep.sequence).order_by(AgentStep.sequence).first())[0]
    steps = (AgentStep.query.filter_by(run_id=row.id, state='ready')
             .options(load_only(AgentStep.id, AgentStep.sequence, AgentStep.kind,
                                AgentStep.name, AgentStep.summary_json))
             .order_by(AgentStep.sequence).all())
    presented, reviewed, observations = set(), set(), {}
    models = [s for s in steps if s.kind == 'model']
    for step in steps:
        summary = json.loads(step.summary_json or '{}')
        if step.kind == 'model':
            presented.update(summary.get('reading_observations', []))
        elif step.sequence >= first and step.name in OBSERVATION_TOOLS:
            info = summary.get('reading_observation')
            if info is None and 'reading_observation' not in summary:
                # Saved historical steps have no receipt ledger. Do not assert
                # their contents were reviewed, or rewrite their original JSON.
                info = tool_observation(row, step, json.loads(step.result_json or '{}'))
                next_model = next((m for m in models if m.sequence > step.sequence), None)
                if (info and next_model is not None
                        and 'reading_observations' not in json.loads(next_model.summary_json or '{}')):
                    info['historical_receipt_unconfirmed'] = True
                    presented.add(step.id)
            if info:
                observations[step.id] = dict(info, sequence=step.sequence)
    for artifact in reading.records(row, REVIEW):
        reviewed.update(json.loads(artifact.content_json).get('observation_ids', []))
    return observations, presented, reviewed


def receipts(row, items):
    observations, _, _ = activity(row)
    outputs = {i.get('call_id'): i.get('output') for i in items if i.get('type') == 'function_call_output'}
    if not outputs:
        return []
    steps = (AgentStep.query.filter_by(run_id=row.id, kind='tool', state='ready')
             .filter(AgentStep.call_id.in_(list(outputs)))
             .options(load_only(AgentStep.id, AgentStep.call_id, AgentStep.result_json)).all())
    return [s.id for s in steps if s.id in observations and outputs.get(s.call_id) == controller_output(s.result_json)]


def navigation_reference(row, observation_id):
    """Keep even a tool response without a source artifact recoverable by read_sources."""
    current = service.validate_execution(lock=True)
    if current is None or current.id != row.id:
        raise service.WorkflowStopped('Only the active worker can retain a reading observation.')
    step = AgentStep.query.filter_by(id=observation_id, run_id=row.id, kind='tool', state='ready').one()
    uid = reading.identity(step.id, 'checkpoint-observation')
    if service.db.session.get(AgentArtifact, uid) is None:
        service.db.session.add(AgentArtifact(id=uid, run_id=row.id, step_id=step.id,
            kind='reading_observation', created_at=service.now(), content_json=service.encode({
                'kind': 'reading_observation', 'notice': 'Saved tool observation for navigation; not original-source reading coverage.',
                'observation_id': step.id, 'operation': step.name, 'result': json.loads(step.result_json)})))
        service.db.session.commit()
    return uid


def status(row, items):
    observations, presented, reviewed = activity(row)
    incoming = set(receipts(row, items)) - presented
    pending = presented - reviewed
    reviews = reading.records(row, REVIEW)
    last = json.loads(reviews[-1].content_json) if reviews else None
    uid, notes = reading.latest_notes(row)
    saves = [a for a in reviews if json.loads(a.content_json).get('decision') == 'save']
    def counts(ids):
        result = {}
        for oid in ids:
            name = observations.get(oid, {}).get('operation', 'historical observation')
            result[name] = result.get(name, 0) + 1
        return result
    return {'revision': notes['revision'], 'started': bool(uid), 'last_save_artifact_id': uid,
            'last_save_step_id': saves[-1].step_id if saves else None,
            'last_review': ({k: last.get(k) for k in ('kind', 'revision', 'decision', 'reason', 'step_id')}
                            if last else None),
            'received_since_review': counts(pending), 'newly_included': counts(incoming),
            'historical_receipts_unconfirmed': sum(bool(observations.get(oid, {}).get('historical_receipt_unconfirmed')) for oid in pending),
            'guidance': 'Begin useful purpose-specific notes early; related reads may be grouped. Update material findings, qualifications and unfinished checks. Activity counts do not establish substantive currency or source coverage.'}


def pending(row):
    context = json.loads(getattr(row, 'payload_json', None) or '{}').get('agent_context') or {}
    return context.get('reading_notes_checkpoint')


def require_checkpoint(row, through):
    observations, presented, reviewed = activity(row)
    affected = sorted(oid for oid in presented - reviewed if observations.get(oid, {}).get('sequence', through + 1) <= through)
    if not affected:
        return None
    existing = pending(row)
    if existing:
        return existing
    _, notes = reading.latest_notes(row)
    value = {'checkpoint_id': str(uuid.uuid4()), 'revision': notes['revision'],
             'observation_ids': affected, 'through_sequence': through,
             'message': 'Before replacing relevant history, save useful reading notes or confirm no update is needed with a reason. Confirmation does not replace starting notes when useful observations exist.'}
    from backend.util.agent_context import _save
    _save(row, 'reading_notes_checkpoint', value)
    return value


def decision_context(ops):
    # Only observations supplied to the controller that actually requested this
    # operation are eligible. A later worker must not credit unseen results.
    model = (AgentStep.query.filter_by(run_id=ops.row.id, kind='model', state='ready')
             .filter(AgentStep.sequence < ops.step.sequence).order_by(AgentStep.sequence.desc()).first())
    summary = json.loads(model.summary_json or '{}') if model else {}
    observations, presented, reviewed = activity(ops.row)
    considered = (presented | set(summary.get('reading_observations', []))) - reviewed
    return sorted(considered & observations.keys()), summary.get('reading_checkpoint_id')


def review(ops, *, decision, reason='', checkpoint_id=None, expected_revision=None):
    service.validate_execution(lock=True)
    for uid, _ in reading.sessions(ops.row):
        reading.checked_session(ops, uid)
    _, notes = reading.latest_notes(ops.row)
    revision = notes['revision'] if expected_revision is None else expected_revision
    current = pending(ops.row)
    considered, received_checkpoint = decision_context(ops)
    if checkpoint_id is not None:
        if (not current or current['checkpoint_id'] != checkpoint_id
                or received_checkpoint != checkpoint_id or current['revision'] != revision
                or notes['revision'] != revision):
            raise ValueError('Reading notes checkpoint or revision is stale. Use the pending checkpoint and latest notes.')
    elif current:
        if received_checkpoint != current['checkpoint_id'] or current['revision'] != revision:
            raise ValueError('Save must answer the pending reading notes checkpoint at its expected revision.')
    value = {'kind': REVIEW, 'decision': decision, 'revision': revision + (decision == 'save'),
             'reason': reason, 'observation_ids': considered, 'step_id': ops.step.id,
             'checkpoint_id': current['checkpoint_id'] if current else None,
             'checkpoint_request': current}
    uid = ops.save(REVIEW, value, artifact_id=reading.identity(ops.step.id, 'review'))
    if current:
        payload = json.loads(ops.row.payload_json)
        payload['agent_context'].pop('reading_notes_checkpoint', None)
        ops.row.payload_json = service.encode(payload)
    return {'kind': REVIEW, 'artifact_id': uid, 'revision': revision,
            'message': 'Review decision recorded; this is not proof of comprehension or verification.'}
