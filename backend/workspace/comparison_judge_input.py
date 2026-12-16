"""Freeze source-aware comparison inputs without research, generation, or OCR.

The caller persists the returned dictionaries before sending a judge request.
Source text, user clarifications, and generated working material remain separate.
"""
import copy
import hashlib
import json

from celery.exceptions import SoftTimeLimitExceeded

from backend.database import db
from backend.models import AgentArtifact, AgentStep, WorkspaceRun
from backend.util.python_execution import MAX_OUTPUT_BYTES


def _mapping(value):
    value = json.loads(value) if isinstance(value, str) else value
    return value if isinstance(value, dict) else {}


def _pick(value, fields):
    return {key: copy.deepcopy(value[key]) for key in fields if key in value}


def capture_uploads(row):
    """Read exactly the accepted upload versions; never refresh their metadata."""
    from backend.util import source_context
    from backend.util.document_preparation import validate_snapshot

    snapshot = _mapping(row.data_json)['document_snapshot']
    validate_snapshot(row.user_id, row.chat_thread_id, snapshot)
    documents = []
    for entry in snapshot['files']:
        doc = source_context.document(snapshot, entry['file_id'], entry['artifact_id'])
        manifest = doc['manifest']
        documents.append({
            'origin': 'user_uploaded_document',
            **_pick(entry, ('file_id', 'artifact_id', 'source_hash', 'generation',
                            'scope', 'preparation_version', 'current')),
            'prepared_artifact_id': entry['artifact_id'],
            'filename': doc['filename'], 'relative_path': doc.get('relative_path'),
            'text': manifest['text'],
            'parsed_text_sha256': hashlib.sha256(manifest['text'].encode('utf-8')).hexdigest(),
            **_pick(manifest, ('blocks', 'structure', 'source_format', 'extraction', 'serialization')),
            'coverage': 'Accepted canonical extracted text; recorded extraction gaps still apply.',
        })
    if _mapping(row.data_json).get('_comparison', {}).get('judge_input_version') in (3, 4):
        from backend.workspace.comparison_last_prompt import compact_document
        return [compact_document(item) for item in documents]
    return documents


def _manifest_evidence(path, filename):
    """Extract local text only. In particular, never call configured PDF OCR."""
    from backend.util.generated_file_extraction import extract_generated_file
    return extract_generated_file(path, filename, max_bytes=MAX_OUTPUT_BYTES)


def _generated_files(row, result):
    from backend.util.output_files import _resolved_files
    from backend.util.agent_python import stored_file

    selected = result.get('output_files') or []
    if not isinstance(selected, list) or any(not isinstance(item, dict) for item in selected):
        raise ValueError('The saved generator file selection is invalid.')
    ids = [item.get('file_id') for item in selected]
    files = []
    verification = {item.get('file_id'): item for item in result.get('file_verification', [])
                    if isinstance(item, dict)}
    # This checks run/execution membership, metadata, exact bytes, and size.
    for identity, value, path in _resolved_files(row, ids):
        saved = next(item for item in selected if item['file_id'] == identity['file_id'])
        if any(saved.get(key) != identity[key] for key in identity):
            raise ValueError('The saved final-file selection no longer matches its execution.')
        report = verification.get(identity['file_id'])
        if (not report or report.get('status') != 'passed'
                or report.get('sha256') != value.get('sha256')):
            raise ValueError('The selected generated file has no matching successful verification.')
        # Validate again after extraction; never accept text from changed bytes.
        try:
            readable = _manifest_evidence(path, identity['filename'])
        except (SoftTimeLimitExceeded, MemoryError):
            raise
        except Exception as exc:
            from backend.util.workspace_service import WorkflowStopped
            if isinstance(exc, WorkflowStopped):
                raise
            readable = {'text': None, 'extraction': {'status': 'unavailable', 'gaps': [{
                'code': 'generated_file_extraction_failed',
                'message': 'Local extraction failed (' + type(exc).__name__ + '); no complete text is claimed.'}]}}
        stored_file(value)
        files.append({'origin': 'generator_created_file', **identity,
                      'sha256': value['sha256'], 'verification': copy.deepcopy(report),
                      **readable,
                      'coverage': 'Readable content of the exact selected bytes; extraction gaps and cached-value limitations apply.'})
    return files


def _arguments(step):
    value = _mapping(step.arguments_json)
    return _mapping(value['raw']) if 'raw' in value else value


