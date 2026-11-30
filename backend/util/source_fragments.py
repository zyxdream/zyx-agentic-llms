"""Candidate-only fragment navigation. Never remove text or establish continuity."""
import bisect
import heapq
import re

from backend.util.source_matching import normalized_source_search


def _prefix_lengths(query, tokens):
    """Z index: leading-query token counts at every source-token position."""
    values = [*query, object(), *tokens]
    z = [0] * len(values)
    left = right = 0
    for i in range(1, len(values)):
        if i < right:
            z[i] = min(right - i, z[i - left])
        while i + z[i] < len(values) and values[z[i]] == values[i + z[i]]:
            z[i] += 1
        if i + z[i] > right:
            left, right = i, i + z[i]
    return z[len(query) + 1:]


class _Structure:
    def __init__(self, blocks, body, source_start):
        self.blocks = sorted(blocks, key=lambda b: b['start'])
        self.starts = [b['start'] for b in self.blocks]
        self.components = []
        previous, component, previous_end = object(), -1, None
        for block in self.blocks:
            key = (block.get('part'), block.get('cell_id'), type(block.get('page')) is int)
            gap = body[max(0, previous_end - source_start):max(0, block['start'] - source_start)] if previous_end is not None else ''
            if key != previous or gap.strip():
                component += 1
            self.components.append(component)
            previous, previous_end = key, block['end']

    def region(self, start, end):
        i = bisect.bisect_right(self.starts, start) - 1
        j = bisect.bisect_left(self.starts, end) - 1
        if i < 0 or j < i or self.blocks[i]['end'] <= start or self.blocks[j]['end'] < end:
            return None
        blocks = self.blocks[i:j + 1]
        if self.components[i] != self.components[j]:
            return None
        pages = [b.get('page') for b in blocks]
        if any(type(page) is not int or page < 1 for page in pages) or pages != sorted(pages):
            return None
        return (self.components[i], pages[0], pages[-1])

    def component_end(self, start):
        i = bisect.bisect_right(self.starts, start) - 1
        if i < 0 or self.blocks[i]['end'] <= start:
            return None
        j = bisect.bisect_right(self.components, self.components[i]) - 1
        return self.blocks[j]['end']


