"""Copy the local 0005 owner and history into a fresh, isolated 0006 Workspace."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile


ROOT = Path(__file__).resolve().parents[1]
SOURCE_REVISION = '0005_project_contexts'
TARGET_REVISION = '0006_external_agent_sessions'


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def quote(identifier):
    return '"' + identifier.replace('"', '""') + '"'


def verify_source(db):
    if db.execute('SELECT version_num FROM legacy.alembic_version').fetchall() != [(SOURCE_REVISION,)]:
        raise ValueError(f'The source must be a Workspace database at {SOURCE_REVISION}.')
    owner = db.execute('''
        SELECT u.id FROM legacy.user AS u JOIN legacy.local_auth_bootstrap AS b ON u.id=b.user_id
        WHERE b.id=1 AND u.is_disabled=0 AND length(u.password_hash)>0
    ''').fetchall()
    if len(owner) != 1 or db.execute('SELECT count(*) FROM legacy.user').fetchone()[0] != 1:
        raise ValueError('The source must have exactly one enabled local owner.')
    for table, column in (('projects', 'userId'), ('workspace_runs', 'user_id'),
                          ('workspace_usage', 'userId'), ('document_upload_groups', 'owner_id')):
        if db.execute(f'SELECT 1 FROM legacy.{table} WHERE {column} IS NOT ? LIMIT 1', owner[0]).fetchone():
            raise ValueError(f'The source has rows outside the local owner in {table}.')
    active = db.execute('''
        SELECT 1 FROM legacy.workspace_runs
        WHERE status NOT IN ('completed', 'failed', 'cancelled') OR dispatch_pending
              OR active_chat_thread_id IS NOT NULL OR lease_token IS NOT NULL
        UNION ALL
        SELECT 1 FROM legacy.document_preparations
        WHERE status NOT IN ('ready', 'failed', 'cancelled') OR dispatch_pending OR lease_token IS NOT NULL
        LIMIT 1
    ''').fetchone()
    if active:
        raise ValueError('Finish active requests and document preparations before transferring.')
    if db.execute('PRAGMA legacy.foreign_key_check').fetchone():
        raise ValueError('The source database has inconsistent references.')


def table_counts(db, schema):
    tables = db.execute(f'''
        SELECT name FROM {schema}.sqlite_master
        WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name!='alembic_version'
        ORDER BY name
    ''')
    return {name: db.execute(f'SELECT count(*) FROM {schema}.{quote(name)}').fetchone()[0]
            for name, in tables}


def original_files(roots, wanted):
    """Find original uploads by the saved size and SHA-256, including archived inputs."""
    matches = {}
    for root in roots:
        for directory, subdirs, names in os.walk(root):
            subdirs[:] = sorted(name for name in subdirs if not name.startswith(
                ('.', 'venv-', 'node_modules', '__pycache__')))
            for name in sorted(names):
                path = Path(directory) / name
                if path.is_symlink() or not path.is_file():
                    continue
                size = path.stat().st_size
                if size in wanted and (checksum := digest(path)) in wanted[size]:
                    matches.setdefault((size, checksum), path)
    return matches


def stored_path(root, key):
    if not isinstance(key, str):
        raise ValueError('Invalid saved file reference.')
    candidate = root / key
    if Path(key).is_absolute() or root.resolve() not in candidate.resolve().parents:
        raise ValueError('Saved file reference leaves its storage directory.')
    return candidate


def plan_files(db, legacy_storage, backup_roots):
    uploads = db.execute('''
        SELECT id, filename, status, file_size, source_hash
        FROM legacy.document_preparations WHERE source_hash IS NOT NULL OR source_key IS NOT NULL
        ORDER BY id
    ''').fetchall()
    wanted = defaultdict(set)
    for _, _, status, size, checksum in uploads:
        if status != 'cancelled' and checksum:
            wanted[size].add(checksum)
    originals = original_files([legacy_storage / 'sources', *backup_roots], wanted)
    copies, missing, source_keys = {}, [], {}
    for document_id, filename, status, size, checksum in uploads:
        source_keys[document_id] = None
        if status == 'cancelled':
            continue
        path = originals.get((size, checksum))
        if path is None:
            missing.append({'kind': 'upload', 'id': document_id, 'sha256': checksum})
            continue
        suffix = Path(filename).suffix.lower()
        suffix = suffix if re.fullmatch(r'\.[a-z0-9]{1,12}', suffix) else ''
        # Give separate preparations their own copies so cleanup of one cannot remove another.
        key = Path('sources') / (hashlib.sha256(document_id.encode()).hexdigest() + suffix)
        source_keys[document_id] = key
        copies[key] = (path, checksum, 'upload')

    roots = {'document_export': 'exports', 'derived_file': 'python', 'external_file': 'python'}
    artifacts = db.execute('''
        SELECT id, kind, content_json FROM legacy.agent_artifacts
        WHERE kind IN ('document_export', 'derived_file', 'external_file', 'python_execution')
        ORDER BY id
    ''')
    for artifact_id, kind, raw in artifacts:
        metadata = json.loads(raw)
        entries = ([(key, None) for key in metadata.get('logs', {}).values()]
                   if kind == 'python_execution' else [(metadata['storage_key'], metadata['sha256'])])
        folder = roots.get(kind, 'python')
        for storage_key, checksum in entries:
            path = stored_path(legacy_storage / folder, storage_key)
            if path.is_symlink() or not path.is_file() or (checksum and digest(path) != checksum):
                missing.append({'kind': kind, 'id': artifact_id, 'storage_key': storage_key})
                continue
            key = Path(folder) / storage_key
            copies[key] = (path, checksum or digest(path), kind)
    return copies, missing, source_keys


def copy_rows(db, counts, source_keys, target_storage):
    if db.execute('SELECT version_num FROM main.alembic_version').fetchall() != [(TARGET_REVISION,)]:
        raise ValueError(f'The fresh database must be at {TARGET_REVISION}.')
    target_counts = table_counts(db, 'main')
    if set(target_counts) != set(counts) | {'external_agent_sessions'} or any(target_counts.values()):
        raise ValueError('Unexpected tables or existing rows in the fresh database.')
    db.execute('PRAGMA defer_foreign_keys=ON')
    for table in counts:
        name = quote(table)
        columns = [row[1] for row in db.execute(f'PRAGMA legacy.table_info({name})')]
        target_columns = [row[1] for row in db.execute(f'PRAGMA main.table_info({name})')]
        if set(columns) != set(target_columns):
            raise ValueError(f'The fresh database changed the columns in {table}.')
        selection = ', '.join(map(quote, columns))
        db.execute(f'INSERT INTO main.{name} ({selection}) SELECT {selection} FROM legacy.{name}')
    db.executemany('UPDATE main.document_preparations SET source_key=? WHERE id=?', (
        (str(target_storage / key) if key else None, document_id)
        for document_id, key in source_keys.items()
    ))
    if table_counts(db, 'main') != counts | {'external_agent_sessions': 0}:
        raise ValueError('The copied row counts differ from the source.')
    for table in counts:
        name = quote(table)
        columns = db.execute(f'PRAGMA main.table_info({name})').fetchall()
        join = ' AND '.join(f'target.{quote(col)}=original.{quote(col)}' for _, col, _, _, _, pk in columns if pk)
        if not join:
            raise ValueError(f'No primary key available to verify {table}.')
        compared = [quote(col) for _, col, _, _, _, _ in columns
                    if not (table == 'document_preparations' and col == 'source_key')]
        different = ' OR '.join(f'target.{col} IS NOT original.{col}' for col in compared)
        if db.execute(f'''
            SELECT 1 FROM legacy.{name} AS original
            WHERE NOT EXISTS (
                SELECT 1 FROM main.{name} AS target WHERE {join} AND NOT ({different})
            ) LIMIT 1
        ''').fetchone():
            raise ValueError(f'The copied data differs from the source in {table}.')
    if db.execute('PRAGMA main.foreign_key_check').fetchone() or db.execute('PRAGMA main.integrity_check').fetchall() != [('ok',)]:
        raise ValueError('The new database failed its integrity checks.')


def initialize_database(path):
    from flask_migrate import upgrade
    from backend.app import create_app

    path.touch(mode=0o600, exist_ok=False)
    app = create_app({'SQLALCHEMY_DATABASE_URI': f'sqlite:///{path}'})
    with app.app_context():
        upgrade(directory=str(ROOT / 'migrations'))


def transfer(source, destination, legacy_storage, storage, backup_roots, *, dry_run):
    if destination.exists() or destination.is_symlink() or storage.exists() or storage.is_symlink():
        raise ValueError('The target database and storage must both be new.')
    if storage == legacy_storage or legacy_storage in storage.parents or storage in legacy_storage.parents:
        raise ValueError('The target storage must be separate from the legacy storage.')
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix='.history-transfer-') as temp:
        stage = Path(temp)
        staged_database, staged_storage = stage / 'new.db', stage / 'storage'
        if not dry_run:
            initialize_database(staged_database)
        database = ':memory:' if dry_run else staged_database.as_uri() + '?mode=rw'
        with closing(sqlite3.connect(database, uri=True)) as db, db:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('ATTACH DATABASE ? AS legacy', (source.as_uri() + '?mode=ro',))
            db.execute('BEGIN')
            verify_source(db)
            counts = table_counts(db, 'legacy')
            copies, missing, source_keys = plan_files(db, legacy_storage, backup_roots)
            if not dry_run:
                staged_storage.mkdir(mode=0o700)
                for key, (path, checksum, _) in copies.items():
                    target = staged_storage / key
                    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    shutil.copyfile(path, target)
                    target.chmod(0o600)
                    if digest(target) != checksum:
                        raise ValueError(f'A copied file failed SHA-256 verification: {key}')
                copy_rows(db, counts, source_keys, storage)
        if not dry_run:
            storage.mkdir(mode=0o700)
            try:
                for directory in staged_storage.iterdir():
                    shutil.move(directory, storage / directory.name)
                os.link(staged_database, destination)
            except BaseException:
                shutil.rmtree(storage)
                raise
    return {
        'dry_run': dry_run, 'source_revision': SOURCE_REVISION, 'target_revision': TARGET_REVISION,
        'rows': counts, 'files': dict(Counter(kind for _, _, kind in copies.values())),
        'unavailable_files': missing,
        'cancelled_uploads_excluded': len(source_keys) - sum(bool(key) for key in source_keys.values())
                                      - sum(item['kind'] == 'upload' for item in missing),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=ROOT / 'instance/zyx-agentic-llms.db')
    parser.add_argument('--destination', type=Path, default=ROOT / 'instance/workspace-primary.db')
    parser.add_argument('--legacy-storage', type=Path, default=ROOT / 'instance/workspace')
    parser.add_argument('--storage', type=Path, default=ROOT / 'instance/workspace-primary')
    parser.add_argument('--backup-root', type=Path, action='append', default=[])
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    instance = ROOT / 'instance'
    paths = [path.resolve() for path in (args.source, args.destination, args.legacy_storage, args.storage)]
    if any(instance not in path.parents for path in paths):
        parser.error('Database and storage paths must be under this project instance directory.')
    backups = [path.resolve() for path in args.backup_root]
    if any(ROOT not in path.parents or not path.is_dir() for path in backups):
        parser.error('Backup roots must be existing directories inside this repository.')
    try:
        report = transfer(*paths, backups, dry_run=args.dry_run)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f'Transfer failed: {exc}\n')
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
