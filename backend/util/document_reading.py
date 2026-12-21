"""Purpose-driven original reads and immutable notes; no model calls or semantic parsing."""
import copy
import json
import uuid

from flask import current_app

from backend.database import db
from backend.models import AgentArtifact, AgentStep
from backend.ai.token_budget import estimate_text_tokens, usable_input_budget
from backend.util import workspace_service as service, source_context
from backend.util.tool_errors import controller_output

SESSION = 'reading_session'
CURSOR = 'reading_cursor'
PAGE = 'reading_page'
NOTES = 'reading_notes'
NOTE = 'reading_note'
READ_TOOLS = ('read_documents', 'read_sources')


def identity(seed, label):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, str(seed) + ':' + label))


def records(row, kind):
    return (AgentArtifact.query.join(AgentStep, AgentStep.id == AgentArtifact.step_id)
            .filter(AgentArtifact.run_id == row.id, AgentArtifact.kind == kind)
            .order_by(AgentStep.sequence, AgentArtifact.id).all())


def sessions(row):
    return [(a.id, json.loads(a.content_json)) for a in records(row, SESSION)]


def latest_notes(row):
    found = (AgentArtifact.query.join(AgentStep, AgentStep.id == AgentArtifact.step_id)
             .filter(AgentArtifact.run_id == row.id, AgentArtifact.kind == NOTES)
             .order_by(AgentStep.sequence.desc(), AgentArtifact.id.desc()).first())
    if found is None:
        return None, {'revision': 0, 'brief': '', 'open_questions': [], 'entry_ids': []}
    return found.id, json.loads(found.content_json)


def notes_context(row):
    uid, notes = latest_notes(row)
    if uid is None:
        # The session identity remains recoverable even before a first note.
        ids = [uid for uid, _ in sessions(row)]
        return {'reading_ids': ids, 'revision': 0, 'message': 'No purpose-specific notes recorded yet.'} if ids else None
    return {key: notes[key] for key in ('revision', 'brief', 'open_questions')} | {
        'artifact_id': uid, 'reading_ids': [uid for uid, _ in sessions(row)],
        'detail_count': len(notes['entry_ids']),
        'notice': 'Controller-authored working notes, not original evidence. Compaction cannot update this record.'}


def merge(spans):
    result = []
    for span in sorted(spans, key=lambda x: (x['start'], x['end'])):
        a, b = span['start'], span['end']
        if a >= b:
            continue
        if result and a <= result[-1]['end']:
            result[-1]['end'] = max(b, result[-1]['end'])
        else:
            result.append({'start': a, 'end': b})
    return result


def subtract(scope, covered):
    result = []
    for span in merge(scope):
        pos = span['start']
        for hit in merge(covered):
            if hit['end'] <= pos or hit['start'] >= span['end']:
                continue
            if hit['start'] > pos:
                result.append({'start': pos, 'end': hit['start']})
            pos = max(pos, min(hit['end'], span['end']))
        if pos < span['end']:
            result.append({'start': pos, 'end': span['end']})
    return result


def references(result):
    if result.get('kind') != 'source' or result.get('error'):
        return []
    return [{k: r[k] for k in ('file_id', 'prepared_artifact_id', 'start', 'end')}
            for r in result.get('references', [])
            if all(k in r for k in ('file_id', 'prepared_artifact_id', 'start', 'end'))]


def presented_calls(row, items):
    """Only complete controller-visible results supplied to a successful request count."""
    observations = {i.get('call_id'): i.get('output') for i in items
                    if i.get('type') == 'function_call_output' and isinstance(i.get('output'), str)}
    if not observations:
        return []
    rows = AgentStep.query.filter(AgentStep.run_id == row.id, AgentStep.kind == 'tool',
        AgentStep.state == 'ready', AgentStep.name.in_(READ_TOOLS),
        AgentStep.call_id.in_(list(observations))).all()
    return [s.call_id for s in rows if observations[s.call_id] == controller_output(s.result_json)
            and references(json.loads(s.result_json or '{}'))]


