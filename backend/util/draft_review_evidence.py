"""Resolve original passages for saved-draft reviews without committing the session."""

import json
from collections import defaultdict

from sqlalchemy.orm import load_only

from backend.database import db
from backend.models import AgentArtifact, AgentStep, ChatThread, DocumentPreparedArtifact, UploadedFiles, WorkspaceRun
from backend.util import draft_history, workspace_service as service
from backend.util.document_drafts import draft_text
from backend.util.document_preparation import PreparationError, validate_snapshot
from backend.workspace.comparisons import can_read_run


def _wording(draft):
    return draft.get('title') or '', draft_text(draft)


def _material_ids(value):
    return value.get('resolved_material_ids', value.get('material_ids', []))


def _prior_reads(row, through):
    steps = AgentStep.query.with_entities(AgentStep.name, AgentStep.result_json).filter(
        AgentStep.run_id == row.id, AgentStep.sequence < through, AgentStep.state == 'ready',
        AgentStep.name.in_(('read_sources', 'read_documents', 'read_authority', 'search_sources')),
    ).order_by(AgentStep.sequence)
    originals, found_excerpt = [], False
    for name, raw in steps:
        value = json.loads(raw or '{}')
        if value.get('error'):
            continue
        if name == 'search_sources':
            found_excerpt |= any((item.get('excerpt') or '').strip() for item in value.get('results', []))
            continue
        identifier = value.get('passage_artifact_id' if name == 'read_authority' else 'artifact_id')
        if identifier:
            originals.append(identifier)
    return originals, found_excerpt


