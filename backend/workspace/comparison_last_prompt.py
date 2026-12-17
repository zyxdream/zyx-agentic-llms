"""Judge-facing copies of captured completion inputs; never rebuild old prompts.

Only material present in the captured request is presented. Artifact lookups
identify a returned read's origin, not additional bodies to append to the input.
"""
import copy
import hashlib
import json

from backend.database import db
from backend.models import AgentArtifact


VERSION = 3


class _Reference(dict):
    """Distinguish application references from similarly named untrusted data."""


def pick(value, keys):
    return {key: copy.deepcopy(value[key]) for key in keys if key in value}


def compact_document(value):
    result = pick(value, ('origin', 'file_id', 'artifact_id', 'prepared_artifact_id',
        'source_hash', 'parsed_text_sha256', 'generation', 'preparation_version',
        'filename', 'text', 'source_format', 'extraction', 'coverage'))
    pages = [pick(page, ('page', 'page_label', 'reading_order_verified'))
             for page in (value.get('structure') or {}).get('pages', [])]
    if any(pages):
        result['structure'] = {'pages': [page for page in pages if page]}
    blocks = []
    for block in value.get('blocks', []):
        if 'page' in block:
            item = pick(block, ('page', 'page_label', 'start', 'end', 'origin'))
            if (blocks and 'page' in blocks[-1]
                    and all(blocks[-1].get(k) == item.get(k) for k in ('page', 'page_label', 'origin'))
                    and isinstance(blocks[-1].get('end'), int)
                    and isinstance(item.get('start'), int) and isinstance(item.get('end'), int)
                    and item['start'] >= blocks[-1]['end']):
                blocks[-1]['end'] = item['end']
                continue
        else:
            item = pick(block, ('id', 'start', 'end', 'part', 'heading_path', 'location',
                'sheet', 'range', 'row', 'cell', 'table_id', 'grid_column', 'grid_span',
                'xml_path', 'extraction_index', 'line_start', 'line_end', 'origin'))
        blocks.append(item)
    if blocks:
        result['blocks'] = blocks
    return result


class Materials:
    """Exact-content reuse, with origin and source/version identity in the key."""

    def __init__(self):
        self.records = []
        self.identities = {}

    def include(self, content, origin, identity=None):
        serialized = json.dumps([origin, identity, content], ensure_ascii=False, sort_keys=True)
        # Short values are cheaper inline than a separately described material.
        if len(serialized) < 256:
            return {'origin': origin, 'content': content, **({'source_identity': identity} if identity else {})}
        key = hashlib.sha256(serialized.encode()).hexdigest()
        uid = self.identities.get(key)
        if uid is None:
            uid = 'material-' + str(len(self.records) + 1)
            self.identities[key] = uid
            self.records.append({'material_id': uid, 'origin': origin,
                                 'source_identity': identity, 'content': content})
        return _Reference(material_ref=uid)

    def finish(self, prompts):
        """Inline single-use records; share only contents actually repeated.

        Count each shared body's children once, because that body itself appears
        once in the serialized prompt. Final responses/Outputs are never passed
        through this transformation.
        """
        from collections import Counter
        records = {item['material_id']: item for item in self.records}
        counts, visited = Counter(), set()

        def count(value):
            if isinstance(value, _Reference):
                uid = value['material_ref']
                if uid not in records:
                    raise ValueError('A captured prompt has a missing shared material reference.')
                counts[uid] += 1
                if uid not in visited:
                    visited.add(uid)
                    count(records[uid]['content'])
            elif isinstance(value, dict):
                for item in value.values():
                    count(item)
            elif isinstance(value, list):
                for item in value:
                    count(item)

        def rewrite(value):
            if isinstance(value, _Reference):
                uid = value['material_ref']
                if counts[uid] == 1:
                    return {key: rewrite(item) for key, item in records[uid].items()
                            if key != 'material_id' and item is not None}
                return dict(value)
            if isinstance(value, dict):
                return {key: rewrite(item) for key, item in value.items()}
            if isinstance(value, list):
                return [rewrite(item) for item in value]
            return value

        count(prompts)
        return rewrite(prompts), [rewrite(item) for uid, item in records.items() if counts[uid] > 1]


def _upload_reference(value, uploads):
    text, refs = value.get('text', value.get('excerpt')), value.get('references')
    if not refs and value.get('file_id') and value.get('prepared_artifact_id'):
        refs = [{**value, **(value.get('offsets') if isinstance(value.get('offsets'), dict) else {})}]
    if not isinstance(text, str) or not text or not isinstance(refs, list) or not refs:
        return None
    for upload in uploads:
        if not all(isinstance(ref, dict) and ref.get('file_id') == upload['file_id']
                   and ref.get('prepared_artifact_id') == upload['prepared_artifact_id'] for ref in refs):
            continue
        source = upload['text']
        lo, hi = refs[0].get('start'), refs[0].get('end')
        if not (isinstance(lo, int) and isinstance(hi, int) and 0 <= lo <= hi <= len(source)
                and source[lo:hi] == text):
            lo = source.find(text)
            if lo < 0 or source.find(text, lo + 1) >= 0:
                continue
            hi = lo + len(text)
        return {'origin': 'user_uploaded_document', 'file_id': upload['file_id'],
                'prepared_artifact_id': upload['prepared_artifact_id'], 'start': lo, 'end': hi,
                'content_location': 'Exact character interval in the shared uploaded text.'}
    return None