def coverage_events(row):
    summaries = AgentStep.query.filter_by(run_id=row.id, state='ready').with_entities(
        AgentStep.kind, AgentStep.name, AgentStep.call_id, AgentStep.summary_json).all()
    seen = {cid for kind, _, _, raw in summaries if kind == 'model'
            for cid in json.loads(raw or '{}').get('presented_source_calls', [])}
    returned, presented = {}, {}
    for kind, name, cid, raw in summaries:
        if kind != 'tool' or name not in READ_TOOLS:
            continue
        for ref in json.loads(raw or '{}').get('source_references', []):
            key = (ref['file_id'], ref['prepared_artifact_id'])
            returned.setdefault(key, []).append(ref)
            if cid in seen:
                presented.setdefault(key, []).append(ref)
    return returned, presented


def checked_session(ops, uid):
    try:
        session = ops.artifact(uid, kind=SESSION)
    except ValueError as exc:
        raise ValueError(
            'reading_id must be an exact reading_id returned by read_documents. '
            'Use null for a task note not tied to a reading session.') from exc
    from backend.util.prepared_retrieval import authorized_artifacts
    available = authorized_artifacts(ops.snapshot, file_ids=[d['file_id'] for d in session['documents']])
    for doc in session['documents']:
        if available[doc['file_id']]['entry']['artifact_id'] != doc['prepared_artifact_id']:
            raise service.WorkflowStopped('The reading source version changed.')
    return session


def report(row, reading_id, session, extra_returned=()):
    returned, presented = coverage_events(row)
    for ref in extra_returned:
        returned.setdefault((ref['file_id'], ref['prepared_artifact_id']), []).append(ref)
    notes_id, notes = latest_notes(row)
    considered = {}
    for uid in notes['entry_ids']:
        artifact = AgentArtifact.query.filter_by(id=uid, run_id=row.id, kind=NOTE).first()
        item = json.loads(artifact.content_json)
        if item['reading_id'] == reading_id:
            for ref in item['source_ranges']:
                considered.setdefault((ref['file_id'], ref['prepared_artifact_id']), []).append(ref)
    docs = []
    for doc in session['documents']:
        key = (doc['file_id'], doc['prepared_artifact_id'])
        delivered = merge(returned.get(key, []))
        seen = merge(presented.get(key, []))
        reviewed = merge(considered.get(key, []))
        remaining = subtract(doc['requested_ranges'], seen)
        nav_scope = doc['requested_ranges'] or [{'start': 0, 'end': doc['characters']}]
        nav = subtract(nav_scope, delivered)
        docs.append({**doc, 'returned_ranges': delivered, 'presented_ranges': seen,
            'llm_recorded_review_ranges': reviewed, 'unpresented_ranges': remaining,
            'requested_text_presented': not remaining if doc['requested_ranges'] else None,
            'next_continuation_id': identity(reading_id, f"{doc['file_id']}:{nav[0]['start']}") if nav else None})
    return {'kind': 'reading_report', 'reading_id': reading_id, 'purpose': session['purpose'],
            'documents': docs, 'notes_artifact_id': notes_id, 'notes_revision': notes['revision'],
            'open_questions': notes['open_questions'],
            'notice': 'Presentation and LLM-recorded review are not proof of comprehension, verification or complete original-content availability.'}


