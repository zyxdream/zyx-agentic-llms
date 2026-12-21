"""Run-owned research questions with source-checked completion outcomes."""

import json
import re
from html import escape
from urllib.parse import quote as url_quote, urlsplit
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import or_

from backend.database import db
from backend.models import AgentArtifact, AgentStep, ChatThread, DocumentPreparation, DocumentPreparedArtifact, UploadedFiles, WorkspaceRun
from backend.util import workspace_service as service
from backend.util.tool_errors import ToolExecutionError
from backend.util.source_matching import find_source_quote


KIND = 'research_follow_up'
READ_TOOLS = {'read_sources', 'read_documents', 'read_authority'}
SEARCH_TOOLS = {'search_sources', 'search_legal_sources', 'web_search'}
_DIRECTIVE_START = r'(?:^\s*|[.;!?\n]\s*)(?:(?:yes|no),?\s+)?(?:please\s+)?'
_EXCLUDE = (r'(?:skip|ignore|exclude|omit|leave out|set aside|(?:do not|don[’\']t)\s+'
            r'(?:check|review|consider|cover|include|address|discuss|research|use))')
_NARROWER_SCOPE = re.compile(
    _DIRECTIVE_START + r'(?P<directive>(?:' + _EXCLUDE + r'|focus only on|limit (?:the |this )?'
    r'(?:task|work|review|response|scope) to|(?:i|we)\s+only\s+(?:need|want)|only\s+(?:a|an|the))\s+\S[^.;!?\n]*|'
    r'(?:cover|include|address|discuss|summarize|review)\s+[^.;!?\n]+\bonly\b)', re.IGNORECASE)
_EXCLUDES_SOURCE = re.compile(
    _DIRECTIVE_START + r'(?P<directive>' + _EXCLUDE + r'\s+(?P<target>[^,;!?\n]+))', re.IGNORECASE)
_SUPPLIED_ONLY = re.compile(
    _DIRECTIVE_START + r'(?P<directive>(?:no\s+(?:outside|external|online|web)\s+(?:research|sources|lookups)|'
    r'offline only|(?:do not|don[’\']t)\s+(?:browse|search|look up|use)\s+(?:the web|online|outside|external|web)|'
    r'only\s+(?:use|consider|consult)\s+(?:the\s+)?(?:provided|supplied|uploaded|attached)|'
    r'(?:use|consider|consult|rely on|base (?:it|the \w+) on)\s+only\s+(?:the\s+)?(?:provided|supplied|uploaded|attached)|'
    r'(?:provided|supplied|uploaded|attached)\s+(?:materials|documents|files|record)\s+only)\b)', re.IGNORECASE)


def enabled(row):
    return bool(json.loads(row.data_json or '{}').get('_research_follow_up'))


def records(row, *, current_step_id=None):
    """Return the latest immutable revision of each question in this run."""
    ready = AgentStep.state == 'ready'
    if current_step_id:
        ready = or_(ready, AgentStep.id == current_step_id)
    artifacts = AgentArtifact.query.join(AgentStep, AgentStep.id == AgentArtifact.step_id).filter(
        AgentArtifact.run_id == row.id, AgentArtifact.kind == KIND, ready,
    )
    questions = {}
    for artifact in artifacts:
        value = json.loads(artifact.content_json)
        prior = questions.get(value['question_id'])
        if prior is None or value['revision'] > prior['revision']:
            questions[value['question_id']] = value
    return sorted(questions.values(), key=lambda item: (item['opened_at'], item['question_id']))


def _read_attempt_context(row, questions):
    pending_sources = {lead['source_id'] for item in questions if item['status'] == 'open'
                       for lead in item['leads'] or item['choices'] if lead['kind'] == 'authority'}
    if not pending_sources:
        return questions
    attempts = {source_id: [] for source_id in pending_sources}
    steps = AgentStep.query.filter_by(run_id=row.id, state='ready').filter(
        AgentStep.name.in_(('read_authority', 'read_sources'))).order_by(AgentStep.sequence.desc())
    for step in steps:
        result = json.loads(step.result_json or '{}')
        if step.name == 'read_sources' and not returned_authority(step, result):
            continue
        source_id, status = result.get('source_id'), result.get('read_status')
        if source_id not in attempts or status not in ('passage_returned', 'selection_required', 'source_unavailable'):
            continue
        choices = (result.get('opinions') or []) if status == 'selection_required' else []
        attempts[source_id].append({'attempt_step_id': step.id, 'source_id': source_id, 'read_status': status,
                                    'research_id': result.get('research_id'), 'opinion_id': result.get('opinion_id'),
                                    'opinion_choices': choices[:8], 'passage_artifact_id': result.get('passage_artifact_id'),
                                    'retryable': result.get('retryable'),
                                    'alternative_source_ids': (result.get('alternative_source_ids') or [])[:8]})
    for question in questions:
        if question['status'] != 'open':
            continue
        seen = set()
        matching = []
        for lead in question['leads'] or question['choices']:
            for attempt in attempts.get(lead['source_id'], []):
                if (lead.get('opinion_id') not in (None, attempt['opinion_id'])
                        and attempt['read_status'] != 'selection_required'):
                    continue
                key = (lead['source_id'], attempt['read_status'], attempt['opinion_id'], attempt['retryable'])
                if key not in seen:
                    seen.add(key)
                    matching.append(attempt)
        if matching:
            question['read_attempts'] = matching[:8]
    return questions


def context(row, *, include_attempts=True):
    """Keep research questions visible independently of working-note prose."""
    questions = [item for item in records(row) if item['status'] != 'superseded'] if enabled(row) else []
    return _read_attempt_context(row, questions) if include_attempts else questions