def _read_origin(row, value, arguments, uploads):
    if _upload_reference(value, uploads):
        return 'user_uploaded_document'
    uid = value.get('artifact_id') or arguments.get('artifact_id')
    saved = db.session.get(AgentArtifact, uid) if isinstance(uid, str) else None
    if saved:
        from backend.workspace.comparisons import can_read_run
        from backend.models import WorkspaceRun
        if not can_read_run(row, db.session.get(WorkspaceRun, saved.run_id)):
            raise ValueError('A captured read references material outside this generator context.')
        metadata = json.loads(saved.content_json)
        if saved.kind == 'authority_source' and metadata.get('role') in ('passage', 'source_cache'):
            return 'external_original_passage'
        if saved.kind in ('analysis', 'draft', 'reading_note', 'reading_notes', 'authority_research'):
            return 'model_generated_notes_or_analysis'
        if saved.kind in ('python_execution', 'derived_file'):
            return 'program_output'
    return 'unclassified_read_material_not_independent_evidence'


def _tool_value(value, tool, origin, materials, uploads):
    if not isinstance(value, dict):
        return materials.include(value, origin)
    reference = _upload_reference(value, uploads)
    identity = pick(value, ('file_id', 'prepared_artifact_id', 'url', 'source_id',
        'source_sha256', 'text_sha256', 'source_artifact_id', 'retrieved_at', 'start', 'end'))
    source_layout = bool(reference) or origin in ('user_uploaded_document', 'external_original_passage')
    result = {}
    for key, item in value.items():
        if key in ('text', 'excerpt') and reference:
            result[key] = reference
        elif (source_layout and ((key == 'blocks' and isinstance(item, list)
                                  and all(isinstance(x, dict) for x in item))
                                 or (key == 'structure' and isinstance(item, dict)))):
            # Keep only location information from layout records already in the prompt.
            result[key] = compact_document({key: item}).get(key, [])
        elif source_layout and key == 'locations' and isinstance(item, list) and all(isinstance(x, dict) for x in item):
            result[key] = compact_document({'blocks': item}).get('blocks', [])
        elif key in ('generated_summary', 'brief', 'open_questions'):
            result[key] = materials.include(item, 'model_generated_notes_or_summary')
        elif key in ('sources', 'results', 'links', 'citations') and tool in (
                'web_search', 'lookup_authorities', 'lookup_courtlistener_citations',
                'search_legal_sources', 'read_authority'):
            entries = item if isinstance(item, list) else [item]
            result[key] = [_tool_value(entry, 'search_metadata',
                'external_search_metadata_or_snippet', materials, uploads) for entry in entries]
        elif key == 'text':
            result[key] = materials.include(item, origin, identity)
        elif isinstance(item, dict):
            result[key] = _tool_value(item, tool, 'tool_observation_not_independent_evidence', materials, uploads)
        elif isinstance(item, list):
            result[key] = [_tool_value(x, tool, 'tool_observation_not_independent_evidence', materials, uploads)
                           if isinstance(x, (dict, list)) else copy.deepcopy(x) for x in item]
        else:
            result[key] = item
    container_origin = ('tool_observation_not_independent_evidence'
                        if origin in ('external_original_passage', 'user_uploaded_document') else origin)
    return materials.include(result, container_origin, identity)


def render(row, captured, uploads, materials):
    """Annotate the actual input; source text never becomes judge instructions."""
    calls, result = {}, []
    for item in captured.get('input', []):
        if item.get('type') == 'reasoning':
            if item.get('summary'):
                result.append(materials.include(item['summary'], 'model_generated_reasoning_summary'))
            continue  # Opaque continuation/private reasoning is not source evidence.
        if item.get('type') == 'function_call':
            calls[item['call_id']] = item
            result.append(materials.include(pick(item, ('type', 'name', 'call_id', 'arguments')),
                                            'model_generated_tool_request'))
        elif item.get('type') == 'function_call_output':
            call = calls.get(item.get('call_id'), {})
            tool = call.get('name', 'unknown_tool')
            try:
                value = json.loads(item['output']) if isinstance(item.get('output'), str) else item.get('output')
            except (ValueError, TypeError):
                value = item.get('output')
            try:
                arguments = json.loads(call.get('arguments') or '{}')
            except (ValueError, TypeError):
                arguments = {}
            if not isinstance(arguments, dict):
                arguments = {}
            origin = 'tool_observation_not_independent_evidence'
            if tool == 'read_authority':
                origin = 'external_original_passage'
            elif tool == 'read_sources' and isinstance(value, dict) and value.get('error'):
                # Preserve the actual failure without dereferencing denied material.
                result.append({'tool': tool, 'call_id': item.get('call_id'),
                               'origin': 'failed_tool_observation', 'observation': copy.deepcopy(value)})
                continue
            elif tool == 'read_sources' and isinstance(value, dict):
                origin = _read_origin(row, value, arguments, uploads)
            elif tool == 'python_run':
                origin = 'program_output'
            elif tool in ('analyze_material', 'save_reading_notes', 'web_search'):
                origin = 'model_generated_notes_or_summary'
            result.append({'tool': tool, 'call_id': item.get('call_id'),
                           'observation': _tool_value(value, tool, origin, materials, uploads)})
        else:
            role = item.get('role')
            content = pick(item, ('role', 'content', 'type'))
            origin = ('quoted_agent_instructions' if role in ('system', 'developer') else
                      'model_generated_message' if role == 'assistant' else
                      'agent_context_not_independent_source_evidence')
            body = content.get('content', '')
            if isinstance(body, str) and body.startswith(('<reading_working_notes>',
                    '[Generated conversation summary about earlier steps;')):
                origin = 'model_generated_notes_or_summary'
            result.append(materials.include(content, origin))
    return {'input': result, 'tool_definitions': [materials.include(tool,
                'quoted_agent_tool_instructions') for tool in captured.get('tools', [])],
            'coverage': 'Actual captured completion input, presented with exact-content references and origin labels; provider reasoning and transport metadata excluded.'}