def bounded_report(ops, value):
    """Keep full interval detail recoverable without overflowing a tool observation."""
    limit = int(current_app.config.get('READING_NOTES_BRIEF_TOKENS', 8000))
    full_id = ops.save('reading_report', value)
    compact = copy.deepcopy(value)
    compact['report_artifact_id'] = full_id
    for doc in compact['documents']:
        for key in ('returned_ranges', 'presented_ranges', 'llm_recorded_review_ranges', 'unpresented_ranges'):
            doc[key + '_count'] = len(doc.pop(key))
    compact['documents_omitted'] = 0
    while estimate_text_tokens(compact) > limit and compact['documents']:
        compact['documents'].pop()
        compact['documents_omitted'] += 1
    if estimate_text_tokens(compact) > limit:
        compact = {'reading_id': value['reading_id'], 'report_artifact_id': full_id,
                   'documents_omitted': len(value['documents']),
                   'message': 'Full coverage and notes details are saved; read_sources can page the report.'}
    return compact


def ensure_report_cursors(ops, value):
    """Every advertised navigation ID must be usable, including gaps after direct reads."""
    for doc in value['documents']:
        uid = doc['next_continuation_id']
        if uid and db.session.get(AgentArtifact, uid) is None:
            remaining = subtract(doc['requested_ranges'] or [{'start': 0, 'end': doc['characters']}],
                                 doc['returned_ranges'])
            ops.save(CURSOR, {'kind': CURSOR, 'reading_id': value['reading_id'], 'file_id': doc['file_id'],
                     'start': remaining[0]['start'], 'id': uid}, artifact_id=uid)


def operation_context(row):
    """Give analysis/writing the brief and explicit scope; details remain selectable."""
    notes = notes_context(row)
    if notes is None:
        return None
    documents = []
    omitted = 0
    allowance = int(current_app.config.get('READING_NOTES_BRIEF_TOKENS', 8000))
    for uid, session in sessions(row):
        for doc in report(row, uid, session)['documents']:
            item = {k: doc[k] for k in ('file_id', 'prepared_artifact_id', 'filename',
                'purpose', 'coverage_mode', 'requested_text_presented', 'extraction')}
            item.update(reading_id=uid, unpresented_range_count=len(doc['unpresented_ranges']))
            if estimate_text_tokens(documents + [item]) <= allowance:
                documents.append(item)
            else:
                omitted += 1
    return {'notes': notes, 'documents': documents, 'documents_omitted': omitted,
            'notice': 'Notes are generated records. Inspect original evidence for disputed details; presentation is not verification. Recover detailed entries via the notes artifact.'}