def pending(row):
    return [item for item in context(row) if item['status'] == 'open']


def clarification_choices(row):
    steps = AgentStep.query.filter_by(run_id=row.id, name='request_user_input', state='ready').order_by(AgentStep.sequence)
    choices = []
    for step in steps:
        result = json.loads(step.result_json or '{}')
        if not result.get('error') and isinstance(result.get('answer'), str):
            choices.append({'clarification_step_id': step.id, 'answer': result['answer']})
    return choices


def _get_question(row, question_id, *, current_step_id=None):
    for item in records(row, current_step_id=current_step_id):
        if item['question_id'] == question_id and item['status'] != 'superseded':
            return item
    raise ValueError('Use an existing question_id from this research run.')


def validate_question(row, question_id):
    if not enabled(row):
        raise ValueError('Research follow-up is disabled for this run.')
    return _get_question(row, question_id)


def _save(row, step, item):
    saved = {**item, 'revision': item.get('revision', 0) + 1}
    db.session.add(AgentArtifact(run_id=row.id, step_id=step.id, kind=KIND,
                                  content_json=service.encode(saved), created_at=service.now()))
    return saved


def _revision_artifact_id(row, item, *, current_step_id):
    """Locate the immutable revision without adding display metadata to its state."""
    db.session.flush()
    available = or_(AgentStep.state == 'ready', AgentStep.id == current_step_id)
    artifacts = (AgentArtifact.query.join(AgentStep, AgentStep.id == AgentArtifact.step_id)
                 .filter(AgentArtifact.run_id == row.id, AgentArtifact.kind == KIND, available)
                 .order_by(AgentStep.sequence.desc()))
    for artifact in artifacts:
        value = json.loads(artifact.content_json)
        if value['question_id'] == item['question_id'] and value['revision'] == item['revision']:
            return artifact.id
    raise ValueError('The saved research-question revision is unavailable.')


def _get_artifact(row, identifier, *, current_step_id=None, allow_earlier=False, field="artifact_id"):
    artifact = db.session.get(AgentArtifact, identifier) if identifier else None
    if artifact is None:
        raise ToolExecutionError('research_invalid_artifact', 'Use a saved source or read artifact available in this assignment.',
            issues=[{'path': [field], 'code': 'not_available', 'received': identifier}],
            next_action='Copy an available original-read artifact ID from the returned choices; do not use a file ID.')
    step = db.session.get(AgentStep, artifact.step_id)
    if step is None or (step.state != 'ready' and step.id != current_step_id):
        raise ValueError('The referenced operation did not complete.')
    if artifact.run_id != row.id:
        from backend.workspace.comparisons import can_read_run

        owner = db.session.get(WorkspaceRun, artifact.run_id)
        if not allow_earlier or owner is None or owner.status != 'completed' or not can_read_run(row, owner):
            raise ValueError('The referenced artifact is outside this research run.')
        if artifact.kind in ('authority_research', 'authority_source'):
            from backend.util.document_preparation import validate_snapshot

            validate_snapshot(owner.user_id, owner.chat_thread_id, json.loads(owner.data_json)['document_snapshot'])
    return artifact, step, json.loads(artifact.content_json)


def _upload_version(snapshot, reference):
    return next((entry for entry in snapshot['files'] if entry['file_id'] == reference['file_id']
                 and entry['artifact_id'] == reference['prepared_artifact_id']), None)


def _validate_range(row, reference):
    if not _upload_version(json.loads(row.data_json)['document_snapshot'], reference):
        raise ValueError('The uploaded source version is outside this assignment.')


def _returned_original(step, artifact_id, field):
    result = json.loads(step.result_json or '{}')
    return step.name in READ_TOOLS and not result.get('error') and result.get(field) == artifact_id


def returned_authority(step, result):
    """An authority passage delivery, never a serialized artifact reread."""
    if result.get('error') or not result.get('passage_artifact_id'):
        return False
    # Historical authority reads predate read_status. Preserve their checks.
    if step.name == 'read_authority':
        return True
    if (step.name != 'read_sources' or result.get('read_status') != 'passage_returned'
            or result.get('kind') != 'authority_source' or result.get('artifact_id') != result['passage_artifact_id']
            or not result.get('expanded_from')):
        return False
    artifact = db.session.get(AgentArtifact, result['passage_artifact_id'])
    return bool(artifact and artifact.run_id == step.run_id and artifact.step_id == step.id
                and artifact.kind == 'authority_source' and json.loads(artifact.content_json).get('role') == 'passage')


