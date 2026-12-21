"""Selectable original-text intervals, independent of relevance or completeness.

Catalogues are metadata beside unchanged text. References bind to their owner,
text and interval; selecting them never expands reading or authorizes a source.
Callers retain responsibility for ownership, original-read and version checks.
"""
import hashlib
import heapq
import json
import re

from pydantic import BaseModel, ConfigDict, Field


class EvidenceSelection(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    artifact_id: str = Field(min_length=1, description='Saved successful original-read artifact, not a search or generated analysis.')
    passage_ids: list[str] = Field(min_length=1, description='Select one or more IDs from this read\'s passage catalogue. Disconnected passages remain separate.')


class InstructionSelection(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    reference: str = Field(min_length=1, description='assignment, or an actual user-clarification step ID in the supplied instruction catalogues.')
    passage_ids: list[str] = Field(min_length=1)


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _identifier(owner, text_digest, start, end):
    value = json.dumps([owner, text_digest, start, end], ensure_ascii=False).encode()
    return 'p-' + hashlib.sha256(value).hexdigest()[:20]


def catalogue(text, owner, *, start=0, end=None, blocks=()):
    """Index only the available interval; boundaries carry no semantic guarantee."""
    end = len(text) if end is None else end
    if not 0 <= start <= end <= len(text):
        raise ValueError('Passage catalogue is outside the available original text.')
    text_digest = digest(text)
    boundaries = {start, end}
    boundaries.update(start + m.end() for m in re.finditer(r'\n[\t \r]*\n', text[start:end]))
    for block in blocks:
        for key in ('start', 'end'):
            if start < block[key] < end:
                boundaries.add(block[key])
    points, passages = sorted(boundaries), []
    ordered_blocks = sorted(blocks, key=lambda b: b['start'])
    active, endings, cursor = {}, [], 0
    for lo, hi in zip(points, points[1:]):
        while cursor < len(ordered_blocks) and ordered_blocks[cursor]['start'] < hi:
            block = ordered_blocks[cursor]
            active[cursor] = block
            heapq.heappush(endings, (block['end'], cursor))
            cursor += 1
        while endings and endings[0][0] <= lo:
            active.pop(heapq.heappop(endings)[1], None)
        if not text[lo:hi].strip():
            continue
        passage = {'passage_id': _identifier(owner, text_digest, lo, hi),
                   'start': lo, 'end': hi, 'preview': ' '.join(text[lo:min(hi, lo + 240)].split())[:120]}
        locations = [{key: b[key] for key in ('id', 'page', 'page_label', 'part', 'heading_path', 'cell_id') if key in b}
                     for b in active.values()]
        if locations:
            passage['locations'] = locations
        passage['continues_before'] = lo == start and start > 0
        passage['continues_after'] = hi == end and end < len(text)
        passages.append(passage)
    return {'version': 1, 'owner': owner, 'text_digest': text_digest, 'passages': passages}


def select(text, index, passage_ids, *, owner):
    if index.get('version') != 1 or index.get('owner') != owner or index.get('text_digest') != digest(text):
        raise ValueError('The passage catalogue no longer matches its text or owner.')
    available = {p['passage_id']: p for p in index['passages']}
    unknown = set(passage_ids) - available.keys()
    if unknown:
        raise ValueError('Unknown or stale passage IDs: ' + ', '.join(sorted(unknown)))
    selected = []
    for uid in dict.fromkeys(passage_ids):
        p = available[uid]
        lo, hi = p['start'], p['end']
        if (not 0 <= lo < hi <= len(text)
                or uid != _identifier(owner, index['text_digest'], lo, hi)):
            raise ValueError('Passage coordinates do not match the recorded reference.')
        selected.append({**p, 'text': text[lo:hi]})
    return selected


def catalogue_view(index):
    """Compact choices beside original text; full validation index stays saved.

    Source/version and block locations already accompany read observations.
    Repeating those for every paragraph needlessly displaces readable text.
    """
    return {'passages': [{key: p[key] for key in ('passage_id', 'preview')}
                         for p in index['passages']]}


def draft_catalogues(draft, owner):
    from backend.util.document_drafts import draft_to_markdown
    return {key: catalogue(text, f'{owner}:{key}') for key, text in
            (('title', draft.get('title') or ''), ('markdown', draft_to_markdown(draft)))}


def select_draft(draft, owner, passage_ids):
    from backend.util.document_drafts import draft_to_markdown
    indexes = draft_catalogues(draft, owner)
    texts = {'title': draft.get('title') or '', 'markdown': draft_to_markdown(draft)}
    available = {p['passage_id'] for index in indexes.values() for p in index['passages']}
    if set(passage_ids) - available:
        raise ValueError('Unknown or stale draft passage IDs.')
    found = {}
    for key, index in indexes.items():
        ids = [uid for uid in passage_ids if uid in {p['passage_id'] for p in index['passages']}]
        for p in select(texts[key], index, ids, owner=f'{owner}:{key}'):
            found[p['passage_id']] = {**p, 'component': key, 'candidate_id': owner}
    return [found[uid] for uid in dict.fromkeys(passage_ids)]


def instruction_catalogues(texts):
    return [{'reference': ref, 'catalogue': catalogue(text, f'instruction:{ref}')}
            for ref, text in texts.items()]


def select_instructions(texts, selections):
    found, seen = [], set()
    for supplied in selections:
        selection = InstructionSelection.model_validate(supplied)
        if selection.reference not in texts:
            raise ValueError('Select the actual assignment or a supplied user clarification answer.')
        text = texts[selection.reference]
        owner = f'instruction:{selection.reference}'
        for p in select(text, catalogue(text, owner), selection.passage_ids, owner=owner):
            key = (selection.reference, p['passage_id'])
            if key not in seen:
                found.append({**p, 'reference': selection.reference})
                seen.add(key)
    return found


def instruction_texts(row, through):
    """Only actual user text; controller focus and assistant questions are excluded."""
    from backend.models import AgentStep
    texts = {'assignment': json.loads(row.data_json)['query']}
    steps = AgentStep.query.filter_by(run_id=row.id, kind='tool', name='request_user_input', state='ready').filter(
        AgentStep.sequence <= through).order_by(AgentStep.sequence)
    for step in steps:
        result = json.loads(step.result_json or '{}')
        if not result.get('error') and isinstance(result.get('answer'), str):
            texts[step.id] = result['answer']
    return texts


def strict_schema(schema):
    """Advertise explicit empty/null alternatives to strict model providers."""
    if isinstance(schema, dict):
        if schema.get('type') == 'object' and 'properties' in schema:
            schema['required'] = list(schema['properties'])
        for value in schema.values():
            strict_schema(value)
    elif isinstance(schema, list):
        for value in schema:
            strict_schema(value)
    return schema