def _step_materials(row, uploads, selected_candidate):
    excerpts, external, generated, clarifications = [], [], [], []
    upload_ids = {item['file_id']: item['prepared_artifact_id'] for item in uploads}
    steps = AgentStep.query.filter_by(run_id=row.id, kind='tool').order_by(AgentStep.sequence).all()
    for step in steps:
        if step.state != 'ready':
            continue
        observation = _mapping(step.result_json)
        if step.name == 'request_user_input' and not observation.get('error'):
            args = _arguments(step)
            if isinstance(args.get('question'), str) and isinstance(observation.get('answer'), str):
                clarifications.append({'origin': 'user_clarification', 'step_sequence': step.sequence,
                                       'question': args['question'], 'answer': observation['answer']})
        if step.name == 'read_sources' and not observation.get('error') and isinstance(observation.get('text'), str):
            reference = _arguments(step).get('artifact_id')
            if reference is not None:
                saved = db.session.get(AgentArtifact, observation.get('artifact_id') or reference)
                value = _mapping(saved.content_json) if saved else {}
                allowed = _mapping(row.data_json).get('_comparison', {}).get('prior_run_ids', [])
                if saved is not None and saved.run_id != row.id and saved.run_id not in allowed:
                    raise ValueError('A saved artifact read is outside this generator context.')
                record = {'artifact_id': observation.get('artifact_id') or reference,
                          'step_sequence': step.sequence,
                          **_pick(observation, ('text', 'start', 'end', 'total_characters', 'complete'))}
                refs = value.get('references') or []
                user_read = (saved is not None and saved.kind == 'source' and bool(refs)
                             and all(isinstance(ref, dict) and ref.get('file_id') in upload_ids
                                     and ref.get('prepared_artifact_id') == upload_ids[ref['file_id']]
                                     for ref in refs))
                if user_read:
                    excerpts.append({'origin': 'user_uploaded_document', 'evidence_type': 'saved_upload_artifact_read',
                                     **record, 'references': copy.deepcopy(refs)})
                elif saved is not None and saved.kind == 'authority_source' and value.get('role') in ('passage', 'source_cache'):
                    external.append({'origin': 'external_source', 'evidence_type': 'saved_external_artifact_read',
                                     **record, **_pick(value, ('url', 'title', 'source_id', 'coverage'))})
                else:
                    generated.append({'origin': 'previous_generated_file_read' if saved is not None and saved.kind == 'derived_file'
                                      else 'agent_generated_or_unclassified_artifact_read',
                                      'independent_evidence': False, 'kind': saved.kind if saved else 'draft', **record})
        if step.name in ('lookup_authorities', 'search_legal_sources', 'read_authority'):
            info = _pick(observation, ('error', 'message', 'error_code', 'read_status', 'text_origin',
                'source_id', 'research_id', 'url', 'opinion_id', 'opinion_type', 'match_found',
                'original_query_found', 'retry_suppressed', 'coverage'))
            if info:
                external.append({'origin': 'external_source_tool_observation',
                                 'evidence_type': 'read_observation', 'tool': step.name,
                                 'step_sequence': step.sequence, **info})
        # search_sources returns original uploaded excerpts, not a generated summary.
        if step.name == 'search_sources':
            for item in observation.get('results', []):
                if isinstance(item, dict) and item.get('file_id') in upload_ids:
                    if item.get('prepared_artifact_id') != upload_ids[item['file_id']]:
                        raise ValueError('A returned upload excerpt has a different accepted preparation version.')
                    excerpts.append({'origin': 'user_uploaded_document',
                        'evidence_type': 'search_excerpt', 'step_sequence': step.sequence,
                        **_pick(item, ('file_id', 'prepared_artifact_id', 'filename', 'offsets',
                                      'native_locations', 'excerpt', 'extraction_status',
                                      'extraction_gap_count', 'clipped'))})
        artifacts = AgentArtifact.query.filter_by(run_id=row.id, step_id=step.id).order_by(AgentArtifact.id).all()
        for artifact in artifacts:
            value = _mapping(artifact.content_json)
            common = {'artifact_id': artifact.id, 'step_sequence': step.sequence}
            refs = value.get('references') or []
            user_refs = [ref for ref in refs if isinstance(ref, dict) and ref.get('file_id') in upload_ids]
            if artifact.kind == 'source' or (artifact.kind == 'authority_source' and value.get('role') == 'target_text' and user_refs):
                for ref in user_refs:
                    if ref.get('prepared_artifact_id') != upload_ids[ref['file_id']]:
                        raise ValueError('A saved upload read has a different accepted preparation version.')
                if user_refs and len(user_refs) == len(refs):
                    excerpts.append({'origin': 'user_uploaded_document', 'evidence_type': 'read_excerpt',
                        **common, **_pick(value, ('text', 'references', 'blocks', 'page_labels', 'coverage', 'extraction'))})
                else:
                    generated.append({
                        'origin': 'mixed_user_upload_and_other_material' if user_refs else 'agent_generated_or_unclassified_source_material',
                        'independent_evidence': False, 'kind': artifact.kind, **common,
                        **_pick(value, ('text', 'references', 'blocks', 'page_labels', 'coverage', 'extraction')),
                        'source_note': 'Not all references identify accepted user uploads; do not treat the complete body as original uploaded evidence.'})
            elif artifact.kind == 'authority_source':
                if value.get('role') == 'passage':
                    external.append({'origin': 'external_source', 'evidence_type': 'read_passage',
                        **common, **_pick(value, ('text', 'url', 'title', 'source_id', 'source_artifact_id',
                            'source_sha256', 'text_sha256', 'retrieved_at', 'opinion_id', 'opinion_type',
                            'opinion_role', 'start', 'end', 'total_characters', 'locations', 'location_note',
                            'extraction_complete', 'unreadable_pages', 'coverage'))})
                elif value.get('role') == 'source_cache':
                    external.append({'origin': 'external_source', 'evidence_type': 'retrieved_source_metadata',
                        **common, **_pick(value, ('url', 'title', 'source_id', 'sha256', 'retrieved_at',
                                                'opinion_id', 'extraction_complete', 'unreadable_pages')),
                        'coverage': 'A fetched cache exists; only separately returned passages establish generator read coverage.'})
                else:
                    generated.append({'origin': 'model_generated', 'independent_evidence': False,
                        'kind': artifact.kind, **common, **_pick(value, ('text', 'target', 'references'))})
            elif artifact.kind in ('web_search', 'authority_research'):
                sources = value.get('results', []) if artifact.kind == 'web_search' else value.get('sources', [])
                for source in sources:
                    if isinstance(source, dict):
                        external.append({'origin': 'external_source_discovery', 'evidence_type': 'found_source',
                            **common, **_pick(source, ('id', 'source_id', 'url', 'title', 'snippet', 'provider',
                                                     'type', 'opinion_id', 'viewer_url')),
                            'coverage': 'Found URL/search metadata or snippet; not a read full-source passage.'})
                summaries = ([value] if artifact.kind == 'web_search' else value.get('queries', []))
                for summary in summaries:
                    if isinstance(summary, dict) and summary.get('generated_summary'):
                        generated.append({'origin': 'model_generated', 'independent_evidence': False,
                            'kind': 'web_search_summary', **common,
                            **_pick(summary, ('generated_summary', 'query', 'citations', 'retrieved_at', 'limitations')),
                            'summary_is_source_text': False})
            elif artifact.kind in ('analysis', 'reading_note', 'reading_notes'):
                generated.append({'origin': 'model_generated', 'independent_evidence': False,
                    'kind': artifact.kind, **common, **_pick(value, ('text', 'brief', 'open_questions',
                        'source_ranges', 'material_ids', 'purpose', 'references', 'target_ids', 'scope'))})
            elif artifact.kind == 'draft' and artifact.id != selected_candidate:
                generated.append({'origin': 'model_generated', 'independent_evidence': False,
                                  'kind': 'draft_candidate', **common, 'draft': copy.deepcopy(value.get('draft'))})
            elif artifact.kind == 'python_execution':
                generated.append({'origin': 'program_output', 'independent_evidence': False,
                    'kind': artifact.kind, **common, **_pick(value, ('status', 'error', 'message', 'result',
                                                                  'references', 'input_artifact_ids', 'files')),
                    'coverage': 'Structured execution result; stdout/stderr, code and host paths are not copied as source evidence.'})
    return clarifications, excerpts, external, generated


