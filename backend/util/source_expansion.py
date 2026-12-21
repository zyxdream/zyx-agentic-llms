"""Deterministic expansion of recorded originals; no model calls or source fetching."""
import copy
import json
import re
import uuid

from flask import current_app

from backend.database import db
from backend.models import AgentArtifact, AgentStep
from backend.util import workspace_service as service, source_context, passage_references as passages
from backend.util.tool_errors import ToolExecutionError

KIND = 'source_expansion'


def _check(ops):
    if service.current_execution():
        service.validate_execution(lock=True)
    else:
        service.validate(ops.row)


def controller_read_budget(ops):
    """Use the input that issued this call, not a guessed source-token quota."""
    from backend.ai import token_budget, agent_tools
    from backend.util.agent_context import COMPACTION_RATIO, SUMMARY_TOKENS
    from backend.util.tool_errors import controller_output
    fallback = {'basis': 'legacy_unmeasured', 'available_tokens': None}
    if not getattr(ops.step, 'call_id', None):
        return fallback
    model_step = (AgentStep.query.filter_by(run_id=ops.row.id, kind='model', state='ready')
                  .filter(AgentStep.sequence < ops.step.sequence).order_by(AgentStep.sequence.desc()).first())
    if model_step is None:
        return fallback
    checkpoint = json.loads(model_step.result_json or '{}')
    output = checkpoint.get('output', [])
    if not isinstance(output, list) or not any(isinstance(item, dict) and item.get('type') == 'function_call'
                                             and item.get('call_id') == ops.step.call_id for item in output):
        return fallback
    diagnostics = checkpoint.get('decision_diagnostics')
    sizing = diagnostics.get('context_budget') if isinstance(diagnostics, dict) else None
    if not isinstance(sizing, dict):
        return fallback
    model = ops.model_setting('controller')['model']
    current_allowance = token_budget.usable_input_budget({'model': model})
    keys = ('usable_input_tokens', 'estimated_input_tokens', 'tool_schema_tokens')
    if (sizing.get('model') != model or current_allowance is None
            or any(type(sizing.get(key)) is not int or sizing[key] < 0 for key in keys)):
        return fallback
    allowance = min(current_allowance, sizing['usable_input_tokens'])
    schemas = token_budget.estimate_text_tokens(agent_tools.definitions(ops.row))
    decision_tokens = token_budget.estimate_text_tokens(output)
    consumed = sizing['estimated_input_tokens'] + decision_tokens
    sibling_tokens = 0
    completed = (AgentStep.query.filter_by(run_id=ops.row.id, kind='tool', state='ready')
                 .filter(AgentStep.sequence > model_step.sequence, AgentStep.sequence < ops.step.sequence).all())
    for step in completed:
        sibling_tokens += token_budget.estimate_text_tokens({'type': 'function_call_output', 'call_id': step.call_id,
                                                            'output': controller_output(step.result_json)})
    consumed += sibling_tokens
    # The existing margin also cushions changing pinned status/schema metadata.
    available = (int(allowance * COMPACTION_RATIO) - consumed
                 - max(0, schemas - sizing['tool_schema_tokens']) - token_budget.SAFETY_MARGIN)
    current_available = max(0, available)
    fixed = sizing.get('fixed_input_tokens')
    if type(fixed) is int and 0 <= fixed < sizing['estimated_input_tokens']:
        # Older groups can be compacted by the existing controller path. Keep
        # the entire new tool group, summary and potential notes growth small
        # enough to survive that compaction without summarizing the new original.
        notes_reserve = int(current_app.config.get('READING_NOTES_BRIEF_TOKENS', 8000))
        after_compaction = (int(allowance * COMPACTION_RATIO) - fixed - decision_tokens - sibling_tokens
                            - max(0, schemas - sizing['tool_schema_tokens']) - token_budget.SAFETY_MARGIN
                            - SUMMARY_TOKENS - notes_reserve)
        available = max(available, after_compaction)
    return {'basis': 'controller_context', 'available_tokens': max(0, available),
            'current_available_tokens': current_available}


def context_range(manifest, match):
    """Use native structure, or actual paragraph separators when blocks are absent."""
    if not manifest.get('blocks'):
        text = manifest['text']
        stops = [0, *[m.end() for m in re.finditer(r'\n[\t \r]*\n', text)], len(text)]
        manifest = {**manifest, 'blocks': [{'start': lo, 'end': hi}
                    for lo, hi in zip(stops, stops[1:]) if lo < hi]}
    return source_context.reading_context_range(manifest, match)


