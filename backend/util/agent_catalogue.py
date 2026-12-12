"""One bounded, identity-preserving document catalogue for agent decisions."""
import copy
import json

from sqlalchemy import func

from backend.database import db
from backend.models import AgentArtifact, UploadedFiles, WorkspaceRun
from backend.util.document_preparation import validate_snapshot
from backend.util.preparation_summary import token_count

CARD_TOKENS = 1200
CATALOGUE_TOKENS = 64_000


def _shrink(card):
    """Reduce navigation detail, never the accepted identity or source version."""
    metadata = card.get('metadata') or {}
    spreadsheet = metadata.get('spreadsheet') or {}
    for sheet in reversed(spreadsheet.get('sheets', [])):
        for key in ('samples', 'header_candidates', 'named_tables'):
            if sheet.get(key):
                sheet[key] = sheet[key][:-1]
                spreadsheet['preview_truncated'] = True
                return True
    for key in ('key_points', 'topics', 'parties', 'dates'):
        if metadata.get(key):
            metadata[key] = metadata[key][:-1]
            return True
    for key in ('preview', 'summary', 'headline'):
        value = metadata.get(key)
        if isinstance(value, str) and len(value) > 120:
            # Count the ellipsis inside the target length. A 121-character
            # string must shrink too, or an oversized card can loop forever.
            target = max(120, len(value) // 2)
            metadata[key] = value[:target - 1] + '…'
            return True
    if len(spreadsheet.get('sheets', [])) > 1:
        spreadsheet['sheets'] = spreadsheet['sheets'][:-1]
        spreadsheet['sheets_omitted'] = max(0, spreadsheet.get('sheet_count', 0) - len(spreadsheet['sheets']))
        spreadsheet['preview_truncated'] = True
        return True
    return False


def _prior_file_use(row):
    """Return files read, analyzed or used by completed earlier turns in this chat."""
    from backend.workspace.comparisons import visible_run_ids
    rows = (db.session.query(AgentArtifact)
            .join(WorkspaceRun, WorkspaceRun.id == AgentArtifact.run_id)
            .filter(WorkspaceRun.chat_thread_id == row.chat_thread_id,
                    WorkspaceRun.user_id == row.user_id,
                    WorkspaceRun.status == 'completed',
                    WorkspaceRun.id != row.id,
                    WorkspaceRun.id.in_(visible_run_ids(row)),
                    AgentArtifact.kind.in_(('source', 'analysis', 'python_execution')))
            .all())
    source_files = {}
    read_files, used_files, analysis_ids = set(), set(), set()
    for artifact in rows:
        try:
            value = json.loads(artifact.content_json or '{}')
        except (TypeError, ValueError):
            continue
        if not isinstance(value, dict):
            continue
        if artifact.kind == 'source':
            files = {ref.get('file_id') for ref in value.get('references') or []
                     if isinstance(ref, dict) and ref.get('file_id')}
            source_files[artifact.id] = files
            read_files |= files
        elif artifact.kind == 'analysis':
            analysis_ids |= set(value.get('resolved_material_ids') or value.get('material_ids') or [])
        elif artifact.kind == 'python_execution':
            used_files |= {ref.get('file_id') for ref in value.get('references') or []
                           if isinstance(ref, dict) and ref.get('file_id')}
    analyzed_files = set()
    for artifact_id in analysis_ids:
        analyzed_files |= source_files.get(artifact_id, set())
    return read_files, analyzed_files, used_files


def _compact_card(card, *, spreadsheet, read=False, used=False):
    """Keep identity, coverage and identifying summary; drop verbose preparation detail."""
    compact = {key: card.get(key) for key in (
        'file_id', 'filename', 'relative_path', 'scope', 'current', 'generation',
        'source_hash', 'characters', 'prepared_artifact_id', 'warning', 'location_capabilities')}
    coverage = card.get('coverage') or {}
    extraction = coverage.get('extraction') or {}
    compact_coverage = {'status': extraction.get('status') or coverage.get('status'),
                        'gap_count': extraction.get('gap_count', 0)}
    if spreadsheet:
        gaps = []
        for gap in extraction.get('gaps') or []:
            if isinstance(gap, dict):
                gaps.append({key: gap.get(key) for key in ('code', 'sheet', 'count') if gap.get(key) is not None})
        if gaps:
            compact_coverage['gaps'] = gaps
    compact['coverage'] = compact_coverage
    metadata = card.get('metadata') or {}
    compact_metadata = {key: metadata.get(key) for key in ('document_kind', 'headline', 'summary') if metadata.get(key)}
    if not spreadsheet:
        key_points = metadata.get('key_points') or []
        if key_points:
            compact_metadata['key_points'] = key_points[:3]
        topics = metadata.get('topics') or []
        if topics:
            compact_metadata['topics'] = topics[:6]
        dates = metadata.get('dates') or []
        if dates:
            compact_metadata['dates'] = dates[:4]
        parties = metadata.get('parties') or []
        if parties:
            compact_metadata['parties'] = parties[:6]
    if spreadsheet:
        source = metadata.get('spreadsheet') or {}
        sheets = []
        for sheet in (source.get('sheets') or [])[:8]:
            if not isinstance(sheet, dict):
                continue
            item = {key: sheet.get(key) for key in (
                'name', 'used_range', 'header_candidates', 'samples', 'formula_count',
                'missing_formula_cache_count', 'nonempty_row_count', 'row_count', 'column_count')
                if sheet.get(key) not in (None, [], '')}
            if isinstance(item.get('samples'), list):
                item['samples'] = item['samples'][:3]
            if isinstance(item.get('header_candidates'), list):
                item['header_candidates'] = item['header_candidates'][:3]
            sheets.append(item)
        compact_metadata['spreadsheet'] = {
            'format': source.get('format'),
            'sheet_count': source.get('sheet_count'),
            'sheets': sheets,
            'preview_truncated': source.get('preview_truncated', False),
        }
        if source.get('sheets_omitted'):
            compact_metadata['spreadsheet']['sheets_omitted'] = source['sheets_omitted']
        if used or card.get('previously_used'):
            compact['previously_used'] = True
    elif read or card.get('previously_read'):
        compact['previously_read'] = True
    compact['metadata'] = compact_metadata
    return compact


def documents(row):
    """Serialize exactly the frozen files, including matter/current distinctions."""
    snapshot = json.loads(row.data_json)['document_snapshot']
    available = validate_snapshot(row.user_id, row.chat_thread_id, snapshot)
    from backend.util.prepared_retrieval import authorized_artifacts
    artifacts = authorized_artifacts(snapshot, include_capabilities=True)
    ids = [entry['file_id'] for entry in snapshot['files']]
    lengths = dict(db.session.query(UploadedFiles.unique_id, func.length(UploadedFiles.content))
                   .filter(UploadedFiles.unique_id.in_(ids)).all()) if ids else {}
    read_files, analyzed_files, used_files = _prior_file_use(row)
    seen = read_files | analyzed_files | used_files
    result = []
    for entry in snapshot['files']:
        info = available[entry['file_id']]
        metadata = copy.deepcopy(info.get('metadata') or {})
        # The prepared summary is the canonical identifying description. The
        # preview is often byte-identical and otherwise repeats it.
        if metadata.get('summary') and metadata.get('preview') is not None:
            metadata.pop('preview', None)
        card = {**entry, 'filename': info.get('filename'), 'relative_path': info.get('relative_path'),
                'metadata': metadata, 'coverage': info.get('coverage'), 'warning': info.get('warning'),
                'characters': lengths.get(entry['file_id']) or 0}
        card['location_capabilities'] = artifacts[entry['file_id']]['artifact']['location_capabilities']
        card['prepared_artifact_id'] = card.pop('artifact_id')
        spreadsheet = (str(card.get('filename') or '').lower().endswith(('.xlsx', '.csv')) or
                       (metadata.get('document_kind') == 'spreadsheet'))
        current_attachment = entry.get('scope') == 'chat' and entry.get('current')
        if entry['file_id'] in seen and not current_attachment:
            card = _compact_card(card, spreadsheet=spreadsheet,
                                 read=entry['file_id'] in (read_files | analyzed_files),
                                 used=entry['file_id'] in used_files)
        while token_count(card) > CARD_TOKENS and _shrink(card):
            pass
        result.append(card)
    # Large workbooks must not crowd other file identities out of the first call.
    while token_count(result) > CATALOGUE_TOKENS:
        if not any(_shrink(card) for card in sorted(result, key=token_count, reverse=True)):
            break
    return result


def document_sections(row):
    """Group the controller-facing catalogue without changing the flat tool view."""
    cards = documents(row)
    sections = {'documents': cards, 'project_documents': [], 'current_attachments': [], 'earlier_chat_documents': []}
    for card in cards:
        spreadsheet = (str(card.get('filename') or '').lower().endswith(('.xlsx', '.csv')) or
                       ((card.get('metadata') or {}).get('document_kind') == 'spreadsheet'))
        if card.get('scope') == 'matter':
            sections['project_documents'].append(_compact_card(card, spreadsheet=spreadsheet))
        elif card.get('scope') == 'chat' and card.get('current'):
            sections['current_attachments'].append(card)
        else:
            sections['earlier_chat_documents'].append(_compact_card(card, spreadsheet=spreadsheet))
    return sections


def generated_files(row, limit=20):
    """List completed generated files from earlier turns in the same chat.

    These are read-only inputs for later turns. They are not part of the frozen
    source snapshot, and they are never exposed across chats or accounts.
    """
    from backend.workspace.comparisons import visible_run_ids
    rows = (db.session.query(AgentArtifact, WorkspaceRun)
            .join(WorkspaceRun, WorkspaceRun.id == AgentArtifact.run_id)
            .filter(AgentArtifact.kind == 'derived_file',
                    WorkspaceRun.chat_thread_id == row.chat_thread_id,
                    WorkspaceRun.user_id == row.user_id,
                    WorkspaceRun.status == 'completed',
                    WorkspaceRun.id.in_(visible_run_ids(row)),
                    WorkspaceRun.id != row.id)
            .order_by(AgentArtifact.created_at.desc())
            .limit(limit)
            .all())
    result = []
    for artifact, run in rows:
        try:
            value = json.loads(artifact.content_json)
            delivered = {item.get('file_id') for item in
                         (json.loads(run.result_json or '{}').get('output_files') or [])
                         if isinstance(item, dict)}
        except (TypeError, ValueError):
            continue
        result.append({
            'artifact_id': artifact.id,
            'file_id': artifact.id,
            'filename': value.get('filename'),
            'file_size': value.get('file_size'),
            'sha256': value.get('sha256'),
            'run_id': run.id,
            'created_at': artifact.created_at.isoformat() if artifact.created_at else None,
            'delivered': artifact.id in delivered,
        })
    # Prefer files the earlier turn explicitly delivered, then newest first.
    result.sort(key=lambda item: (item['delivered'], item['created_at'] or ''), reverse=True)
    return result