def _lead(row, artifact_id, source_id=None, *, opinion_id=None, current_step_id=None):
    artifact, step, value = _get_artifact(row, artifact_id, current_step_id=current_step_id, allow_earlier=True, field='source_artifact_id')
    origin = {'source_artifact_id': artifact.id, 'step_id': step.id, 'sequence': step.sequence}
    if artifact.kind == 'authority_research':
        source = next((entry for entry in value.get('sources', []) if entry['id'] == source_id), None)
        if not source:
            raise ValueError('Use a saved research snapshot and its exact source_id together.')
        if opinion_id is not None:
            options = source.get('opinions') or []
            if not any(option.get('opinion_id', option.get('id')) == opinion_id for option in options):
                raise ValueError('Choose an opinion from the selected source.')
        return {**origin, 'kind': 'authority', 'source_id': source_id, 'opinion_id': opinion_id,
                'url': source.get('url'), 'title': source.get('title') or source.get('url') or 'Authority'}
    if artifact.kind == 'authority_source' and value.get('role') == 'passage':
        if not _returned_original(step, artifact.id, 'passage_artifact_id'):
            raise ValueError('Use a passage from a successful original authority read.')
        if source_id not in (None, value['source_id']) or opinion_id not in (None, value.get('opinion_id')):
            raise ValueError('The specified identity does not match the saved authority passage.')
        return {**origin, 'original_read': True, 'kind': 'authority', 'source_id': value['source_id'],
                'opinion_id': value.get('opinion_id'),
                'url': value.get('url'), 'title': value.get('title') or value.get('url') or 'Authority'}
    if artifact.kind == 'search_response':
        hit = next((entry for entry in value['response'].get('results', []) if entry['result_id'] == source_id), None)
        if hit is None:
            raise ValueError('Use the exact result_id from this saved search response.')
        reference = {'file_id': hit['file_id'], 'prepared_artifact_id': hit['prepared_artifact_id'], **hit['offsets']}
        _validate_range(row, reference)
        return {**origin, 'kind': 'uploaded', 'source_id': source_id, 'title': hit['filename'], 'ranges': [reference]}
    if artifact.kind == 'source':
        if not _returned_original(step, artifact.id, 'artifact_id'):
            raise ValueError('Use a passage from a successful original uploaded-source read.')
        references = [{key: ref[key] for key in ('file_id', 'prepared_artifact_id', 'start', 'end')}
                      for ref in value.get('references', []) if not source_id or ref.get('file_id') == source_id]
        if not references:
            raise ValueError('Use an original uploaded source passage from the saved read.')
        for ref in references:
            _validate_range(row, ref)
        return {**origin, 'original_read': True, 'kind': 'uploaded', 'source_id': source_id,
                'title': 'Uploaded source passage', 'ranges': references}
    if artifact.kind == 'web_search':
        result = next((entry for entry in value.get('results', []) if entry.get('url') == source_id), None)
        if not result:
            raise ValueError('Use the exact observed URL from the saved web search.')
        return {**origin, 'kind': 'unsupported_web', 'source_id': source_id, 'url': source_id,
                'title': result.get('title') or source_id}
    raise ValueError('Use an original read or a saved source search. Summaries and drafts are not leads.')


def _lead_key(lead):
    if lead['kind'] == 'uploaded':
        return lead['kind'], service.encode(lead['ranges'])
    return lead['kind'], lead['source_id'], lead.get('opinion_id')


def _reopen(item):
    return {**item, 'status': 'open', 'finding': None, 'evidence': None, 'evidence_items': [], 'reason': None, 'closed_at': None,
            'attempt_step_id': None, 'clarification_step_id': None, 'source_references': []}


def _attach(row, step, item, lead, *, conflict=None):
    existing = next((entry for entry in item['leads'] if _lead_key(entry) == _lead_key(lead)), None)
    same_original = (lead.get('original_read') and (
        any(e.get('artifact_id') == lead['source_artifact_id'] for e in evidence_items(item))
        or (existing and existing['source_artifact_id'] == lead['source_artifact_id'])))
    reinterpretation = bool(item['status'] == 'answered' and same_original and conflict and conflict.strip())
    if existing and not reinterpretation and (
            item['status'] != 'answered' or existing['source_artifact_id'] == lead['source_artifact_id']):
        return item
    if item['status'] == 'not_needed':
        raise ValueError('This question was closed by a later user clarification.')
    if item['status'] != 'open' and lead['sequence'] <= item.get('closed_at', -1) and not reinterpretation:
        raise ValueError('Use a newly saved lead, or an already-used original passage with replacement_reason correcting its interpretation.')
    updated = _reopen(item)
    if item['status'] == 'answered':
        if not lead.get('original_read') or not conflict or not conflict.strip():
            raise ValueError('Attach an original passage and explain how it changes or corrects the prior finding.')
        updated['reopened_by'] = {'source_artifact_id': lead['source_artifact_id'], 'reason': conflict.strip()}
    if not existing:
        updated['leads'] = [*item['leads'], lead]
    return _save(row, step, updated)


def _new_question(row, step, key, question, consequence, *, origin_artifact_id=None, lead=None, group_key=None, order=None):
    question_id = str(uuid5(NAMESPACE_URL, f'{row.id}:research-follow-up:{key}'))
    saved = records(row, current_step_id=step.id)
    prior = next((item for item in saved if item['question_id'] == question_id), None)
    if prior is None and group_key is None:
        normalize = lambda text: ' '.join(text.casefold().split())
        prior = next((item for item in saved if item['status'] != 'superseded' and item['group_key'] is None
                      and normalize(item['question']) == normalize(question)
                      and normalize(item['consequence']) == normalize(consequence)), None)
    if prior is not None:
        return _attach(row, step, prior, lead) if lead and prior['status'] != 'superseded' else prior
    return _save(row, step, {'question_id': question_id, 'question': question, 'consequence': consequence,
                            'origin_artifact_id': origin_artifact_id, 'status': 'open', 'opened_at': step.sequence,
                            'leads': [lead] if lead else [], 'choices': [], 'searches': [], 'finding': None, 'evidence': None,
                            'group_key': group_key, 'order': order})


def open_automatic(row, step, *, key, question, consequence, source_artifact_id, source_id, group_key=None, order=None):
    """Register a deterministic candidate in the same transaction as its observation."""
    lead = _lead(row, source_artifact_id, source_id, current_step_id=step.id)
    if group_key is not None:
        siblings = [entry for entry in records(row, current_step_id=step.id) if entry['group_key'] == group_key]
        highest = max(siblings, key=lambda entry: entry['order'], default=None)
        if highest is not None and highest['order'] >= order:
            return highest
        for entry in siblings:
            if entry['status'] == 'open':
                _save(row, step, {**entry, 'status': 'superseded'})
    return _new_question(row, step, key, question, consequence, origin_artifact_id=source_artifact_id,
                         lead=lead, group_key=group_key, order=order)


