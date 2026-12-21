"""Scoped lexical retrieval and immutable, token-bounded result pages.

No provider calls or interpretation of prose locations. Candidate coordinates
always belong to canonical source text. Search artifacts are navigation state.
"""
from __future__ import annotations

import copy
import json
import re
import uuid
from bisect import bisect_left, bisect_right
from collections import defaultdict, deque

from flask import current_app

from backend.ai.token_budget import estimate_text_tokens, usable_input_budget
from backend.database import db
from backend.models import AgentArtifact, AgentStep, DocumentSummarySegment
from backend.util import workspace_service as service, prepared_retrieval as retrieval, source_context
from backend.util.bm25_search import compute_bm25_scores, _tokenize
from backend.util.source_matching import normalized_source_search
from backend.util.source_capabilities import location_capabilities

STATE_KIND = 'source_search'
PAGE_KIND = 'search_response'


def identity(parent, label):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, parent + ':' + label))


def inside(span, scope):
    return scope['start'] <= span['start'] and span['end'] <= scope['end']


def shared_read_more(previous, desired, limits):
    """Shared displayed text must not broaden either request's restriction."""
    return {**previous,
            'start': max(min(previous['start'], desired['start']), max(s['start'] for s in limits)),
            'end': min(max(previous['end'], desired['end']), min(s['end'] for s in limits))}


def source_blocks(doc, start, end):
    """Reuse the parser's ordered coordinates rather than rescanning per hit."""
    if '_block_index' not in doc:
        blocks = [b for b in doc['manifest']['blocks'] if b['start'] < b['end']]
        doc['_block_index'] = (blocks, [b['start'] for b in blocks], [b['end'] for b in blocks])
    blocks, starts, ends = doc['_block_index']
    return blocks, bisect_right(ends, start), bisect_left(starts, end)


def container(manifest, block):
    """Only encoded structure may authorize cross-block phrase matching."""
    kind = manifest.get('source_format')
    if kind == 'docx':
        return ('docx', block.get('part'), block.get('cell_id'), tuple(block.get('heading_path', [])))
    if kind == 'txt':
        return ('txt',)
    # PDF geometric order does not establish adjacency across columns. Within a
    # native PDF block, line breaks already remain available to the matcher.
    return ('block', block['id'])


def structural_spans(manifest, scope):
    spans = []
    for b in manifest['blocks']:
        lo, hi = max(b['start'], scope['start']), min(b['end'], scope['end'])
        if lo >= hi:
            continue
        key = container(manifest, b)
        if (spans and spans[-1]['container'] == key
                and not manifest['text'][spans[-1]['end']:lo].strip()):
            spans[-1]['end'] = hi
        else:
            spans.append({'start': lo, 'end': hi, 'container': key})
    return spans