def recover_fragments(body, query, window, unit, *, blocks=(), source_start=0):
    """Index maximal leading fragments and exact remaining tails, without pair products.

    Offsets returned here are canonical source offsets. Unknown structure permits
    leading evidence only. No occurrence index or header classification is used.
    """
    normalized, positions = normalized_source_search(body[window['start']:window['end']])
    phrase = normalized_source_search(query)[0].strip()
    token_pattern = r"\w+(?:'\w+)*|[^\w\s]"
    query_tokens = re.findall(token_pattern, phrase)
    tokens = list(re.finditer(token_pattern, normalized))
    words = [t.group() for t in tokens]
    empty = {'prefixes': [], 'tails': {}, 'candidate_count': 0, 'paired_count': 0, 'leading_only_count': 0,
             'query_tokens': len(query_tokens), 'occurrence_index_applied': False,
             'header_classification': 'not_performed', 'offset_basis': 'canonical_source',
             'search_extent': 'Maximal leading whole-token fragments within the supplied unit and window; not exhaustive arbitrary-gap matching.'}
    if len(query_tokens) < 2 or not tokens:
        return empty
    prefix_lengths = _prefix_lengths(query_tokens, words)
    suffix_lengths = _prefix_lengths(query_tokens[::-1], words[::-1])[::-1]
    structure = _Structure(blocks, body, source_start)
    tail_cache = {}
    tails = {}
    prefixes = []

    def span(a, b):
        return {'start': source_start + window['start'] + positions[tokens[a].start()],
                'end': source_start + window['start'] + positions[tokens[b - 1].end() - 1] + 1}

    def tail_buckets(remaining):
        if remaining in tail_cache:
            return tail_cache[remaining]
        buckets = {}
        for end, length in enumerate(suffix_lengths):
            if length < remaining:
                continue
            value = span(end - remaining + 1, end + 1)
            region = structure.region(**value)
            if region is not None:
                buckets.setdefault(region, []).append(value)
        refs = {}
        for region, values in buckets.items():
            # End order is also start order for equal-length token sequences.
            uid = str(remaining) + ':' + ':'.join(map(str, region))
            tails[uid] = values
            refs[region] = (uid, [v['start'] for v in values])
        tail_cache[remaining] = refs
        return refs

    for i, length in enumerate(prefix_lengths):
        if not length or length >= len(query_tokens):
            continue
        start = span(i, i + 1)['start']
        if not unit['start'] <= start - source_start < unit['end']:
            continue
        # Do not let a leading fragment extend across a known part/cell change.
        end_limit = structure.component_end(start)
        if end_limit is not None:
            while length and span(i, i + length)['end'] > end_limit:
                length -= 1
        if not length:
            continue
        leading = span(i, i + length)
        region = structure.region(**leading)
        groups = []
        if region is not None:
            buckets = tail_buckets(len(query_tokens) - length)
            local_end = leading['end'] - source_start
            # A whitespace-only gap belongs to ordinary formatting matching.
            gap_start = local_end + re.match(r'\s*', body[local_end:window['end']]).end()
            for right_region, (uid, starts) in buckets.items():
                component, first_page, last_page = right_region
                if component != region[0] or not region[2] <= first_page <= last_page <= region[2] + 1:
                    continue
                first = bisect.bisect_right(starts, gap_start + source_start)
                if first < len(starts):
                    groups.append({'tail_bucket': uid, 'begin': first, 'end': len(starts)})
        prefixes.append({'fragment': leading, 'matched_query_tokens': length,
                         'continuations': groups, 'structure_available': region is not None})
    paired = sum(g['end'] - g['begin'] for p in prefixes for g in p['continuations'])
    leading_only = sum(not p['continuations'] for p in prefixes)
    return {**empty, 'prefixes': prefixes, 'tails': tails, 'candidate_count': paired + leading_only,
            'paired_count': paired, 'leading_only_count': leading_only}


def iter_candidates(index):
    """Lazy global rank: paired, longer prefix, smaller gap, then source order."""
    heap = []
    for p_index, prefix in enumerate(index['prefixes']):
        a = prefix['fragment']
        if not prefix['continuations']:
            heapq.heappush(heap, (1, -prefix['matched_query_tokens'], 0, a['start'], a['end'], p_index, -1, 0))
        for g_index, group in enumerate(prefix['continuations']):
            b = index['tails'][group['tail_bucket']][group['begin']]
            heapq.heappush(heap, (0, -prefix['matched_query_tokens'], b['start'] - a['end'],
                                 a['start'], b['start'], p_index, g_index, group['begin']))
    while heap:
        _, _, _, _, _, p_index, g_index, offset = heapq.heappop(heap)
        prefix = index['prefixes'][p_index]
        a = prefix['fragment']
        if g_index < 0:
            yield {'kind': 'leading_fragment', 'fragments': [a], 'interruption': None,
                   'enclosing_range': dict(a), 'all_query_wording_represented': False,
                   'matched_query_tokens': prefix['matched_query_tokens'],
                   'leading_query_tokens': prefix['matched_query_tokens'],
                   'structure_available': prefix['structure_available']}
            continue
        group = prefix['continuations'][g_index]
        b = index['tails'][group['tail_bucket']][offset]
        yield {'kind': 'discontinuous_candidate', 'fragments': [a, b],
               'interruption': {'start': a['end'], 'end': b['start']},
               'enclosing_range': {'start': a['start'], 'end': b['end']},
               'all_query_wording_represented': True,
               'matched_query_tokens': index['query_tokens'],
               'leading_query_tokens': prefix['matched_query_tokens'], 'structure_available': True}
        if offset + 1 < group['end']:
            b = index['tails'][group['tail_bucket']][offset + 1]
            heapq.heappush(heap, (0, -prefix['matched_query_tokens'], b['start'] - a['end'],
                                 a['start'], b['start'], p_index, g_index, offset + 1))