def link_search(ops, question_id, result):
    """Remember a search attempt without turning every result into a mandatory read."""
    item = _get_question(ops.row, question_id, current_step_id=ops.step.id)
    if any(attempt['step_id'] == ops.step.id for attempt in item['searches']):
        return item
    choices = list(item['choices'])
    known = {_lead_key(lead) for lead in choices}
    snapshots = [(result.get('research_id'), 'sources', 'source_id'),
                 (result.get('search_result_artifact_id'), 'results', 'result_id')]
    for artifact_id, field, id_key in snapshots:
        if not artifact_id:
            continue
        for hit in result.get(field, [])[:8]:
            source_id = hit.get(id_key) or hit.get('id')
            if source_id:
                lead = _lead(ops.row, artifact_id, source_id, current_step_id=ops.step.id)
                if _lead_key(lead) not in known:
                    known.add(_lead_key(lead))
                    choices.append(lead)
    additions = len(choices) > len(item['choices'])
    has_results = bool(result.get('results') or result.get('sources') or result.get('source_count'))
    item['searches'] = [*item['searches'], {'step_id': ops.step.id, 'has_results': has_results,
                                          'has_more': bool(result.get('has_more')), 'failed': bool(result.get('error'))}]
    item['choices'] = choices[-8:]
    if additions and item['status'] == 'unresolved':
        item = _reopen(item)
    return _save(ops.row, ops.step, item)


def evidence_items(item):
    """Read new lists and immutable historical singular records uniformly."""
    if 'evidence_items' in item:
        return item['evidence_items'] or []
    return [item['evidence']] if item.get('evidence') else []


def _original_evidence(ops, evidence_artifact_id, exact_quote, *, exact_range=None, file_id=None):
    artifact, step, value = _get_artifact(ops.row, evidence_artifact_id, allow_earlier=True, field='evidence_artifact_id')
    result = json.loads(step.result_json or '{}')
    if step.name not in READ_TOOLS or result.get('error') or not exact_quote or not exact_quote.strip():
        raise ToolExecutionError('research_original_read_required', 'Supply a successful original read and an original supporting excerpt copied from it.',
            issues=[{'path': ['evidence_artifact_id'], 'code': 'original_read_required', 'received': evidence_artifact_id},
                    {'path': ['quote'], 'code': 'exact_original_quote_required', 'received': exact_quote}],
            next_action='Use the saved artifact returned by a successful original read, and copy an original supporting excerpt.')
    if artifact.kind == 'authority_source' and value.get('role') == 'passage':
        bounds = ((exact_range[0] - value['start'], exact_range[1] - value['start'])
                  if exact_range is not None else (0, len(value['text'])))
        span = (find_source_quote(value['text'], exact_quote, *bounds, allow_whitespace=exact_range is None)
                if 0 <= bounds[0] < bounds[1] <= len(value['text']) else None)
        if (not returned_authority(step, result) or result.get('passage_artifact_id') != artifact.id
                or span is None):
            raise ToolExecutionError('research_quote_mismatch',
                'The submitted supporting excerpt could not be matched within the selected original authority passage. '
                'This does not determine whether the document\'s quotation is accurate or supported.',
                issues=[{'path': ['quote'], 'code': 'not_in_original', 'received': exact_quote}],
                next_action='Copy a supporting excerpt from the available original evidence into quote. '
                            'Preserve the document\'s quotation separately for analysis. '
                            'Read again only if the available evidence is insufficient.')
        lo, hi = span
        offset, quote_end = value['start'] + lo, value['start'] + hi
        location = next((part for part in value.get('locations', [])
                         if part.get('start', offset) <= offset and quote_end <= part.get('end', offset)), {})
        page = location.get('page_label') or location.get('page')
        return {'kind': 'authority', 'artifact_id': artifact.id, 'source_id': value['source_id'],
                'opinion_id': value.get('opinion_id'), 'url': value.get('url'),
                'title': value.get('title') or value.get('url') or 'Authority',
                'location': f'page {page}' if page else f'characters {offset}–{quote_end}',
                'start': value['start'], 'end': value['end'], 'quote_start': offset, 'quote_end': quote_end,
                'quote': value['text'][lo:hi]}
    if artifact.kind != 'source' or result.get('artifact_id') != artifact.id:
        raise ValueError('Search previews and analysis do not count as original source text.')
    chat = db.session.get(ChatThread, ops.row.chat_thread_id)
    original_ranges = []
    for ref in value.get('references', []):
        if file_id is not None and ref['file_id'] != file_id:
            continue
        entry = _upload_version(ops.snapshot, ref)
        if not entry or not chat:
            continue
        # Use the version checked by the run lease and keep the transaction open.
        prepared = db.session.get(DocumentPreparedArtifact, entry['artifact_id'])
        if not prepared or prepared.document_id != entry['file_id']:
            continue
        upload = (UploadedFiles.query.join(DocumentPreparation, DocumentPreparation.uploaded_file_id == UploadedFiles.id)
                  .filter(DocumentPreparation.id == entry['file_id'], DocumentPreparation.artifact_id == prepared.id,
                          UploadedFiles.unique_id == entry['file_id']).one_or_none())
        if not upload or upload.source == 'search':
            continue
        in_scope = (upload.chat_thread_id == chat.id and upload.project_id in (None, chat.projectId)
                    if entry['scope'] == 'chat' else upload.chat_thread_id is None and upload.project_id == chat.projectId)
        if not in_scope:
            continue
        original_ranges.append((ref, prepared, upload))
    # Preserve literal-match priority across every authorized range. Only then
    # allow whitespace differences, never stitching separate intervals together.
    for allow_whitespace in (False, True):
        for ref, prepared, upload in original_ranges:
            start, end = ref['start'], ref['end']
            if exact_range is not None:
                if not start <= exact_range[0] < exact_range[1] <= end:
                    continue
                start, end = exact_range
            span = find_source_quote(upload.content, exact_quote, start, end,
                                     allow_whitespace=allow_whitespace and exact_range is None)
            if span is None:
                continue
            offset, quote_end = span
            blocks = json.loads(prepared.manifest_json).get('blocks') or []
            pages = list(dict.fromkeys(str(block['page']) for block in blocks
                         if block.get('page') is not None and block['start'] < quote_end and block['end'] > offset))
            location = 'PDF page ' + pages[0] if len(pages) == 1 else f'characters {offset}–{quote_end}'
            return {'kind': 'uploaded', 'artifact_id': artifact.id, 'file_id': ref['file_id'],
                    'prepared_artifact_id': ref['prepared_artifact_id'], 'start': ref['start'], 'end': ref['end'],
                    'title': upload.original_filename, 'quote_start': offset, 'quote_end': quote_end,
                    'location': location, 'quote': upload.content[offset:quote_end]}
    raise ToolExecutionError('research_quote_mismatch',
        'The submitted supporting excerpt could not be matched within the selected original uploaded ranges. '
        'This does not determine whether the document\'s quotation is accurate or supported.',
        issues=[{'path': ['quote'], 'code': 'not_in_original', 'received': exact_quote}],
        next_action='Copy a supporting excerpt from the available original evidence into quote. '
                    'Preserve the document\'s quotation separately for analysis. '
                    'Read again only if the available evidence is insufficient.')