def resolve_location(manifest, location):
    blocks = [b for b in manifest['blocks'] if b['end'] > b['start']
              and (location['part'] is None or b.get('part') == location['part'])]
    kind, value = location['kind'], location['value']
    groups = []
    if kind in {'pdf_page', 'page_label'}:
        if kind == 'pdf_page':
            pages = [int(value)] if value.isdecimal() and int(value) > 0 else []
        else:
            pages = [p['page'] for p in manifest.get('structure', {}).get('pages', [])
                     if p.get('page_label') == value]
        for page in pages:
            chosen = [b for b in blocks if b.get('page') == page]
            if chosen:
                groups.append({'start': chosen[0]['start'], 'end': chosen[-1]['end']})
    elif kind == 'docx_table':
        tables = manifest.get('structure', {}).get('tables', [])
        ids = {t['id'] for t in tables if t['id'] == value}
        while True:
            expanded = ids | {t['id'] for t in tables if t.get('parent_table_id') in ids}
            if expanded == ids:
                break
            ids = expanded
        chosen = [b for b in blocks if b.get('table_id') in ids]
        if chosen:
            groups.append({'start': chosen[0]['start'], 'end': chosen[-1]['end']})
    else:
        for index, b in enumerate(blocks):
            number = b.get('numbering') or {}
            label = number.get('label')
            numeric = None
            if number.get('status') == 'resolved' and number.get('template', '').count('%1') == 1:
                prefix, suffix = number['template'].split('%1')
                if label is not None:
                    numeric = label[len(prefix):len(label) - len(suffix) if suffix else None]
            matched = ((kind == 'block' and b['id'] == value)
                       or (kind == 'heading' and manifest.get('source_format') == 'docx' and b.get('heading') == value)
                       or (kind == 'document_paragraph' and number.get('status') == 'resolved'
                           and value in {label, numeric}))
            if not matched:
                continue
            end = b['end']
            if kind == 'heading':
                end = b['end']
                for following in blocks[index + 1:]:
                    if following.get('part') != b.get('part'):
                        break
                    if following.get('heading') and following.get('level', 1) <= b.get('level', 1):
                        break
                    end = following['end']
            groups.append({'start': b['start'], 'end': end})
    groups = list({(s['start'], s['end']): s for s in groups}.values())
    status = 'resolved' if len(groups) == 1 else 'ambiguous' if groups else 'unresolved'
    capability = location_capabilities(manifest)[kind]['status']
    if groups:
        reason, message = ('location_resolved', 'Saved structure resolved this location.') if len(groups) == 1 else (
            'multiple_location_candidates', 'Several saved locations match; none was selected automatically.')
    elif capability in {'unavailable', 'unknown'}:
        reason, message = ('location_index_unavailable', 'This preparation provides no index for this location kind.') if capability == 'unavailable' else (
            'location_index_unknown', 'Saved metadata does not establish support for this location kind.')
    elif location['part'] is not None and not blocks:
        reason, message = 'part_not_recorded', 'The requested document part has no readable blocks in this preparation.'
    else:
        reason, message = 'location_value_unresolved', 'The requested value was not resolved in the recorded index; this does not establish absence from the document.'
    return {'location': location, 'status': status, 'reason': reason, 'message': message,
            'candidates': groups}


def occurrences(text, phrase, scope, tolerant=False):
    body = text[scope['start']:scope['end']]
    if tolerant:
        body, positions = normalized_source_search(body)
        phrase = normalized_source_search(phrase)[0].strip()
    if not phrase:
        return
    offset = 0
    while (found := body.find(phrase, offset)) >= 0:
        end = found + len(phrase)
        yield {'start': scope['start'] + (positions[found] if tolerant else found),
               'end': scope['start'] + (positions[end - 1] + 1 if tolerant else end)}
        offset = found + 1  # Preserve distinct overlapping occurrences.


def context_range(doc, match, scope):
    if '_reading_context_index' not in doc:
        doc['_reading_context_index'] = source_context.reading_context_index(doc['manifest'])
    return source_context.reading_context_range(doc['manifest'], match, scope,
                                               index=doc['_reading_context_index'])