def _page(ops, reading_id, session, cursor, staged):
    selected = next(d for d in session['documents'] if d['file_id'] == cursor['file_id'])
    doc = ops.document(cursor['file_id'])
    text = doc['manifest']['text']
    start = cursor['start']
    if not 0 <= start < len(text):
        raise ValueError('Reading cursor is outside the original text.')
    cap = int(current_app.config.get('DOCUMENT_READING_INPUT_TOKENS', 128000))
    # Read less for models whose complete request has insufficient fixed headroom.
    from backend.ai import agent_tools
    from backend.util import agent_context
    request = {'model': ops.model_setting('controller')['model'], 'tools': agent_tools.definitions(ops.row)}
    pinned = [*ops.context.get('input', []), {'role': 'user', 'content': service.encode(notes_context(ops.row))}]
    from backend.ai.token_budget import estimate_text_request
    budget = usable_input_budget(request)
    if budget is not None:
        report_reserve = int(current_app.config.get('READING_NOTES_BRIEF_TOKENS', 8000))
        cap = min(cap, max(0, int(budget * agent_context.COMPACTION_RATIO) - estimate_text_request({**request, 'input': pinned}) - agent_context.SUMMARY_TOKENS - report_reserve - 2048))
    if cap < 128:
        raise ValueError('Insufficient fixed context headroom for a reading batch; reduce context or use a larger-window model.')
    # Bound the entire rendered source batch, including its source labels/metadata.
    def body(end):
        from backend.util import passage_references
        span = {'start': start, 'end': end}
        blocks = [{k: b[k] for k in ('id', 'start', 'end', 'page', 'part', 'table_id',
                    'cell_id', 'row', 'cell', 'grid_column', 'grid_span', 'heading', 'numbering') if k in b}
                  for b in doc['manifest']['blocks'] if b['end'] > start and b['start'] < end]
        pages = {b['page'] for b in blocks if 'page' in b}
        return {'kind': 'source', 'reading_id': reading_id,
                'text': source_context.format_document(doc, [span], doc['filename']),
                'passage_catalogues': [{'file_id': doc['file_id'],
                    'catalogue': passage_references.catalogue_view(passage_references.catalogue(
                        text, f"{doc['file_id']}:{doc['artifact_id']}", start=start, end=end,
                        blocks=doc['manifest']['blocks']))}],
                'blocks': blocks,
                'page_labels': [{'page': p['page'], 'page_label': p['page_label']}
                                for p in doc['manifest'].get('structure', {}).get('pages', [])
                                if p['page'] in pages and p.get('page_label')],
                'references': [{'file_id': doc['file_id'], 'prepared_artifact_id': doc['artifact_id'],
                                'filename': doc['filename'], **span}],
                'coverage': 'Only this original interval; extraction gaps and unpresented scope remain separate.'}
    nav_scope = selected['requested_ranges'] or [{'start': 0, 'end': len(text)}]
    stop = next((r['end'] for r in nav_scope if r['start'] <= start < r['end']), None)
    if stop is None:
        raise ValueError('Cursor is outside the declared reading scope.')
    low, high = start + 1, stop
    while low < high:
        mid = (low + high + 1) // 2
        if estimate_text_tokens(body(mid)) <= cap:
            low = mid
        else:
            high = mid - 1
    end = low
    # Prefer a complete saved block boundary when it does not discard most of a batch.
    stops = [b['end'] for b in doc['manifest']['blocks'] if start < b['end'] <= end]
    if stops and stops[-1] - start >= (end - start) // 2:
        end = stops[-1]
    value = body(end)
    if estimate_text_tokens(value) > cap:
        raise ValueError('A reading response cannot fit source metadata; increase the reading allowance.')
    source_id = identity(cursor['id'], 'source')
    next_start = end if end < stop else next((r['start'] for r in nav_scope if r['start'] >= stop), None)
    next_id = identity(reading_id, f"{doc['file_id']}:{next_start}") if next_start is not None else None
    value.update(artifact_id=source_id, continuation_id=next_id, has_more=next_id is not None,
                 displayed_range={'start': start, 'end': end},
                 continues_before=start > 0, continues_after=end < len(text),
                 budget={'source_allowance': cap, 'estimated_source_tokens': estimate_text_tokens(value)},
                 extraction=selected['extraction'])
    # No rows are saved until the bounded batch is successfully constructed.
    for uid, kind, item in staged:
        ops.save(kind, item, artifact_id=uid)
    from backend.util import passage_references
    ops.save('source', {**value, 'passage_catalogues': [
        {'file_id': doc['file_id'], 'prepared_artifact_id': doc['artifact_id'],
         'catalogue': passage_references.catalogue(text, f"{doc['file_id']}:{doc['artifact_id']}",
             start=start, end=end, blocks=doc['manifest']['blocks'])}]}, artifact_id=source_id)
    if next_id and db.session.get(AgentArtifact, next_id) is None:
        ops.save(CURSOR, {'kind': CURSOR, 'reading_id': reading_id,
                    'file_id': doc['file_id'], 'start': next_start, 'id': next_id}, artifact_id=next_id)
    progress = report(ops.row, reading_id, session, value['references'])
    ensure_report_cursors(ops, progress)
    response = {**value, 'progress': bounded_report(ops, progress),
                'progress_notice': 'Progress snapshot when this page was created. Use status for current presentation and notes.'}
    ops.save(PAGE, {'kind': PAGE, 'response': response}, artifact_id=identity(cursor['id'], 'page'))
    return response