def _same_lead(lead, evidence):
    if lead['kind'] != evidence['kind']:
        return False
    if lead['kind'] == 'authority':
        return (lead['source_id'] == evidence['source_id']
                and lead['opinion_id'] in (None, evidence['opinion_id']))
    ranges = [ref for ref in lead['ranges'] if ref['file_id'] == evidence['file_id']
              and ref['prepared_artifact_id'] == evidence['prepared_artifact_id']]
    if 'quote_start' in evidence:
        return any(ref['start'] <= evidence['quote_start'] < evidence['quote_end'] <= ref['end'] for ref in ranges)
    return any(ref['start'] < evidence['end'] and evidence['start'] < ref['end'] for ref in ranges)


def _selected_evidence(ops, selections):
    from backend.util import passage_references as passages
    found, issues, seen = [], [], set()
    for index, selection in enumerate(selections):
        try:
            artifact, _, value = _get_artifact(ops.row, selection.artifact_id, allow_earlier=True)
            indexes = value.get('passage_catalogues') or []
            remaining = set(selection.passage_ids)
            by_id = {}
            for entry in indexes:
                catalogue = entry['catalogue']
                ids = [uid for uid in selection.passage_ids if uid in {p['passage_id'] for p in catalogue['passages']}]
                if not ids:
                    continue
                if artifact.kind == 'authority_source' and value.get('role') == 'passage':
                    owner = f"{value['source_id']}:{value['source_artifact_id']}:{value['start']}:{value['end']}"
                    text, shift, selected_file = value['text'], value['start'], None
                elif artifact.kind == 'source':
                    doc = ops.document(entry['file_id'])
                    if doc['artifact_id'] != entry['prepared_artifact_id']:
                        raise ValueError('The selected original source version changed.')
                    owner = f"{doc['file_id']}:{doc['artifact_id']}"
                    text, shift, selected_file = doc['manifest']['text'], 0, doc['file_id']
                else:
                    raise ValueError('Select only a successful original read, not a navigation or generated artifact.')
                for p in passages.select(text, catalogue, ids, owner=owner):
                    evidence = _original_evidence(ops, selection.artifact_id, p['text'],
                        exact_range=(shift + p['start'], shift + p['end']), file_id=selected_file)
                    by_id[p['passage_id']] = {**evidence, 'passage_id': p['passage_id'],
                        'continues_before': p['continues_before'], 'continues_after': p['continues_after']}
                    remaining.discard(p['passage_id'])
            if remaining:
                raise ValueError('Unknown or unavailable original-read passage IDs: ' + ', '.join(sorted(remaining)))
            for uid in dict.fromkeys(selection.passage_ids):
                key = (selection.artifact_id, uid)
                if key not in seen:
                    found.append(by_id[uid])
                    seen.add(key)
        except ValueError as exc:
            issues.append({'path': ['evidence_selections', index], 'code': 'invalid_original_selection',
                           'message': str(exc)})
    if issues:
        raise ToolExecutionError('research_invalid_selections', 'Correct all invalid original-evidence selections.', issues=issues)
    return found