def find_candidates(doc, request, scope, location_index, hinted):
    manifest, text = doc['manifest'], doc['manifest']['text']
    records = []
    def add(match, method, query_index=None, score=0):
        anchor = match['start']
        if method == 'bm25_block':
            terms = _tokenize(request['query_candidates'][query_index])
            first = re.search('|'.join(re.escape(t) for t in terms), text[match['start']:match['end']], re.I) if terms else None
            if first:
                anchor += first.start()
        records.append({'file_id': doc['file_id'], 'prepared_artifact_id': doc['artifact_id'],
            'match_range': match, 'context_range': context_range(doc, match, scope),
            'allowed_range': scope, 'score': score, 'anchor': anchor,
            'attribution': {'request_id': request['request_id'], 'location_index': location_index,
                'method': method, 'query_index': query_index, 'in_hinted_location': hinted,
                'match_range': match}})
    if not request['query_candidates'] and request['exact_phrase'] is None:
        add(scope, 'location')
        records[-1]['context_range'] = dict(scope)
        return records
    if request['exact_phrase'] is not None:
        seen = set()
        for span in structural_spans(manifest, scope):
            for tolerant in (False, True):
                for match in occurrences(text, request['exact_phrase'], span, tolerant):
                    key = (match['start'], match['end'])
                    if key not in seen:
                        seen.add(key)
                        add(match, 'formatting_tolerant_phrase' if tolerant else 'literal_phrase', score=2)
    blocks, first, stop = source_blocks(doc, scope['start'], scope['end'])
    items = [{'id': b['id'], 'content': text[max(b['start'], scope['start']):min(b['end'], scope['end'])],
              'start': max(b['start'], scope['start']), 'end': min(b['end'], scope['end'])}
             for b in blocks[first:stop]]
    for qi, query in enumerate(request['query_candidates']):
        navigation = compute_bm25_scores(doc.get('navigation_sections', []), _tokenize(query))
        for hit in compute_bm25_scores(items, _tokenize(query)):
            add({'start': hit['start'], 'end': hit['end']}, 'bm25_block', qi, hit['bm25_score'])
            # Section summaries break ties among original-word matches; they
            # never manufacture original matches or establish phrase wording.
            records[-1]['navigation_score'] = sum(s['bm25_score'] for s in navigation
                if s['start'] < hit['end'] and s['end'] > hit['start'])
    return sorted(records, key=candidate_order)


def candidate_order(candidate):
    return ({'location': 0, 'literal_phrase': 0, 'formatting_tolerant_phrase': 1, 'bm25_block': 2}[candidate['attribution']['method']],
            -candidate['score'], -candidate.get('navigation_score', 0), candidate['file_id'],
            candidate['match_range']['start'], candidate['attribution']['query_index'] or 0)


def outcome_events(outcome, allowance):
    """Large ambiguity lists are delivery metadata, not a reason to drop scope."""
    if estimate_text_tokens(outcome) <= allowance // 2:
        return [{'type': 'outcome', 'value': outcome}]
    candidates = outcome['candidates']
    header = {**outcome, 'candidates': [], 'candidate_count': len(candidates), 'candidate_details_pending': bool(candidates)}
    events = [{'type': 'outcome', 'value': header}]
    for index, candidate in enumerate(candidates):
        events.append({'type': 'outcome', 'value': {
            'request_id': outcome['request_id'], 'location_index': outcome['location_index'],
            'status': outcome['status'], 'candidate_index': index, 'candidate_count': len(candidates),
            'candidates': [candidate], 'detail': True}})
    return events