def fit_context(ops, body, blocks, lo, stop, budget, build, *, error_code='source_expansion_context_capacity', legacy_characters=12_000):
    """Choose a complete requested span or a capacity-required continuation."""
    from backend.ai.token_budget import estimate_text_tokens
    from backend.util.tool_errors import ToolExecutionError
    if budget['basis'] == 'legacy_unmeasured':
        return build(min(stop, lo + legacy_characters))
    available = budget['available_tokens']
    def capacity_error():
        return ToolExecutionError(error_code,
            'An original reading fragment and its metadata cannot fit current controller headroom.',
            issues=[{'path': ['reading_budget'], 'code': 'insufficient_context_headroom', **budget}],
            next_action='Preserve the original source. Existing controller context management may make room for another read; '
                        'this is not source unavailability or a phrase miss. No passage was marked returned.')
    if available <= 0:
        raise capacity_error()
    full = build(stop)
    if full[1]['reading_budget']['estimated_reply_tokens'] <= available:
        return full
    low, high, best = lo, stop - 1, None
    while low < high:
        _check(ops)
        mid = (low + high + 1) // 2
        candidate = build(mid)
        if candidate[1]['reading_budget']['estimated_reply_tokens'] <= available:
            low, best = mid, candidate
        else:
            high = mid - 1
    if low > lo:
        candidate = build(low)
        if candidate[1]['reading_budget']['estimated_reply_tokens'] <= available:
            best = candidate
    if best is None:
        raise capacity_error()
    endpoint = best[0]['end']
    boundaries = sorted({b['end'] for b in blocks if lo < b['end'] <= stop}
                        | {lo + m.end() for m in re.finditer(r'\n[\t \r]*\n', body[lo:stop])} | {stop})
    before = max((p for p in boundaries if lo < p <= endpoint), default=None)
    after = next((p for p in boundaries if p > endpoint), stop)
    # Keep a complete boundary when possible. An oversized following unit may
    # be split without discarding useful preceding heading/context text.
    if before is not None and estimate_text_tokens(body[before:after]) <= available:
        aligned = build(before)
        if aligned[1]['reading_budget']['estimated_reply_tokens'] <= available:
            return aligned
    return best


def _identity(parent, label):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, parent + ':' + label))


def _origins(values):
    result = []
    for item in values:
        existing = next((p for p in result if p['artifact_id'] == item['artifact_id']), None)
        if existing is None:
            result.append(copy.deepcopy(item))
        else:
            existing['passage_ids'] = list(dict.fromkeys(existing['passage_ids'] + item['passage_ids']))
    return result


def _resolve(ops, selections):
    """Recheck original-read proof before broadening; catalogues grant no access."""
    from backend.util import research_follow_up
    try:
        selected = research_follow_up._selected_evidence(ops, selections)
    except ToolExecutionError as exc:
        issues = copy.deepcopy(exc.details.get('issues', []))
        for issue in issues:
            if issue.get('path', [None])[0] == 'evidence_selections':
                issue['path'][0] = 'selections'
        raise ToolExecutionError('source_expansion_invalid_selections',
            'Correct all invalid original-passage selections.', issues=issues,
            next_action='Use passage IDs from an authorized successful original read. Missing catalogues require a new original read.') from exc
    plan, sources = [], {}
    for evidence in selected:
        origin = {'artifact_id': evidence['artifact_id'], 'passage_ids': [evidence['passage_id']]}
        if evidence['kind'] == 'uploaded':
            doc = ops.document(evidence['file_id'])
            key = 'upload:' + doc['file_id'] + ':' + doc['artifact_id']
            sources[key] = {'origin': 'uploaded', 'doc': doc, 'manifest': doc['manifest']}
            identity = {'source_key': key, 'origin': 'uploaded', 'file_id': doc['file_id'],
                        'prepared_artifact_id': doc['artifact_id'], 'text_digest': passages.digest(doc['manifest']['text'])}
        else:
            from backend.domains.legal import authority_research as authority
            _, step, value = research_follow_up._get_artifact(ops.row, evidence['artifact_id'], allow_earlier=True)
            cache_id = value.get('source_artifact_id')
            try:
                cached = authority.resolve_artifact(ops, cache_id, authority.SOURCE_KIND)
            except ValueError as exc:
                raise ToolExecutionError('source_expansion_cache_unavailable',
                    'The exact saved source cache for this passage is unavailable.',
                    issues=[{'path': ['selections'], 'code': 'unavailable_original_cache',
                             'artifact_id': evidence['artifact_id'], 'source_artifact_id': cache_id}],
                    next_action='Select an available successful original read. Use the existing source-reading tools '
                                'to obtain a new original read if needed; expansion does not fetch a replacement.') from exc
            text = cached.get('text')
            if (cached.get('role') != 'source_cache' or cached.get('status') != 'read'
                    or not isinstance(text, str) or cached.get('source_id') != value.get('source_id')
                    or cached.get('opinion_id') != value.get('opinion_id')
                    or not 0 <= value['start'] < value['end'] <= len(text)
                    or text[value['start']:value['end']] != value['text']
                    or (value.get('text_sha256') and value['text_sha256'] != passages.digest(text))):
                raise ValueError('The exact cached original no longer matches this passage. Read an available original to obtain new passage IDs.')
            research_id = json.loads(step.result_json)['research_id']
            record = authority.resolve_artifact(ops, research_id, authority.RESEARCH_KIND)
            source = next((s for s in record['sources'] if s['id'] == value['source_id']), None)
            if source is None or not any(c.get('artifact_id') == cache_id for c in source.get('cached_sources', [])):
                raise ValueError('The selected passage cache is not recorded under its original research source.')
            key = 'external:' + cache_id
            sources[key] = {'origin': 'external', 'manifest': cached, 'cached': cached,
                            'research_id': research_id, 'source_id': value['source_id'],
                            'identity_key': source['identity_key']}
            identity = {'source_key': key, 'origin': 'external', 'source_artifact_id': cache_id,
                        'source_id': value['source_id'], 'opinion_id': value.get('opinion_id'),
                        'text_digest': passages.digest(text)}
        context = context_range(sources[key]['manifest'], {'start': evidence['quote_start'], 'end': evidence['quote_end']})
        target = {**identity, **context, 'expanded_from': [origin]}
        # Preserve first selection order while merging touching contexts only.
        matches = []
        changed = True
        while changed:
            changed = False
            for i, previous in enumerate(plan):
                if (i not in matches and previous['source_key'] == key
                        and previous['start'] <= target['end'] and target['start'] <= previous['end']):
                    matches.append(i)
                    target['start'] = min(target['start'], previous['start'])
                    target['end'] = max(target['end'], previous['end'])
                    changed = True
        if matches:
            first = min(matches)
            target['expanded_from'] = _origins([p for i in sorted(matches) for p in plan[i]['expanded_from']] + [origin])
            plan = [p for i, p in enumerate(plan) if i not in matches or i == first]
            plan[first] = target
        else:
            plan.append(target)
    if not plan:
        raise ValueError('Select at least one recorded original passage.')
    return plan, sources


