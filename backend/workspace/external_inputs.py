"""Stage verified original uploads for an external agent turn.

The workspace agent reads canonical extracted text, but an external web agent
(for example ChatGPT) needs the exact user files. This module keeps that path
explicit: validate the accepted snapshot, verify original bytes against the
recorded SHA-256, and duplicate selected files with their human filenames into
a temporary directory for the browser driver.
"""
import hashlib
import json
import os
import shutil
import tempfile
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from backend.models import DocumentPreparation
from backend.util.prepared_retrieval import authorized_artifacts


def select_unuploaded_files(snapshot, already_uploaded_file_ids=()):
    """Return snapshot entries not yet uploaded to the external conversation."""
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get('files'), list):
        raise ValueError('The comparison has no accepted document snapshot.')
    entries = snapshot['files']
    if any(not isinstance(entry, dict) or not isinstance(entry.get('file_id'), str) for entry in entries):
        raise ValueError('The accepted document snapshot is invalid.')
    uploaded = set(already_uploaded_file_ids or ())
    if any(not isinstance(file_id, str) for file_id in uploaded):
        raise ValueError('Saved external upload identities are invalid.')
    return [entry for entry in entries if entry['file_id'] not in uploaded]


def _staged_name(filename):
    name = os.path.basename((filename or '').replace('\\', '/'))
    if not name or name in {'.', '..'}:
        raise ValueError('An attached document has no usable filename.')
    return name


def _copy_verified_source(entry, doc):
    """Copy one accepted source file after checking identity and location."""
    from backend.util.document_preparation import source_root

    root = source_root()
    source_key = doc.source_key
    if not isinstance(source_key, str) or not source_key:
        raise ValueError(f'Original file bytes are unavailable for {doc.filename}; upload the file again.')
    path = Path(source_key)
    resolved = path.resolve()
    if path.is_symlink() or root not in resolved.parents or not resolved.is_file():
        raise ValueError(f'Original file bytes are unavailable for {doc.filename}; upload the file again.')
    digest = hashlib.sha256()
    with resolved.open('rb') as original:
        for block in iter(lambda: original.read(1024 * 1024), b''):
            digest.update(block)
    if digest.hexdigest() != entry.get('source_hash'):
        raise ValueError(f'Original file content changed for {doc.filename}; upload the file again.')
    return resolved


@contextmanager
def stage_turn_inputs(row, *, already_uploaded_file_ids=(), root_dir=None):
    """Yield the prompt and verified staged files for one external turn.

    Temporary copies are written under a private directory and removed when
    the context exits. Persistent ``DocumentPreparation.source_key`` files are
    never modified.
    """
    data = json.loads(row.data_json or '{}')
    snapshot = data.get('document_snapshot')
    query = data.get('query')
    if not isinstance(query, str) or not query.strip():
        raise ValueError('The comparison has no saved user prompt.')
    if not isinstance(snapshot, dict):
        raise ValueError('The comparison has no accepted document snapshot.')
    # Reauthorize the submitted snapshot and canonical rows before file I/O.
    authorized_artifacts(snapshot)
    selected = select_unuploaded_files(snapshot, already_uploaded_file_ids)
    ids = [entry['file_id'] for entry in selected]
    rows = {doc.id: doc for doc in DocumentPreparation.query.filter(
        DocumentPreparation.id.in_(ids)).all()} if ids else {}
    missing = [uid for uid in ids if uid not in rows]
    if missing:
        raise ValueError('An attached document is no longer available in this conversation.')
    sources = [(entry, rows[entry['file_id']]) for entry in selected]

    base = Path(root_dir) if root_dir is not None else None
    if base is not None:
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
    staging = Path(tempfile.mkdtemp(prefix='external-turn-', dir=str(base) if base else None))
    try:
        os.chmod(staging, 0o700)
        names = [_staged_name(doc.filename) for _, doc in sources]
        counts = Counter(names)
        files = []
        for index, ((entry, doc), name) in enumerate(zip(sources, names)):
            verified = _copy_verified_source(entry, doc)
            if counts[name] > 1:
                target_dir = staging / str(index + 1)
                target_dir.mkdir(mode=0o700)
            else:
                target_dir = staging
            staged_path = target_dir / name
            shutil.copyfile(verified, staged_path)
            os.chmod(staged_path, 0o600)
            files.append({
                'file_id': entry['file_id'],
                'filename': doc.filename,
                'relative_path': doc.relative_path,
                'staged_path': str(staged_path),
                'file_size': doc.file_size,
                'source_hash': entry['source_hash'],
                'prepared_artifact_id': entry['artifact_id'],
            })
        yield {'query': query, 'staging_dir': str(staging), 'files': files}
    finally:
        shutil.rmtree(staging, ignore_errors=True)