def _validate_one_evidence(ops, item, args, evidence):
    leads = item['leads'] or item['choices']
    matches_lead = not leads or any(_same_lead(lead, evidence) for lead in leads)
    if item['group_key'] is not None:
        from backend.domains.legal import research_follow_up as docket

        candidate_lead = item['leads'][0]
        _, _, candidate = _get_artifact(ops.row, candidate_lead['source_artifact_id'])
        source = next(source for source in candidate['sources'] if source['id'] == candidate_lead['source_id'])
        _, _, passage = _get_artifact(ops.row, evidence['artifact_id'], allow_earlier=True)
        expected = docket.docket_identity_for_source(source)
        if expected is None or expected != docket.docket_identity_for_passage(passage, allow_url_only=True):
            raise ValueError('Use an original passage that verifies the same court, docket and document.')
        matches_lead = _same_lead(candidate_lead, evidence)
    if not matches_lead:
        # A fresh open question has no prior answer to replace: any successful
        # original read with an exact quote can support its outcome. Preserve
        # the stricter replacement flow for corrections of answered findings
        # (`reopened_by`) and identity-bound docket follow-ups (`group_key`).
        if item.get('group_key') is None and not item.get('reopened_by'):
            if getattr(args, 'replacement_reason', None) and args.replacement_reason.strip():
                evidence['replacement_reason'] = args.replacement_reason
            return evidence
        missing_reason = not getattr(args, 'replacement_reason', None) or not args.replacement_reason.strip()
        missing_attachment = item['group_key'] is None and not any(
            _same_lead(lead, evidence) for lead in item['choices'])
        issues = []
        if missing_reason:
            issues.append({'path': ['replacement_reason'], 'code': 'required_for_replacement'})
        if missing_attachment:
            issues.append({'path': ['evidence_artifact_id'], 'code': 'replacement_not_attached',
                           'received': evidence['artifact_id']})
        if issues:
            code = 'research_replacement_reason_required' if missing_reason else 'research_replacement_not_attached'
            message = ('The replacement source is not attached and its explanation is missing.' if missing_reason and missing_attachment
                       else 'Explain why the verified replacement answers this question.' if missing_reason
                       else 'Attach the replacement source to this question before using it.')
            action = ('Use action=attach with this question_id and the saved original passage, then resolve with '
                      'replacement_reason explaining why it answers the question and a quotation of its wording.'
                      if missing_attachment else 'Supply replacement_reason explaining why this passage answers the question, then resolve.')
            raise ToolExecutionError(code, message, issues=issues, next_action=action)
        evidence['replacement_reason'] = args.replacement_reason
    return evidence


def _validate_evidence(ops, item, args):
    if not args.evidence_selections:
        return _validate_one_evidence(ops, item, args,
            _original_evidence(ops, args.evidence_artifact_id, args.quote))
    items = _selected_evidence(ops, args.evidence_selections)
    # Context can come from other originals, but at least one selected passage
    # must satisfy the existing identity/replacement proof requirement.
    failures = []
    for evidence in items:
        try:
            _validate_one_evidence(ops, item, args, evidence)
        except ValueError as exc:
            failures.append(exc)
    if len(failures) == len(items):
        raise failures[0]
    return items


def _clarification(row, step_id, quote, *, after):
    step = db.session.get(AgentStep, step_id) if step_id else None
    if (step is not None and step.run_id == row.id and step.state == 'ready'
            and step.name == 'request_user_input' and step.sequence > after):
        answer = json.loads(step.result_json or '{}').get('answer')
        if isinstance(answer, str) and quote and quote.strip() and quote in answer:
            return step.id, answer
    raise ValueError('Quote the actual user clarification and provide the exact step ID for it.')


def _quoted_directive(pattern, original, quote):
    return next((directive for directive in pattern.finditer(original)
                 for quoted in re.finditer(re.escape(quote), original)
                 if quoted.start() <= directive.start('directive') < directive.end('directive') <= quoted.end()), None)


def _linked_search_attempts(row, item):
    """Describe saved linked search attempts without treating them as evidence."""
    if not item:
        return []
    attempts = []
    for saved in item.get('searches') or []:
        step = db.session.get(AgentStep, saved.get('step_id'))
        tool = step.name if step is not None else None
        failed, has_results = bool(saved.get('failed')), bool(saved.get('has_results'))
        has_more = bool(saved.get('has_more'))
        eligible = (step is not None and step.run_id == row.id and step.state == 'ready'
                    and tool in SEARCH_TOOLS and not failed and not has_results and not has_more
                    and not item.get('leads') and not item.get('choices'))
        attempts.append({'attempt_step_id': saved.get('step_id'), 'tool': tool,
                         'has_results': has_results, 'has_more': has_more, 'failed': failed,
                         'eligible_for_no_search_results': eligible})
    return attempts


def _failure(ops, item, args):
    step = db.session.get(AgentStep, args.attempt_step_id) if args.attempt_step_id else None
    if (step is None or step.run_id != ops.row.id or step.state != 'ready'
            or step.sequence >= ops.step.sequence):
        raise ValueError('Provide a matching saved retrieval attempt from this run.')
    result = json.loads(step.result_json or '{}')
    attempted_lead = None
    if args.reason == 'no_search_results':
        linked = next((attempt for attempt in item['searches'] if attempt['step_id'] == step.id), None)
        if (not linked or step.name not in SEARCH_TOOLS
                or linked['failed'] or linked['has_results'] or linked['has_more']
                or item['leads'] or item['choices']):
            if not linked:
                detail = 'The selected step is not linked as a search for this question.'
            elif step.name not in SEARCH_TOOLS:
                detail = f'{step.name} is not a search step; use its recorded result with a supporting passage or another reason.'
            elif linked['failed']:
                detail = 'The linked search failed; use read_failed or another verifiable gap reason instead.'
            elif linked['has_more']:
                detail = 'The linked search has more results to retrieve; continue it before recording an empty result.'
            elif linked['has_results']:
                detail = 'The linked search returned results or leads; record a supported finding or use insufficient_evidence instead.'
            else:
                detail = 'This question already has leads or choices; use a supporting passage or another verifiable reason instead of no_search_results.'
            raise ToolExecutionError(
                'research_no_search_results_invalid',
                detail + ' Only a completed linked search with no results, no leads and has_more=false supports no_search_results.',
                issues=[{'path': ['attempt_step_id'], 'code': 'no_search_results_not_established',
                         'received': getattr(args, 'attempt_step_id', None)}],
                next_action='Continue a search with has_more, use an original supporting passage with answered/insufficient_evidence, '
                            'or choose read_failed/unsupported_source/outside_scope where applicable; otherwise disclose the gap '
                            'without claiming an empty search.')
    else:
        if step.name != 'read_authority' or result.get('read_status') != 'source_unavailable':
            raise ValueError('An invalid opinion choice, phrase miss or validation error is not an unavailable source.')
        leads = item['leads'][:1] if item['group_key'] is not None else item['leads'] or item['choices']
        attempted_lead = next((lead for lead in leads if lead['kind'] == 'authority'
                               and lead['source_id'] == result.get('source_id')
                               and lead.get('opinion_id') in (None, result.get('opinion_id'))), None)
        if attempted_lead is None or result.get('retryable'):
            raise ValueError('The selected lead must have a recorded terminal read failure.')
        alternatives = set(result.get('alternative_source_ids') or [])
        if alternatives:
            later_reads = AgentStep.query.filter(AgentStep.run_id == ops.row.id, AgentStep.state == 'ready',
                                                  AgentStep.name.in_(('read_authority', 'read_sources')), AgentStep.sequence > step.sequence)
            results = [(read, json.loads(read.result_json or '{}')) for read in later_reads]
            attempted = {value.get('source_id') for read, value in results
                         if returned_authority(read, value)
                         or (value.get('read_status') == 'source_unavailable' and not value.get('retryable'))}
            if not alternatives <= attempted:
                raise ValueError('Check the available source alternatives or record the applicable source restriction.')
    return step.id, attempted_lead