def read_documents(ops, args):
    if args.action == 'start':
        reading_id = identity(ops.step.id, 'reading')
        selected = []
        for item in args.documents:
            doc = ops.document(item.file_id)
            length = len(doc['manifest']['text'])
            scope = [{'start': 0, 'end': length}] if item.coverage == 'full' and length else [r.model_dump() for r in item.ranges]
            for selection in item.selections:
                from backend.util.scoped_retrieval import PAGE_KIND
                page = ops.artifact(selection.search_artifact_id, kind=PAGE_KIND)['response']
                result = next((r for r in page['results'] if r['result_id'] == selection.result_id), None)
                if result is None or result['file_id'] != item.file_id:
                    raise ValueError('Search result must belong to the selected file and saved search page.')
                if result['prepared_artifact_id'] != doc['artifact_id']:
                    raise ValueError('The selected search source version changed; start a new search.')
                # Resolve the recorded context, not caller-proposed coordinates.
                scope.append({key: result['read_more'][key] for key in ('start', 'end')})
            if any(not 0 <= r['start'] < r['end'] <= length for r in scope):
                raise ValueError('Reading scope is outside canonical source text.')
            extraction = doc['manifest'].get('extraction') or {}
            selected.append({'file_id': item.file_id, 'filename': doc['filename'],
                'prepared_artifact_id': doc['artifact_id'], 'characters': length,
                'purpose': item.purpose, 'coverage_mode': item.coverage, 'requested_ranges': merge(scope),
                'extraction': {'status': extraction.get('status', 'unverified'),
                               'gap_count': len(extraction.get('gaps', []))}})
        session = {'kind': SESSION, 'purpose': args.purpose, 'documents': selected}
        staged = [(reading_id, SESSION, session)]
        for doc in selected:
            if doc['characters']:
                start = doc['requested_ranges'][0]['start'] if doc['requested_ranges'] else 0
                uid = identity(reading_id, f"{doc['file_id']}:{start}")
                staged.append((uid, CURSOR, {'kind': CURSOR, 'reading_id': reading_id,
                    'file_id': doc['file_id'], 'start': start, 'id': uid}))
        immediate = {item.file_id for item in args.documents if item.coverage == 'full' or item.selections}
        first = next((d for d in selected if d['file_id'] in immediate and d['characters']), None)
        if first:
            cursor = next(v for _, k, v in staged if k == CURSOR and v['file_id'] == first['file_id'])
            return _page(ops, reading_id, session, cursor, staged)
        for uid, kind, item in staged:
            ops.save(kind, item, artifact_id=uid)
    else:
        reading_id = args.reading_id
        session = checked_session(ops, reading_id)
        if args.action == 'continue':
            cursor = ops.artifact(args.continuation_id, kind=CURSOR)
            if cursor['reading_id'] != reading_id:
                raise ValueError('Continuation belongs to another reading session.')
            cached = AgentArtifact.query.filter_by(id=identity(cursor['id'], 'page'), run_id=ops.row.id, kind=PAGE).first()
            if cached:
                return json.loads(cached.content_json)['response']
            return _page(ops, reading_id, session, cursor, [])
    value = report(ops.row, reading_id, session)
    ensure_report_cursors(ops, value)
    return bounded_report(ops, value)