def _measure(ops, observation):
    from backend.ai.token_budget import estimate_text_tokens
    budget = observation['reading_budget']
    while True:
        count = estimate_text_tokens({'type': 'function_call_output', 'call_id': getattr(ops.step, 'call_id', None),
                                      'output': service.encode(observation)})
        if count <= budget['estimated_reply_tokens']:
            return
        budget['estimated_reply_tokens'] = count
        budget['history_compaction_may_be_needed'] = (
            budget['basis'] == 'controller_context' and count > budget.get('current_available_tokens', count))


def _upload(ops, source, target, start, decorate):
    doc, manifest = source['doc'], source['manifest']
    budget, uid = controller_read_budget(ops), str(uuid.uuid4())
    def build(end):
        _check(ops)
        ref = {'file_id': doc['file_id'], 'prepared_artifact_id': doc['artifact_id'],
               'filename': doc['filename'], 'start': start, 'end': end,
               'extraction': manifest.get('extraction')}
        index = passages.catalogue(manifest['text'], f"{doc['file_id']}:{doc['artifact_id']}",
                                   start=start, end=end, blocks=manifest['blocks'])
        stored = {'kind': 'source', 'text': source_context.format_document(doc, [{'start': start, 'end': end}], doc['filename']),
                  'references': [ref], 'passage_catalogues': [{'file_id': doc['file_id'],
                      'prepared_artifact_id': doc['artifact_id'], 'catalogue': index}],
                  'reading_context': {'start': target['start'], 'end': target['end']},
                  'reading_context_complete': end == target['end'], 'start': start, 'end': end,
                  'coverage': 'Only this returned original interval; pending expansion contexts are not read.',
                  'reading_budget': {**budget, 'estimated_reply_tokens': 0, 'history_compaction_may_be_needed': False,
                      'split_reason': 'none' if end == target['end'] else
                                      'context_capacity' if budget['basis'] == 'controller_context' else 'legacy_unmeasured'}}
        observation = {**stored, 'artifact_id': uid, 'passage_catalogues': [
            {'file_id': doc['file_id'], 'catalogue': passages.catalogue_view(index)}]}
        decorate(stored, observation, end)
        _measure(ops, observation)
        return stored, observation
    stored, observation = fit_context(ops, manifest['text'], manifest['blocks'], start, target['end'], budget, build)
    ops.save('source', stored, artifact_id=uid)
    return observation


