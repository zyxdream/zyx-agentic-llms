"""Source-coordinate resolution, separate from legal interpretation and verification."""
from backend.util.source_matching import normalized_source_search

CONTEXT_CHARACTERS = 300


class ResolutionError(ValueError):
    def __init__(self, reason, message, *, candidates=()):
        super().__init__(message)
        self.reason, self.candidates = reason, list(candidates)


def matches(body, text, start, end):
    """Enumerate source occurrences once, preferring literal bounds at the same start."""
    query = text.strip()
    if not query:
        return []
    selected = {}
    raw = body[start:end]
    normalized, positions = normalized_source_search(raw)
    phrase = normalized_source_search(query)[0].strip()
    for method, haystack, needle in (
            ('literal', raw, query), ('formatting_tolerant', normalized, phrase)):
        if not needle:
            continue
        offset = 0
        while (found := haystack.find(needle, offset)) >= 0:
            stop = found + len(needle)
            lo = start + (found if method == 'literal' else positions[found])
            hi = start + (stop if method == 'literal' else positions[stop - 1] + 1)
            selected.setdefault(lo, {'start': lo, 'end': hi, 'method': method})
            offset = found + 1
    return [selected[key] for key in sorted(selected)]


def resolve_span(item, body, window, field, *, owned=True):
    unit = next((u for u in window['units'] if u['id'] == item.get('unit_id')), None)
    if unit is None:
        raise ResolutionError('invalid_unit', 'The reference has no supplied source unit.')
    if owned and not window['core_start'] <= unit['start'] < window['core_end']:
        return None
    text = item.get(field)
    if not isinstance(text, str) or not text.strip():
        raise ResolutionError('blank_text', 'The reference has no nonblank source text.')
    index = item.get('occurrence_index')
    if type(index) is not int or index < 1:
        raise ResolutionError('invalid_occurrence_index', 'An occurrence index must be a positive integer.')
    candidates = [m for m in matches(body, text, window['start'], window['end'])
                  if unit['start'] <= m['start'] < unit['end']]
    if index > len(candidates):
        reason = 'no_match' if not candidates else 'invalid_occurrence_index'
        raise ResolutionError(reason, 'The reference or occurrence index cannot be located in its source unit.', candidates=candidates)
    return candidates[index - 1]


def boundary_clipped(span, body, window):
    return ((span['start'] == window['start'] and span['start'] > 0)
            or (span['end'] == window['end'] and span['end'] < len(body)))


def resolve_mention(mention, body, window):
    span = resolve_span(mention, body, window, 'citation_as_written')
    if span is None:
        return None
    if boundary_clipped(span, body, window):
        raise ResolutionError('clipped_boundary', 'The reference touches a clipped context boundary; its complete span is uncertain.', candidates=[span])
    lo, hi = span['start'], span['end']
    a, b = max(window['start'], lo - CONTEXT_CHARACTERS), min(window['end'], hi + CONTEXT_CHARACTERS)
    name = mention.get('case_name')
    names = matches(body, name, a, b) if isinstance(name, str) and name.strip() else []
    validation = {'status': 'confirmed' if names else 'unconfirmed' if name is not None else 'not_provided',
                  'scope': {'start': a, 'end': b}, 'candidates': names,
                  'meaning': 'Source wording only; authority identity and attribution are not verified.'}
    return {**mention, 'start': lo, 'end': hi,
            'reported_citation': mention['citation_as_written'], 'citation_as_written': body[lo:hi],
            'location_status': 'resolved', 'matching_method': span['method'],
            'reported_case_name': name, 'case_name': body[names[0]['start']:names[0]['end']] if names else None,
            'case_name_validation': validation,
            'context': body[a:b], 'context_range': {'start': a, 'end': b},
            'context_clipped': {'before': a > 0, 'after': b < len(body)},
            'interpretation_status': 'LLM interpretation; not independently verified'}


def resolve_quotation(quotation, body, window):
    # A quotation can precede the citation's owned range. Its first character
    # must still be in a supplied unit and its wording in the supplied window.
    span = resolve_span(quotation, body, window, 'quotation_as_written', owned=False)
    clipped = boundary_clipped(span, body, window)
    return {**quotation, **span, 'location_status': 'resolved',
            'reported_quotation': quotation['quotation_as_written'],
            'quotation_as_written': body[span['start']:span['end']],
            'matching_method': span['method'], 'complete_reported': quotation.get('complete', False),
            'complete': bool(quotation.get('complete')) and not clipped,
            'boundary_clipped': clipped, 'completeness_basis': 'LLM report with mechanical clipping checks; not guaranteed exhaustive.',
            'authority_comparison': 'pending'}


def diagnostic(exc, item, field):
    return {'reason': getattr(exc, 'reason', 'resolution_error'), 'error': str(exc),
            'attempted_text': item.get(field), 'unit_id': item.get('unit_id'),
            'occurrence_index': item.get('occurrence_index'),
            'candidates': getattr(exc, 'candidates', [])}