def save_notes(ops, args):
    service.validate_execution(lock=True)
    parent_id, previous = latest_notes(ops.row)
    if args.expected_revision != previous['revision']:
        raise ValueError(f"Notes revision changed; current revision is {previous['revision']}. Read the latest notes before updating.")
    _, presented = coverage_events(ops.row)
    active = list(previous['entry_ids'])
    staged = []
    for index, update in enumerate(args.entries):
        if update.reading_id is None:
            allowed = set(presented)
        else:
            session = checked_session(ops, update.reading_id)
            allowed = {(d['file_id'], d['prepared_artifact_id']) for d in session['documents']}
        for ref in update.source_ranges:
            key = (ref.file_id, ref.prepared_artifact_id)
            if key not in allowed or subtract(
                    [ref.model_dump(exclude={'file_id', 'prepared_artifact_id'})],
                    presented.get(key, [])):
                raise ValueError(
                    'Note source ranges must be presented original text. Session-linked ranges '
                    'must belong to that session; task-note ranges may use any presented original '
                    'text. Use [] for planning or authority-only notes.')
        for uid in update.material_ids:
            ops.material(uid)  # Existing authorization rules apply to external evidence.
        if update.note_id is not None:
            if update.note_id not in active:
                raise ValueError('Only an active note entry can be superseded.')
            prior = ops.artifact(update.note_id, kind=NOTE)
            if prior.get('reading_id') != update.reading_id:
                raise ValueError('A note cannot be moved to another reading purpose.')
            active.remove(update.note_id)
        uid = identity(ops.step.id, f'note:{index}')
        staged.append((uid, update.model_dump() | {'kind': NOTE, 'supersedes': update.note_id}))
        active.append(uid)
    head_id = identity(ops.step.id, 'notes')
    notes = {'kind': NOTES, 'revision': previous['revision'] + 1, 'parent_id': parent_id,
             'brief': args.brief, 'open_questions': args.open_questions, 'entry_ids': active}
    pinned = {k: notes[k] for k in ('revision', 'brief', 'open_questions')}
    pinned.update(artifact_id=head_id, reading_ids=[uid for uid, _ in sessions(ops.row)],
                  detail_count=len(active), notice='Controller-authored working notes, not original evidence. Compaction cannot update this record.')
    if estimate_text_tokens(pinned) > int(current_app.config.get('READING_NOTES_BRIEF_TOKENS', 8000)):
        raise ValueError('Active reading brief and open questions exceed the notes budget. Shorten the brief; retain detail as note entries.')
    from backend.util.reading_checkpoints import review
    if sessions(ops.row):
        review(ops, decision='save', expected_revision=args.expected_revision)
    for uid, value in staged:
        ops.save(NOTE, value, artifact_id=uid)
    ops.save(NOTES, notes, artifact_id=head_id)
    return {'kind': NOTES, 'artifact_id': head_id, 'revision': notes['revision'],
            'entry_ids': [uid for uid, _ in staged], 'message': 'Notes saved independently of conversation compaction.'}


def _reading_limitation_lines(documents):
    grouped = {}
    for readings in documents.values():
        doc = readings[0]
        limits = []
        if not doc['characters']:
            limits.append('No extracted text was available.')
        else:
            if any(item['requested_text_presented'] is False for item in readings):
                limits.append('Some requested text remained unread.')
            if all(item['coverage_mode'] == 'selective' for item in readings):
                limits.append('Only selected passages were in scope.')
            if doc['extraction']['status'] == 'partial':
                limits.append('Some original content could not be extracted.')
            elif doc['extraction']['status'] == 'unverified':
                limits.append('Extraction completeness could not be verified.')
        for limit in limits:
            names = grouped.setdefault(limit, [])
            if doc['filename'] not in names:
                names.append(doc['filename'])
    lines = []
    for limit, names in grouped.items():
        shown = ', '.join(names[:8]) + (f' and {len(names) - 8} more' if len(names) > 8 else '')
        lines.append(f"- {shown}: {limit}")
    return lines


def completion_text(row, snapshot):
    found = sessions(row)
    if not found:
        return ''
    from backend.util import prepared_retrieval
    available = prepared_retrieval.authorized_artifacts(snapshot)
    documents = {}
    for uid, session in found:
        value = report(row, uid, session)
        for doc in value['documents']:
            if available[doc['file_id']]['entry']['artifact_id'] != doc['prepared_artifact_id']:
                raise service.WorkflowStopped('The reading source version changed.')
            documents.setdefault(doc['file_id'], []).append(doc)

    lines = _reading_limitation_lines(documents)
    return '\n'.join(['\n\n### Document reading coverage', '', *lines]) if lines else ''