class _Evidence:
    def __init__(self, row, snapshot, through):
        self.row = row
        self.snapshot = snapshot
        self.through = through
        self.files = {item['file_id']: item for item in snapshot['files']}
        self.visible = {}
        self.uploads = defaultdict(list)
        self.authorities = {}
        self.unavailable = {}
        self.visited = set()
        self.authority_runs = {row.id: True}
        self.source_used = False
        self.material_uses = []

    def artifact(self, identifier):
        artifact = db.session.get(AgentArtifact, identifier)
        if artifact is None:
            return None
        if artifact.run_id == self.row.id:
            step = db.session.get(AgentStep, artifact.step_id)
            return artifact if step and step.state == 'ready' and step.sequence < self.through else None
        if artifact.run_id not in self.visible:
            owner = db.session.get(WorkspaceRun, artifact.run_id)
            self.visible[artifact.run_id] = owner is not None and owner.status == 'completed' and can_read_run(self.row, owner)
        return artifact if self.visible[artifact.run_id] else None

    def gap(self, identifier, reason):
        self.unavailable[identifier, reason] = {'artifact_id': identifier, 'status': 'unavailable', 'reason': reason}

    def reference(self, ref, identifier):
        self.source_used = True
        file_id = ref.get('file_id')
        version = ref.get('prepared_artifact_id') or ref.get('artifact_id')
        if file_id not in self.files or self.files[file_id]['artifact_id'] != version:
            self.gap(identifier, 'An original upload or its recorded version is outside the current source scope.')
            return False
        self.uploads[file_id].append((identifier, ref.get('start'), ref.get('end')))
        return True

    def authority(self, artifact, value):
        self.source_used = True
        if artifact.run_id not in self.authority_runs:
            owner = db.session.get(WorkspaceRun, artifact.run_id)
            try:
                validate_snapshot(owner.user_id, owner.chat_thread_id, json.loads(owner.data_json)['document_snapshot'])
            except PreparationError:
                self.authority_runs[artifact.run_id] = False
            else:
                self.authority_runs[artifact.run_id] = True
        if not self.authority_runs[artifact.run_id]:
            self.gap(artifact.id, 'The recorded authority passage is outside its original source scope.')
            return False
        text = value.get('text')
        if not isinstance(text, str) or not text.strip():
            self.gap(artifact.id, 'The recorded authority passage has no readable text.')
            return False
        locators = {key: value[key] for key in ('url', 'opinion_id', 'text_sha256', 'start', 'end') if key in value}
        identifier = 'passage-' + service.fingerprint({**locators, 'text': text})
        if identifier not in self.authorities:
            record = {'artifact_id': identifier, 'status': 'available', 'kind': 'authority_source',
                      'origin_artifact_id': artifact.id, **locators}
            material = {**record, 'text': text,
                        **{key: value[key] for key in ('title', 'locations', 'location_note', 'opinion_role',
                                                     'publication_source', 'unreadable_pages') if key in value}}
            self.authorities[identifier] = (record, material)
        return True

    def material(self, identifier, *, explicit=False, original=False):
        self.source_used |= original
        if identifier in self.visited and not explicit:
            return
        self.visited.add(identifier)
        artifact = self.artifact(identifier)
        if artifact is None:
            if explicit:
                raise ValueError('Additional evidence must be an authorized saved original passage.')
            self.gap(identifier, 'A recorded draft input is no longer available to this run.')
            return
        value = json.loads(artifact.content_json)
        if artifact.kind == 'source' and value.get('references'):
            available = [self.reference(reference, identifier) for reference in value['references']]
            if explicit and not all(available):
                raise ValueError('Additional evidence uses an upload version outside the current source scope.')
            return
        if artifact.kind == 'authority_source' and value.get('role') == 'passage':
            if not self.authority(artifact, value) and explicit:
                raise ValueError('Additional evidence must contain readable original authority text.')
            return
        if explicit:
            raise ValueError('Additional evidence must be an original passage, not a search summary, notes, or analysis.')
        if artifact.kind == 'analysis':
            self.material_uses.extend(value.get('material_uses', []))
            for source_id in _material_ids(value):
                self.material(source_id)
            for target_id in value.get('resolved_target_ids', value.get('target_ids', [])):
                target = self.artifact(target_id)
                if target is not None and target.kind in ('source', 'authority_source', 'authority_research'):
                    self.material(target_id)
        elif artifact.kind == 'authority_research':
            for source in value.get('sources', []):
                passages = source.get('passage_artifact_ids', [])
                if not passages:
                    passages = [read['artifact_id'] for read in source.get('reads', []) if read.get('artifact_id')]
                for passage_id in passages:
                    self.material(passage_id, original=True)

    def accepted_review(self, owner, candidate_id):
        if owner.id == self.row.id:
            return
        accepted = (json.loads(owner.result_json or '{}').get('draft_review') or {})
        if accepted.get('candidate_id') != candidate_id or accepted.get('withheld'):
            return
        saved = self.artifact(accepted['review_id'])
        if saved is None or saved.kind != 'draft_review' or saved.run_id != owner.id:
            self.gap(candidate_id, 'The earlier draft’s accepted review provenance is unavailable.')
            return
        review = json.loads(saved.content_json)
        if review.get('candidate_id') != candidate_id or review.get('candidate_digest') != accepted.get('candidate_digest'):
            self.gap(candidate_id, 'The earlier draft’s accepted review provenance does not match that version.')
            return
        for record in review.get('evidence_manifest', []):
            if record.get('status') != 'available':
                continue
            if record.get('kind') == 'source':
                self.reference(record, candidate_id)
            elif record.get('kind') == 'authority_source' and record.get('origin_artifact_id'):
                self.material(record['origin_artifact_id'], original=True)

    def lineage(self, candidate):
        payload = json.loads(self.row.payload_json or '{}')
        initial = payload.get('agent_context', {}).get('state', {}).get('draft') or {}
        target_id = json.loads(self.row.data_json).get('draft_document_id')
        candidate_value = json.loads(candidate.content_json)
        draft = candidate_value['draft']
        # A first edit from an upload creates an Output draft, not an export-only edit.
        imported = False
        visited = set()
        while candidate is not None and candidate.id not in visited:
            visited.add(candidate.id)
            value = json.loads(candidate.content_json)
            body = value['draft']
            owner = db.session.get(WorkspaceRun, candidate.run_id)
            if (value.get('draft_document_id') not in (None, target_id)
                    or (owner.draft_document_id is not None and owner.draft_document_id != self.row.draft_document_id)):
                self.gap(candidate.id, 'The earlier draft evidence belongs to a different document.')
                break
            for source_id in _material_ids(value):
                self.material(source_id)
            for ref in value.get('references', []):
                self.reference(ref, candidate.id)
            self.accepted_review(owner, candidate.id)
            imported |= candidate.run_id == self.row.id and value.get('revision_target') in self.files
            restored_id = value.get('restored_from_version_id')
            if restored_id:
                # The ordinary parent is the draft being replaced, not the restored source.
                document = service.validate_document_target(self.row)
                restored = next((v for v in draft_history.entries(document) if v['version_id'] == restored_id), None)
                parent = (restored.get('candidate_id') or restored['_draft'].get('revision_id')) if restored else None
                historical = self.artifact(parent) if parent else None
                if (not restored or historical is None or historical.kind != 'draft'
                        or _wording(json.loads(historical.content_json)['draft']) != _wording(restored['_draft'])):
                    self.gap(candidate.id, 'Original evidence provenance for the restored version is unavailable.')
                    for source_id in body.get('authority_source_ids', []):
                        self.material(source_id, original=True)
                    break
                candidate = historical
            else:
                parent = body.get('parent_revision_id')
                candidate = self.artifact(parent) if parent else None
                if parent and (candidate is None or candidate.kind != 'draft'):
                    self.gap(parent, 'Original evidence provenance for the earlier draft is unavailable.')
                    break
        return imported or _wording(draft) != _wording(initial)

    def upload_records(self, include_text):
        if not self.uploads:
            return []
        file_ids = list(self.uploads)
        prepared_ids = [self.files[file_id]['artifact_id'] for file_id in file_ids]
        prepared_columns = [DocumentPreparedArtifact.id, DocumentPreparedArtifact.document_id,
                            DocumentPreparedArtifact.coverage_json]
        if include_text:
            prepared_columns.append(DocumentPreparedArtifact.manifest_json)
        prepared = {a.id: a for a in DocumentPreparedArtifact.query.options(load_only(*prepared_columns))
                    .filter(DocumentPreparedArtifact.id.in_(prepared_ids))}
        columns = [UploadedFiles.unique_id, UploadedFiles.original_filename, UploadedFiles.source,
                   UploadedFiles.chat_thread_id, UploadedFiles.project_id]
        if include_text:
            columns.append(UploadedFiles.content)
        files = {f.unique_id: f for f in UploadedFiles.query.options(load_only(*columns))
                 .filter(UploadedFiles.unique_id.in_(file_ids))}
        chat = db.session.get(ChatThread, self.row.chat_thread_id)
        records = []
        for file_id in sorted(file_ids):
            entry = self.files[file_id]
            source = files.get(file_id)
            version = prepared.get(entry['artifact_id'])
            if (not source or source.source == 'search' or version is None or version.document_id != file_id
                    or not ((entry['scope'] == 'chat' and source.chat_thread_id == chat.id and source.project_id in (None, chat.projectId))
                            or (entry['scope'] == 'matter' and source.chat_thread_id is None and source.project_id == chat.projectId))):
                self.gap(file_id, 'The recorded original upload is no longer readable in this conversation.')
                continue
            coverage = json.loads(version.coverage_json)
            length = coverage.get('source_characters')
            if type(length) is not int:
                length = len(source.content)
            ranges = []
            for identifier, start, end in self.uploads[file_id]:
                if start is None and end is None:
                    start, end = 0, length
                if type(start) is not int or type(end) is not int or not 0 <= start < end <= length:
                    self.gap(identifier, 'The recorded upload interval cannot be read from the original version.')
                    continue
                ranges.append((start, end, identifier))
            merged = []
            for start, end, identifier in sorted(ranges):
                if merged and start <= merged[-1]['end']:
                    merged[-1]['end'] = max(merged[-1]['end'], end)
                    merged[-1]['origins'].add(identifier)
                else:
                    merged.append({'start': start, 'end': end, 'origins': {identifier}})
            blocks = json.loads(version.manifest_json).get('blocks', []) if include_text else []
            for part in merged:
                bounds = {key: part[key] for key in ('start', 'end')}
                original = {'file_id': file_id, 'prepared_artifact_id': version.id, **bounds}
                identifier = 'upload-' + service.fingerprint(original)
                record = {'artifact_id': identifier, 'kind': 'source', 'status': 'available',
                          'filename': source.original_filename, **original}
                material = None
                if include_text:
                    locations = dict.fromkeys(
                        tuple((key, block[key]) for key in ('page', 'paragraph', 'sheet', 'range')
                              if isinstance(block.get(key), (str, int)))
                        for block in blocks if block['start'] < bounds['end'] and block['end'] > bounds['start'])
                    material = {**record, 'text': source.content[bounds['start']:bounds['end']],
                                'original_artifact_ids': sorted(part['origins']),
                                'locations': [dict(loc) for loc in locations if loc],
                                'extraction': coverage.get('extraction')}
                records.append((record, material))
        return records