def _source_scope(ops, item, args):
    restriction = args.quote
    clarification = None
    original = ops.data['query']
    if args.clarification_step_id:
        clarification, original = _clarification(ops.row, args.clarification_step_id, restriction, after=-1)
    elif not restriction or not restriction.strip() or restriction not in original:
        raise ValueError('Quote the user’s source restriction from the original request or a saved clarification.')
    leads = item['leads'][:1] if item['group_key'] is not None else item['leads'] or item['choices']
    external_only = leads and all(lead['kind'] in ('authority', 'unsupported_web') for lead in leads)
    if external_only and _quoted_directive(_SUPPLIED_ONLY, original, restriction):
        return clarification
    exclusion = _quoted_directive(_EXCLUDES_SOURCE, original, restriction)
    if (exclusion and leads and
            all(lead.get('title') not in (None, 'Authority', 'Uploaded source passage')
                and lead['title'].casefold() in exclusion['target'].casefold() for lead in leads)):
        return clarification
    raise ValueError('Quote an explicit user restriction that excludes the selected source.')


def _resolve(ops, item, args):
    if item['status'] != 'open':
        raise ValueError('Only an open research question can receive an outcome.')
    if args.outcome not in ('answered', 'unresolved', 'not_needed'):
        raise ValueError('Choose answered, unresolved, or not_needed when resolving a question.')
    if args.outcome == 'answered' and args.reason is not None:
        raise ValueError('Use a reason only to explain an unresolved or narrowed question.')
    if args.outcome == 'not_needed' and args.reason not in (None, 'scope_changed'):
        raise ValueError('A question is no longer needed only after a later user clarification narrows it.')
    if args.outcome == 'unresolved' and args.reason == 'scope_changed':
        raise ValueError('Use not_needed for a question removed by a later user clarification.')
    if not args.finding or not args.finding.strip():
        raise ValueError('Explain what changed in the deliverable or how the missing evidence limits it.')
    evidence, attempt, clarification, sources = None, None, None, []
    if args.outcome == 'answered' or args.reason == 'insufficient_evidence':
        evidence = _validate_evidence(ops, item, args)
    elif args.outcome == 'not_needed':
        clarification, original = _clarification(ops.row, args.clarification_step_id, args.quote, after=item['opened_at'])
        if not _quoted_directive(_NARROWER_SCOPE, original, args.quote):
            raise ValueError('Quote explicit wording that narrows the task in that later clarification.')
    elif args.reason in ('read_failed', 'no_search_results'):
        attempt, attempted_lead = _failure(ops, item, args)
        if attempted_lead:
            sources = [attempted_lead]
    elif args.reason == 'unsupported_source':
        if not item['leads'] or any(lead['kind'] != 'unsupported_web' for lead in item['leads']):
            raise ValueError('Unsupported source applies to an observed standalone web link without a reader.')
        sources = item['leads']
    elif args.reason == 'outside_scope':
        clarification = _source_scope(ops, item, args)
    else:
        raise ValueError('Use a verifiable reason for the unresolved research question.')
    updated = {key: value for key, value in item.items() if key != 'evidence_items'}
    if isinstance(evidence, list):
        updated['evidence_items'], evidence = evidence, None
    return _save(ops.row, ops.step, {**updated, 'status': args.outcome, 'finding': args.finding.strip(),
                                    'closed_at': ops.step.sequence, 'reason': args.reason, 'evidence': evidence,
                                    'attempt_step_id': attempt, 'clarification_step_id': clarification,
                                    'source_references': [{key: source[key] for key in ('url', 'title')} for source in sources]})