def build_state(documents, args, allowance, check=lambda: None):
    request_streams, execution, searched = [], [], set()
    location_counts = defaultdict(int)
    for request in args['requests']:
        buckets, resolved = [], []
        for index, location in enumerate(request['locations']):
            check()
            doc = documents[location['file_id']]
            outcome = resolve_location(doc['manifest'], location)
            location_counts[outcome['status']] += 1
            outcome.update(request_id=request['request_id'], location_index=index)
            candidates = []
            if outcome['status'] == 'resolved':
                searched.add(location['file_id'])
                span = outcome['candidates'][0]
                resolved.append((location['file_id'], span))
                candidates = find_candidates(doc, request, span, index, request['location_use'] == 'hint')
            outcome['match_count'] = len({(c['file_id'], c['match_range']['start'], c['match_range']['end']) for c in candidates})
            if outcome['status'] == 'resolved' and not candidates:
                outcome.update(reason='no_matching_evidence',
                               message='The location resolved, but these search expressions found no matching evidence in its readable text.')
            buckets.append(deque(outcome_events(outcome, allowance) +
                                 [{'type': 'hit', 'value': c} for c in candidates]))
        if request['location_use'] in {'none', 'hint'}:
            candidates = []
            # Location-only hints cannot invent a query for the rest of a file.
            if request['query_candidates'] or request['exact_phrase'] is not None:
                for uid, doc in documents.items():
                    check()
                    searched.add(uid)
                    found = find_candidates(doc, request, {'start': 0, 'end': len(doc['manifest']['text'])}, None, False)
                    candidates.extend(c for c in found if not any(uid == f and inside(c['match_range'], s) for f, s in resolved))
            candidates.sort(key=candidate_order)
            broad = deque({'type': 'hit', 'value': c} for c in candidates)
            if request['query_candidates'] or request['exact_phrase'] is not None:
                broad.appendleft({'type': 'outcome', 'value': {'request_id': request['request_id'],
                    'location_index': None, 'status': 'searched', 'match_count': len(candidates), 'candidates': [],
                    'reason': 'evidence_found' if candidates else 'no_matching_evidence',
                    'message': 'Matching evidence found in selected files.' if candidates else
                               ('No additional matching evidence outside the resolved hinted locations.' if request['locations'] else
                                'These search expressions found no matching evidence in the readable selected files.')}})
            # Hinted location streams are exhausted before the broader stream.
            broader = broad
        else:
            broader = deque()
        stream = deque()
        while any(buckets):
            for bucket in buckets:
                if bucket:
                    event = bucket.popleft()
                    stream.append(event)
                    if event['type'] == 'outcome' and bucket and bucket[0]['type'] == 'hit':
                        stream.append(bucket.popleft())
        stream.extend(broader)
        request_streams.append(stream)
    events = []
    while any(request_streams):
        for stream in request_streams:
            if stream:
                events.append(stream.popleft())
    for uid, doc in documents.items():
        extraction = doc['manifest'].get('extraction', {})
        execution.append({'file_id': uid, 'prepared_artifact_id': doc['artifact_id'],
                          'extraction_status': extraction.get('status', 'unverified'),
                          'extraction_gap_count': len(extraction.get('gaps', []))})
    gap_details = [{'file_id': uid, 'prepared_artifact_id': doc['artifact_id'], 'gap': gap}
                   for uid, doc in documents.items() for gap in doc['manifest'].get('extraction', {}).get('gaps', [])]
    events += [{'type': 'scope', 'value': e} for e in execution + gap_details]
    return {'kind': STATE_KIND, 'arguments': args, 'versions': {uid: d['artifact_id'] for uid, d in documents.items()},
            'allowance': allowance, 'events': events, 'execution': execution,
            'searched_files': sorted(searched), 'location_counts': dict(location_counts),
            'extraction_gap_documents': sum(e['extraction_status'] != 'complete' for e in execution)}


def result_for(doc, start, end, candidate):
    manifest = doc['manifest']
    all_blocks, first, stop = source_blocks(doc, start, end)
    blocks = all_blocks[first:stop]
    locations = []
    for b in blocks:
        location = {k: b[k] for k in ('page', 'part', 'table_id', 'row', 'cell', 'note_id') if k in b}
        if b.get('numbering', {}).get('status') == 'resolved':
            location['numbered_label'] = b['numbering']['label']
        if manifest.get('source_format') == 'docx' and b.get('heading'):
            location['heading'] = b['heading']
        if 'page' in b:
            page = next((p for p in manifest.get('structure', {}).get('pages', []) if p['page'] == b['page']), {})
            if page.get('page_label'):
                location['page_label'] = page['page_label']
        if location and location not in locations:
            locations.append(location)
    match, context = candidate['match_range'], candidate['context_range']
    return {'result_id': identity(doc['file_id'] + ':' + doc['artifact_id'], f'{start}:{end}'),
            'file_id': doc['file_id'], 'prepared_artifact_id': doc['artifact_id'], 'filename': doc['filename'],
            'offsets': {'start': start, 'end': end}, 'block_ids': [b['id'] for b in blocks],
            'native_locations': locations, 'excerpt': manifest['text'][start:end],
            'extraction_status': manifest.get('extraction', {}).get('status', 'unverified'),
            'extraction_gap_count': len(manifest.get('extraction', {}).get('gaps', [])),
            'clipped': {'before': start > context['start'], 'after': end < context['end']},
            'match_fully_displayed': start <= match['start'] and match['end'] <= end,
            'read_more': {'file_id': doc['file_id'], **context}, 'attributions': [candidate['attribution']]}