def _external(ops, source, target, start, decorate):
    from backend.domains.legal import authority_research as authority, authority_sources
    parent = authority.lineage_head(ops, source['research_id'], source_id=source['source_id'],
                                    identity_key=source['identity_key'])
    record = copy.deepcopy(authority.resolve_artifact(ops, parent, authority.RESEARCH_KIND))
    entry = next(s for s in record['sources'] if s['id'] == source['source_id'])
    cached = source['cached']
    opinion_id, opinion_type = cached.get('opinion_id'), cached.get('opinion_type')
    identity = {k: copy.deepcopy(entry[k]) for k in (*authority.CASE_IDENTIFICATION_FIELDS, 'viewer_url', 'observations') if k in entry}
    opinion_meta = (authority_sources.opinion_catalogue(entry, selected_id=opinion_id, selected_type=opinion_type)
                    if entry.get('type') == 'courtlistener' else {})
    if opinion_id is not None:
        opinion_meta['opinion_role'] = authority_sources.opinion_role(opinion_type)
    return authority._deliver_passage(ops, record=record, source=entry, parent=parent, fetched=cached,
        cache_id=target['source_artifact_id'], context={'start': start, 'end': target['end']},
        match_info={'query': None, 'match_found': None, 'original_query_found': None, 'matched_query': None,
                    'match_start': None, 'match_end': None, 'matched_published_pages': None, 'page_evidence': []},
        identity=identity, opinion_meta=opinion_meta, selected_id=opinion_id, selected_type=opinion_type,
        text_origin='saved_text', read_end=target['end'], decorate=decorate)


def read(ops, args):
    """Return one ordinary original-read artifact, with optional saved continuation."""
    _check(ops)
    if args.continuation_id is not None:
        cursor = ops.artifact(args.continuation_id, kind=KIND)
        if cursor.get('role') != 'cursor':
            raise ValueError('Use a continuation_id from next_read, not an expansion root or page.')
        root = ops.artifact(cursor['root_id'], kind=KIND)
        if root.get('role') != 'root':
            raise ValueError('Expansion root is unavailable.')
        selections = [passages.EvidenceSelection.model_validate(v) for v in root['selections']]
        plan, sources = _resolve(ops, selections)
        if plan != root['plan']:
            raise ValueError('The expansion no longer matches its recorded source versions. Start from current original-read passage IDs.')
        checkpoint = AgentArtifact.query.filter_by(run_id=ops.row.id, id=_identity(args.continuation_id, 'page'), kind=KIND).first()
        if checkpoint is not None:
            return json.loads(checkpoint.content_json)['response']
        root_id, cursor_id = cursor['root_id'], args.continuation_id
    else:
        selections = args.selections
        plan, sources = _resolve(ops, selections)
        root_id = str(uuid.uuid4())
        cursor_id = _identity(root_id, '0:' + str(plan[0]['start']))
        root = {'kind': KIND, 'role': 'root', 'selections': [s.model_dump() for s in selections], 'plan': plan}
        cursor = {'kind': KIND, 'role': 'cursor', 'root_id': root_id, 'index': 0, 'position': plan[0]['start']}
    index, start = cursor['index'], cursor['position']
    if type(index) is not int or not 0 <= index < len(plan) or not plan[index]['start'] <= start < plan[index]['end']:
        raise ValueError('Expansion cursor is outside the recorded context.')
    target = plan[index]
    def following(end):
        next_index = index + 1 if end == target['end'] else index
        if next_index == len(plan):
            return None, None
        position = plan[next_index]['start'] if next_index != index else end
        uid = _identity(root_id, f'{next_index}:{position}')
        return uid, {'kind': KIND, 'role': 'cursor', 'root_id': root_id, 'index': next_index, 'position': position}
    def decorate(stored, observation, end):
        uid, _ = following(end)
        extra = {'expanded_from': target['expanded_from'],
                 'next_read': ({'artifact_id': None, 'ranges': [], 'start': 0, 'end': None,
                                'selections': [], 'continuation_id': uid} if uid else None),
                 'reading_context': {'start': target['start'], 'end': target['end']},
                 'reading_context_complete': end == target['end']}
        stored.update(copy.deepcopy(extra))
        observation.update(copy.deepcopy(extra))
        if target['origin'] == 'external':
            observation.update(kind='authority_source', artifact_id=observation['passage_artifact_id'])
    source = sources[target['source_key']]
    result = (_upload(ops, source, target, start, decorate) if target['origin'] == 'uploaded'
              else _external(ops, source, target, start, decorate))
    if args.continuation_id is None:
        ops.save(KIND, root, artifact_id=root_id)
        ops.save(KIND, cursor, artifact_id=cursor_id)
    next_id, next_cursor = following(result['end'])
    if next_cursor is not None:
        ops.save(KIND, next_cursor, artifact_id=next_id)
    ops.save(KIND, {'kind': KIND, 'role': 'page', 'response': result}, artifact_id=_identity(cursor_id, 'page'))
    return result