def save(ops, args):
    """Open a material question, nominate its lead, or save a checked outcome."""
    if not enabled(ops.row):
        raise ValueError('Research follow-up is disabled for this run.')
    service.validate_execution(lock=True)
    if args.action == 'open':
        if not args.question or not args.question.strip() or not args.consequence or not args.consequence.strip():
            raise ValueError('State the research question and what could change in the deliverable.')
        if args.origin_artifact_id:
            origin, _, _ = _get_artifact(ops.row, args.origin_artifact_id)
            if origin.kind not in {'source', 'search_response', 'authority_source', 'authority_research',
                                   'web_search', 'analysis', 'draft_review'}:
                raise ValueError('Use a saved search, read, or analysis as the origin of this research question.')
        lead = (_lead(ops.row, args.source_artifact_id, args.source_id, opinion_id=getattr(args, 'opinion_id', None))
                if args.source_artifact_id else None)
        key = 'question:' + service.fingerprint([' '.join(text.casefold().split())
                                                  for text in (args.question, args.consequence)])
        item = _new_question(ops.row, ops.step, key, args.question.strip(), args.consequence.strip(),
                             origin_artifact_id=args.origin_artifact_id, lead=lead)
    else:
        item = validate_question(ops.row, args.question_id)
        if args.action == 'attach':
            lead = _lead(ops.row, args.source_artifact_id, args.source_id, opinion_id=getattr(args, 'opinion_id', None))
            item = _attach(ops.row, ops.step, item, lead, conflict=args.replacement_reason)
        else:
            item = _resolve(ops, item, args)
    return {'kind': KIND, 'artifact_id': _revision_artifact_id(ops.row, item, current_step_id=ops.step.id),
            'question_id': item['question_id'], 'question': item,
            'message': 'Research follow-up saved for this run.'}


def reopen_after_read(row, step, result):
    """Reopen a recorded gap when the exact lead now returns new original text."""
    if not enabled(row) or result.get('error'):
        return []
    if returned_authority(step, result):
        passages = [{'kind': 'authority', 'source_id': result.get('source_id'),
                     'opinion_id': result.get('opinion_id'), 'start': result.get('start'), 'end': result.get('end')}]
    elif step.name in ('read_sources', 'read_documents') and result.get('kind') == 'source':
        passages = [{**ref, 'kind': 'uploaded'} for ref in result.get('references', [])]
    else:
        return []
    passages = [passage for passage in passages if isinstance(passage.get('start'), int)
                and isinstance(passage.get('end'), int)]
    reopened = []
    for item in outcomes(row):
        if item['status'] != 'unresolved' or item['reason'] == 'outside_scope':
            continue
        previous_items = evidence_items(item)
        leads = item['leads'] or item['choices']
        def covered(lead, passage):
            cursor = passage['start']
            for previous in sorted((p for p in previous_items if p.get('kind') == passage['kind']
                                    and _same_lead(lead, p)), key=lambda p: p['start']):
                if previous['start'] > cursor:
                    break
                cursor = max(cursor, previous['end'])
            return cursor >= passage['end']
        if any(_same_lead(lead, passage)
               and not covered(lead, passage)
               for lead in leads for passage in passages):
            reopened.append(_save(row, step, _reopen(item)))
    return reopened


class PendingResearchFollowUp(ValueError):
    def __init__(self, questions):
        super().__init__('Resolve or explain the outstanding material research questions before finishing.')
        self.details = {'code': 'research_follow_up_pending', 'pending_research_questions': questions,
                        'rejection_key': service.fingerprint([q['question_id'] + ':' + str(q['revision']) for q in questions])}


def outcomes(row):
    return [item for item in context(row, include_attempts=False) if item['status'] in ('answered', 'unresolved')]


def preflight(row):
    open_questions = pending(row)
    if open_questions:
        raise PendingResearchFollowUp(open_questions)
    return outcomes(row)


def _inline_text(value):
    value = re.sub(r'([\\`*_\[\]~])', r'\\\1', escape(' '.join(value.split()), quote=False))
    value = re.sub(r'\b(https?|ftp):(?=//)', r'\1&#58;', value, flags=re.IGNORECASE)
    return re.sub(r'\bwww\.|(?<=\w)@(?=\w)', lambda match: match[0].replace('.', '&#46;').replace('@', '&#64;'),
                  value, flags=re.IGNORECASE)


def _source_reference(source):
    title = _inline_text(source['title'])
    url = source.get('url')
    if url:
        try:
            parsed = urlsplit(url)
            if parsed.scheme in ('https', 'http') and parsed.hostname and not (parsed.username or parsed.password):
                destination = url_quote(url, safe=":/?#[]@!$&'()*+,;=%-._~")
                title = f'[{title}](<{destination}>)'
        except ValueError:
            pass
    location = source.get('location')
    return f'{title}, {_inline_text(location)}' if location else title


def completion_text(row):
    lines = []
    for item in outcomes(row):
        prefix = 'Unresolved: ' if item['status'] == 'unresolved' else ''
        sources = evidence_items(item) or item.get('source_references', [])
        reference = f' ({"; ".join(_source_reference(source) for source in sources)})' if sources else ''
        lines.append(f'- {prefix}{_inline_text(item["finding"])}{reference}')
    return '\n\n### Research follow-up\n\n' + '\n'.join(lines) if lines else ''


def recovery_choices(row, question_id):
    """Existing authorized records, not fabricated read actions, help correct a save."""
    question = next((q for q in context(row) if q['question_id'] == question_id), None)
    passages = []
    for artifact, step in (db.session.query(AgentArtifact, AgentStep)
            .join(AgentStep, AgentStep.id == AgentArtifact.step_id)
            .filter(AgentArtifact.run_id == row.id, AgentStep.state == 'ready',
                    AgentArtifact.kind.in_(('source', 'authority_source')))):
        field = 'passage_artifact_id' if artifact.kind == 'authority_source' else 'artifact_id'
        if _returned_original(step, artifact.id, field):
            passages.append({'evidence_artifact_id': artifact.id, 'kind': artifact.kind})
    return {'question': question, 'original_reads': passages,
            'clarifications': clarification_choices(row),
            'linked_searches': _linked_search_attempts(row, question)}