def assemble(results, outcomes, state, pending, token):
    requests = {}
    questions = {r['request_id']: r['question'] for r in state['arguments']['requests']}
    for outcome in outcomes:
        rid = outcome['request_id']
        requests.setdefault(rid, {'request_id': rid, 'question': questions[rid], 'location_outcomes': [], 'result_ids': []})['location_outcomes'].append(outcome)
    matches = {}
    for result in results:
        for attr in result['attributions']:
            record = requests.setdefault(attr['request_id'], {'request_id': attr['request_id'], 'question': questions[attr['request_id']], 'location_outcomes': [], 'result_ids': []})
            if result['result_id'] not in record['result_ids']:
                record['result_ids'].append(result['result_id'])
        uid = result['file_id']
        record = matches.setdefault(uid, {'file_id': uid, 'filename': result['filename'],
            'prepared_artifact_id': result['prepared_artifact_id'], 'ranges': [],
            'coverage': 'Selected excerpts only; not complete source review.', 'limitations': []})
        if result['offsets'] not in record['ranges']:
            record['ranges'].append(result['offsets'])
    remaining = {(e['value']['file_id'], e['value']['prepared_artifact_id'],
                  e['value']['context_range']['start'], e['value']['context_range']['end'])
                 for e in pending if e['type'] == 'hit'}
    response = {'execution': {'status': 'complete',
                          'requested_scope_searched': not (state['location_counts'].get('unresolved') or state['location_counts'].get('ambiguous')),
                          'selected_document_count': len(state['versions']),
                          'searched_document_count': len(state['searched_files']),
                          'location_counts': state['location_counts'],
                          'documents_with_extraction_gaps': state['extraction_gap_documents']},
            'delivery': 'partial' if pending else 'complete',
            'scope_details': state['execution'] if not state.get('execution_delivered') else [],
            'requests': list(requests.values()), 'results': results, 'matches': list(matches.values()),
            'has_more': bool(pending), 'continuation_id': token if pending else None,
            'remaining_candidates': len(remaining),
            'remaining_metadata': sum(e['type'] != 'hit' for e in pending),
            'coverage': 'Search execution and excerpt delivery do not establish substantive review completeness. '
                        'clipped describes delivery of the selected reading context, not a complete logical section. '
                        'Surrounding PDF pages do not establish cross-column phrase continuity.',
            'budget': {'allowance': state['allowance'], 'estimated_tokens_used': 0}}
    if state.get('search_result_artifact_id'):
        response['search_result_artifact_id'] = state['search_result_artifact_id']
    return response


def measured(response):
    # Include the serialized accounting field itself in the estimate.
    for _ in range(3):
        response['budget']['estimated_tokens_used'] = estimate_text_tokens(service.encode(response))
    return response['budget']['estimated_tokens_used']