def _black_box_output(generator, result):
    """Return only the candidate's delivered draft/Canvas content, without internal IDs."""
    from backend.workspace.external_generators import is_external_generator
    candidate_id = result.get('candidate_id')
    if is_external_generator(generator):
        draft = result.get('text')
    elif candidate_id:
        artifact = AgentArtifact.query.filter_by(id=candidate_id, run_id=generator.id, kind='draft').first()
        if artifact is None or _mapping(artifact.content_json).get('draft') != result.get('text'):
            raise ValueError('The selected draft does not match the saved generator result.')
        draft = _mapping(artifact.content_json).get('draft') or result.get('text')
    else:
        return None
    if not isinstance(draft, dict) or not draft:
        return None
    output = copy.deepcopy(draft)
    for key in ('revision_id', 'candidate_id', 'chat_thread_id', 'draft_document_id'):
        output.pop(key, None)
    return output or None


def _compact_generated_files(files, last_prompt):
    return [{**last_prompt.compact_document(item),
             **_pick(item, ('file_id', 'execution_id', 'filename', 'file_size', 'sha256', 'verification'))}
            for item in files]


def _external_generated_files(generator, result):
    """Resolve saved external web-agent file artifacts into verified evidence."""
    from backend.util.agent_python import stored_file
    from backend.util.generated_file_extraction import extract_generated_file
    from backend.util.workspace_service import WorkflowStopped
    from backend.workspace import comparison_last_prompt as last_prompt

    selected = result.get('generated_files') or []
    if not isinstance(selected, list) or any(not isinstance(item, dict) for item in selected):
        raise ValueError('The saved external generated file selection is invalid.')
    files = []
    for item in selected:
        artifact = AgentArtifact.query.filter_by(id=item.get('file_id'), run_id=generator.id,
                                                 kind='external_file').first()
        if artifact is None:
            raise ValueError('The saved external generated file artifact is missing.')
        metadata = _mapping(artifact.content_json)
        for key in ('filename', 'file_size', 'sha256'):
            if item.get(key) != metadata.get(key):
                raise ValueError('The saved external generated file no longer matches its artifact.')
        if not isinstance(metadata.get('filename'), str) or not metadata['filename']:
            raise ValueError('The saved external generated file has no filename.')
        try:
            path = stored_file(metadata)
        except ValueError as exc:
            raise ValueError('The saved external generated file is unavailable or changed.') from exc
        if path.stat().st_size != metadata.get('file_size'):
            raise ValueError('The saved external generated file size changed.')
        try:
            readable = extract_generated_file(path, metadata['filename'], max_bytes=MAX_OUTPUT_BYTES)
        except (SoftTimeLimitExceeded, MemoryError):
            raise
        except WorkflowStopped:
            raise
        except Exception as exc:
            readable = {'text': None, 'extraction': {'status': 'unavailable', 'gaps': [{
                'code': 'generated_file_extraction_failed',
                'message': 'Local extraction failed (' + type(exc).__name__ + '); no complete text is claimed.'}]}}
        value = {
            'origin': 'external_web_agent_file',
            'file_id': artifact.id,
            'artifact_id': artifact.id,
            'filename': metadata['filename'],
            'file_size': metadata['file_size'],
            'sha256': metadata['sha256'],
            'verification': {'status': 'passed', 'sha256': metadata['sha256'],
                             'check': 'stored_file_sha256'},
            **readable,
            'coverage': 'Readable content of the exact saved external download; extraction gaps apply.',
        }
        files.append({**last_prompt.compact_document(value),
                      **_pick(value, ('file_size', 'sha256', 'verification'))})
    return files