def collect(row, candidate_id, *, through, additional_ids=(), retained_ids=(), include_text=True):
    """Bind the review to accessible original inputs, even when the writer omitted them."""
    snapshot = json.loads(row.data_json)['document_snapshot']
    # Existing ownership and snapshot validation is read-only. Never use
    # prepared_retrieval here, whose helpers commit before returning source text.
    validate_snapshot(row.user_id, row.chat_thread_id, snapshot)
    evidence = _Evidence(row, snapshot, through)
    candidate = evidence.artifact(candidate_id)
    if candidate is None or candidate.run_id != row.id or candidate.kind != 'draft':
        raise ValueError('Review requires an exact saved draft candidate from this run.')
    changed = evidence.lineage(candidate)
    read_ids, found_excerpt = _prior_reads(row, through)
    for identifier in read_ids:
        # A paged read can return a saved analysis or draft instead of original text.
        artifact = evidence.artifact(identifier)
        if artifact is not None and artifact.kind in ('source', 'authority_source'):
            evidence.material(identifier)
    for identifier in retained_ids:
        evidence.material(identifier, original=True)
    for identifier in additional_ids:
        evidence.material(identifier, explicit=True)
    records = evidence.upload_records(include_text) + list(evidence.authorities.values())
    records.sort(key=lambda entry: entry[0]['artifact_id'])
    unavailable = sorted(evidence.unavailable.values(), key=lambda item: (item['artifact_id'], item['reason']))
    # Unknown manual or legacy draft provenance is worth disclosing but cannot
    # establish source use on its own. A recorded missing source can.
    source_used = evidence.source_used or found_excerpt
    manifest = [record for record, _ in records] + unavailable
    if found_excerpt and not evidence.source_used:
        manifest.append({'status': 'navigation', 'reason': 'Search located an excerpt. Read original text before review.'})
    return {'required': changed and source_used, 'manifest': manifest, 'material_uses': evidence.material_uses,
            'materials': [material for _, material in records] if include_text else [],
            'unavailable': unavailable}