def pack_page(state, documents, token, *, page_artifact_id=None):
    cursor = state.get('cursor', 0)
    pending = [{**copy.deepcopy(e), '_event_index': i} for i, e in enumerate(state['events'][cursor:], cursor)]
    pending += copy.deepcopy(state.get('tails', []))
    results, outcomes = [], []
    allowance = state['allowance']
    # Scope detail is itself paginated metadata rather than an unbounded header.
    view_state = {**state, 'execution': [], 'execution_delivered': False,
                  'search_result_artifact_id': page_artifact_id}

    def render(rs, os, rest):
        response = assemble(rs, os, view_state, rest, token)
        measured(response)
        return response

    if measured(render([], [], pending)) > allowance:
        raise ValueError('Search response budget cannot fit its envelope; increase SOURCE_SEARCH_RESPONSE_TOKENS or reduce request metadata.')
    while pending:
        service.validate_execution()
        event = pending[0]
        rest = pending[1:]
        if event['type'] != 'hit':
            if event['type'] == 'scope':
                proposed = {**view_state, 'execution': view_state['execution'] + [event['value']]}
                response = assemble(public_results(results), outcomes, proposed, rest, token)
            else:
                response = assemble(public_results(results), outcomes + [event['value']], view_state, rest, token)
            if measured(response) > allowance:
                if not results and not outcomes and not view_state['execution']:
                    raise ValueError('One location outcome exceeds the response allowance; narrow or disambiguate the location.')
                break
            if event['type'] == 'scope':
                view_state['execution'].append(event['value'])
            else:
                outcomes.append(event['value'])
            pending = rest
            continue
        candidate = event['value']
        doc = documents[candidate['file_id']]
        desired = candidate['context_range']
        # Try reusing or mechanically merging an existing window first.
        merged = False
        for index, previous in enumerate(results):
            span = previous['offsets']
            if previous['file_id'] != candidate['file_id'] or previous['prepared_artifact_id'] != candidate['prepared_artifact_id']:
                continue
            if desired['start'] >= span['end'] or span['start'] >= desired['end']:
                continue
            union = {'start': min(span['start'], desired['start']), 'end': max(span['end'], desired['end'])}
            limits = previous['_limits'] + [candidate['allowed_range']]
            if not all(inside(union, limit) for limit in limits):
                union = None
            replacement = result_for(doc, union['start'], union['end'], candidate) if union else None
            if replacement is not None:
                replacement['attributions'] = previous['attributions'] + [candidate['attribution']]
                replacement['read_more'] = shared_read_more(previous['read_more'], desired, limits)
                replacement['clipped'] = {'before': union['start'] > replacement['read_more']['start'],
                                          'after': union['end'] < replacement['read_more']['end']}
                replacement['match_fully_displayed'] = all(inside(a['match_range'], union) for a in replacement['attributions'])
                replacement['_limits'] = limits
                proposed = results[:index] + [replacement] + results[index + 1:]
                if measured(render(public_results(proposed), outcomes, rest)) <= allowance:
                    results = proposed
                    pending, merged = rest, True
                    break
            # Reuse a clipped window when it already displays this occurrence
            # (or the block's actual lexical anchor). Preserve its match range.
            useful = (span['start'] <= candidate['anchor'] < span['end']
                      if candidate['attribution']['method'] == 'bm25_block'
                      else inside(candidate['match_range'], span))
            if candidate['attribution']['method'] == 'location':
                useful = False  # Its undisplayed portions still require delivery.
            if not useful or not inside(span, candidate['allowed_range']):
                continue
            replacement = copy.deepcopy(previous)
            replacement['attributions'] = previous['attributions'] + [candidate['attribution']]
            replacement['match_fully_displayed'] = all(inside(a['match_range'], span) for a in replacement['attributions'])
            replacement['_limits'] = previous['_limits'] + [candidate['allowed_range']]
            replacement['read_more'] = shared_read_more(previous['read_more'], desired, replacement['_limits'])
            replacement['clipped'] = {'before': span['start'] > replacement['read_more']['start'],
                                      'after': span['end'] < replacement['read_more']['end']}
            proposed = results[:index] + [replacement] + results[index + 1:]
            if measured(render(public_results(proposed), outcomes, rest)) <= allowance:
                results = proposed
                pending, merged = rest, True
                break
        if merged:
            continue
        # Share remaining space among outstanding requests, then locations. This
        # controls a batch, never the total amount of evidence for a document.
        active = {e['value']['attribution']['request_id'] for e in pending if e['type'] == 'hit'}
        current = measured(render(public_results(results), outcomes, pending))
        share = max(1, (allowance - current) // max(1, len(active)))
        if candidate['attribution']['method'] == 'location':
            start = desired['start']
        else:
            anchor = candidate['anchor']
            start = desired['start'] if estimate_text_tokens(doc['manifest']['text'][desired['start']:desired['end']]) <= share else anchor
        # Fit exact serialized cost, including references and match metadata.
        def remaining_for(end):
            if candidate['attribution']['method'] == 'location' and end < desired['end']:
                tail = copy.deepcopy(event)
                tail.pop('_event_index', None)
                tail['value']['context_range']['start'] = end
                return rest + [tail]
            return rest
        low, high, best = start + 1, desired['end'], None
        while low <= high:
            end = (low + high) // 2
            result = result_for(doc, start, end, candidate)
            trial = render(public_results(results) + [result], outcomes, remaining_for(end))
            if measured(trial) <= allowance and (estimate_text_tokens(result['excerpt']) <= share or len(active) == 1):
                best = result
                low = end + 1
            else:
                high = end - 1
        if best is None:
            if results or outcomes or view_state['execution']:
                break
            raise ValueError('Search result metadata exceeds the response budget; narrow the request.')
        best['_limits'] = [candidate['allowed_range']]
        # Two large matches can have the same desired window but differently
        # clipped displays. Coalesce those actual displays too, not just full
        # context windows, while retaining each match's original coordinates.
        coalesced = False
        for index, previous in enumerate(results):
            if previous['file_id'] != best['file_id'] or previous['prepared_artifact_id'] != best['prepared_artifact_id']:
                continue
            left, right = previous['offsets'], best['offsets']
            if left['end'] < right['start'] or right['end'] < left['start']:
                continue
            union = {'start': min(left['start'], right['start']), 'end': max(left['end'], right['end'])}
            limits = previous['_limits'] + best['_limits']
            if not all(inside(union, limit) for limit in limits):
                continue
            replacement = result_for(doc, union['start'], union['end'], candidate)
            attrs = previous['attributions'][:]
            if candidate['attribution'] not in attrs:
                attrs.append(candidate['attribution'])
            replacement.update(attributions=attrs, _limits=limits)
            replacement['read_more'] = shared_read_more(previous['read_more'], desired, limits)
            replacement['clipped'] = {'before': union['start'] > replacement['read_more']['start'],
                                      'after': union['end'] < replacement['read_more']['end']}
            replacement['match_fully_displayed'] = all(inside(a['match_range'], union) for a in attrs)
            proposed = results[:index] + [replacement] + results[index + 1:]
            if measured(render(public_results(proposed), outcomes, remaining_for(union['end']))) <= allowance:
                results = proposed
                best = replacement
                coalesced = True
                break
        if not coalesced:
            results.append(best)
        # Rotate to other requests before continuing a large location.
        pending = remaining_for(best['offsets']['end'])
    response = render(public_results(results), outcomes, pending)
    if measured(response) > allowance:
        raise ValueError('Search page exceeds its response allowance; narrow the request or increase SOURCE_SEARCH_RESPONSE_TOKENS.')
    next_cursor = next((e['_event_index'] for e in pending if '_event_index' in e), len(state['events']))
    next_state = {**state, 'cursor': next_cursor, 'tails': [e for e in pending if '_event_index' not in e]}
    return response, next_state


def public_results(results):
    return [{k: v for k, v in result.items() if k != '_limits'} for result in results]


def response_allowance(ops):
    configured = int(current_app.config.get('SOURCE_SEARCH_RESPONSE_TOKENS', 8000))
    budget = usable_input_budget({'model': ops.model_setting('controller')['model']})
    if budget is None:
        return configured
    through = (ops.context.get('working_context') or {}).get('through_sequence', -1)
    history = AgentStep.query.filter(AgentStep.run_id == ops.row.id, AgentStep.sequence > through).all()
    used = estimate_text_tokens(ops.context.get('input', []))
    used += sum(estimate_text_tokens(s.result_json or '') for s in history)
    return min(configured, max(0, budget - used - 2048))


def execute(ops, args):
    from backend.util import research_follow_up

    if args.action == 'new':
        for question_id in {request.follow_up_id for request in args.requests if request.follow_up_id}:
            research_follow_up.validate_question(ops.row, question_id)
        allowed = retrieval.authorized_artifacts(ops.snapshot, file_ids=args.file_ids or None)
        selected = set(allowed)
        if any(loc.file_id not in selected for r in args.requests for loc in r.locations):
            raise ValueError('Location files must belong to the selected authorized file set.')
        documents = {}
        for uid in allowed:
            service.validate_execution()
            documents[uid] = ops.document(uid)
            doc = documents[uid]
            keys = doc.get('artifact', {}).get('section_keys', [])
            doc['navigation_sections'] = []
            if keys:
                rows = DocumentSummarySegment.query.filter_by(document_id=uid, kind='section', state='ready').filter(
                    DocumentSummarySegment.segment_key.in_(keys)).all()
                for row in rows:
                    record = json.loads(row.result_json)
                    start, end = record.get('start'), record.get('end')
                    if type(start) is int and type(end) is int and 0 <= start < end <= len(doc['manifest']['text']):
                        doc['navigation_sections'].append({'id': row.segment_key, 'content': row.search_text or '',
                                                          'start': start, 'end': end})
        state = build_state(documents, args.model_dump(), response_allowance(ops), service.validate_execution)
        root = identity(ops.row.id, ops.step.id + ':search')
        if db.session.get(AgentArtifact, root) is None:
            ops.save(STATE_KIND, state, artifact_id=root)
    else:
        root = args.continuation_id
        state = ops.artifact(root, kind=STATE_KIND)
        if 'events' not in state:
            base = ops.artifact(state['root_id'], kind=STATE_KIND)
            if state['versions'] != base['versions']:
                raise ValueError('Search source versions changed; start a new search.')
            state = {**base, 'root_id': state['root_id'], 'cursor': state['cursor'], 'tails': state['tails']}
        allowed = retrieval.authorized_artifacts(ops.snapshot, file_ids=list(state['versions']))
        if {uid: a['entry']['artifact_id'] for uid, a in allowed.items()} != state['versions']:
            raise ValueError('Search source versions changed; start a new search.')
        documents = {uid: ops.document(uid) for uid in allowed}
    cached_id = identity(root, 'response')
    cached = AgentArtifact.query.filter_by(id=cached_id, run_id=ops.row.id, kind=PAGE_KIND).first()
    if cached is not None:
        response = json.loads(cached.content_json)['response']
    else:
        next_id = identity(root, 'next')
        response, next_state = pack_page(state, documents, next_id, page_artifact_id=cached_id)
        if response['has_more']:
            ops.save(STATE_KIND, {'kind': STATE_KIND, 'root_id': state.get('root_id', root),
                'versions': state['versions'], 'cursor': next_state['cursor'], 'tails': next_state['tails']}, artifact_id=next_id)
        ops.save(PAGE_KIND, {'kind': PAGE_KIND, 'response': response}, artifact_id=cached_id)

    linked = {}
    for request in state['arguments']['requests']:
        if question_id := request.get('follow_up_id'):
            linked.setdefault(question_id, set()).add(request['request_id'])
    for question_id, request_ids in linked.items():
        research_follow_up.link_search(ops, question_id, {**response,
            'requests': [request for request in response['requests'] if request['request_id'] in request_ids],
            'results': [item for item in response['results']
                        if any(attr['request_id'] in request_ids for attr in item['attributions'])]})
    return {**{key: value for key, value in response.items() if key != 'search_result_artifact_id'},
            'search_artifact_id': cached_id}