def _prior_user_turns(data):
    starting = data.get('_comparison_start')
    if not isinstance(starting, dict):
        raise ValueError('The comparison has no saved starting context.')
    turns = starting.get('turns')
    if not isinstance(turns, list):
        raise ValueError('The comparison has no saved prior user turns.')
    values = []
    for item in turns:
        if (not isinstance(item, dict) or not isinstance(item.get('turn'), (list, tuple))
                or len(item['turn']) != 2 or not isinstance(item['turn'][0], str)):
            raise ValueError('A saved prior user turn is invalid.')
        values.append({'turn_id': item.get('id'), 'user': item['turn'][0]})
    return values


def build(row):
    """Assemble completed generator evidence using only saved comparison state."""
    data = _mapping(row.data_json)
    details = data.get('_comparison') or {}
    version = details.get('judge_input_version')
    reduced = version == 3
    black_box = version == 4
    last_prompt = None
    if reduced or black_box:
        from backend.workspace import comparison_last_prompt as last_prompt
        materials = last_prompt.Materials() if reduced else None
    ids = details.get('run_ids')
    if (details.get('kind') != 'comparison' or not isinstance(ids, list) or len(ids) != 2
            or any(not isinstance(uid, str) for uid in ids) or len(set(ids)) != 2):
        raise ValueError('Judge input requires exactly two saved comparison generator runs.')
    uploads = data.get('_comparison_uploads')
    if uploads is None and not data.get('document_snapshot', {}).get('files'):
        uploads = []
    if not isinstance(uploads, list):
        raise ValueError('Accepted uploaded text must be captured before building judge input.')
    accepted = {item['file_id']: item for item in data['document_snapshot']['files']}
    if {item.get('file_id') for item in uploads if isinstance(item, dict)} != set(accepted):
        raise ValueError('Captured uploads do not match the accepted comparison documents.')
    for item in uploads:
        entry = accepted[item['file_id']]
        if (item.get('prepared_artifact_id') != entry['artifact_id']
                or item.get('source_hash') != entry['source_hash']):
            raise ValueError('Captured uploaded text has a different accepted source identity.')
    if not reduced and not black_box:
        starting = data.get('_comparison_start')
        if not isinstance(starting, dict):
            raise ValueError('The comparison has no saved starting context.')
        context = _mapping(row.payload_json).get('agent_context', {})
        state = starting.get('state') or {}
        prior = {'conversation_turns': copy.deepcopy(starting.get('turns', [])),
                 'conversation_context': copy.deepcopy(context.get('conversation', {})),
                 'starting_output': copy.deepcopy(state.get('draft')),
                 'constraints': copy.deepcopy(state.get('constraints')),
                 'project_context': copy.deepcopy(starting.get('project')),
                 'previous_generated_files': copy.deepcopy(starting.get('generated', [])),
                 'previous_authority_research': copy.deepcopy(starting.get('authority', [])),
                 'date': starting.get('date'),
                 'coverage': 'Saved prior conversation and context; generated summaries are context, not independent source evidence.'}
    results = []
    for uid in ids:
        generator = db.session.get(WorkspaceRun, uid)
        link = _mapping(generator.data_json).get('_comparison', {}) if generator else {}
        if (generator is None or generator.status != 'completed' or link.get('kind') != 'generator'
                or link.get('comparison_id') != row.id or generator.user_id != row.user_id
                or generator.chat_thread_id != row.chat_thread_id):
            raise ValueError('Both generators must be completed members of this comparison.')
        result = _mapping(generator.result_json)
        if not isinstance(result.get('response'), str) or not result['response'].strip():
            raise ValueError('The saved generator final response is missing.')
        if black_box:
            from backend.workspace.external_generators import is_external_generator
            files = (_external_generated_files(generator, result)
                     if is_external_generator(generator)
                     else _compact_generated_files(_generated_files(generator, result), last_prompt))
            results.append({'generator_run_id': uid, 'final_response': result['response'],
                            'output': _black_box_output(generator, result),
                            'generated_files': files})
            continue
        candidate_id = result.get('candidate_id')
        output = None
        if candidate_id:
            artifact = AgentArtifact.query.filter_by(id=candidate_id, run_id=uid, kind='draft').first()
            if artifact is None or _mapping(artifact.content_json).get('draft') != result.get('text'):
                raise ValueError('The selected draft does not match the saved generator result.')
            output = {'candidate_id': candidate_id, **copy.deepcopy(result['text'])}
        if reduced:
            saved = AgentArtifact.query.filter_by(id=result.get('completion_prompt_id'),
                run_id=uid, kind='completion_prompt').first() if result.get('completion_prompt_id') else None
            if saved is None:
                raise ValueError('The completed generator has no captured completion prompt; historical inputs are not reconstructed.')
            captured = _mapping(saved.content_json)
            if not isinstance(captured.get('input'), list):
                raise ValueError('The captured completion input is invalid.')
            files = _generated_files(generator, result)
            results.append({'generator_run_id': uid,
                'last_prompt': last_prompt.render(generator, captured, uploads, materials),
                'final_response': result['response'], 'output': output,
                'generated_files': [{**last_prompt.compact_document(item),
                    **_pick(item, ('file_id', 'execution_id', 'filename', 'file_size', 'sha256', 'verification'))}
                    for item in files]})
            continue
        clarifications, excerpts, external, generated = _step_materials(generator, uploads, candidate_id)
        results.append({'generator_run_id': uid, 'clarifications': clarifications,
            'excerpts_from_user_uploaded_documents': excerpts,
            'external_sources_found_or_read': external,
            'material_generated_during_agent_steps': generated,
            'final_response': result['response'], 'output': output,
            'generated_files': _generated_files(generator, result)})
    if reduced:
        prompts, shared = materials.finish([item['last_prompt'] for item in results])
        for item, prompt in zip(results, prompts):
            item['last_prompt'] = prompt
        return {'format_version': 3, 'user_request': data['query'],
                'user_uploaded_documents': [last_prompt.compact_document(item) for item in uploads],
                'shared_materials': shared, 'results': results}
    if black_box:
        return {'format_version': 4, 'user_request': data['query'],
                'prior_user_turns': _prior_user_turns(data),
                'user_uploaded_documents': [last_prompt.compact_document(item) for item in uploads],
                'results': results}
    return {'user_request': data['query'], 'user_uploaded_documents': copy.deepcopy(uploads),
            'earlier_conversation_and_starting_output': prior, 'results': results}
