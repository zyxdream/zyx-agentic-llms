#!/usr/bin/env python3
"""Validate/freeze two reading cases without uploading or calling providers."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import shutil
from datetime import date
from urllib.parse import urlsplit

PACK = Path(__file__).resolve().parent
ROOT = PACK.parents[2]


def shared():
    spec = importlib.util.spec_from_file_location('reading_benchmark_prepare', PACK.parent / 'model-benchmark/prepare.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.PACK = PACK
    module.ROOT = ROOT
    original = module.validate
    def validate(cfg):
        original(cfg)
        validate_evaluation_metadata(module.PACK, cfg, module.digest)
    module.validate = validate
    return module


def validate_evaluation_metadata(pack, cfg, digest):
    if cfg.get('benchmark_version') != 'document-reading-v2':
        return  # Historical packs retain their original contract.
    workflow = next(w for w in cfg['workflows'] if w['id'] == 'sullivan_full_review')
    context = workflow.get('historical_context', {})
    if (context.get('perspective') != 'pre_filing_review'
            or context.get('research_mode') != 'open_research'
            or context.get('on_exposure') != 'record_and_continue'):
        raise ValueError('V2 requires historical open research with record-and-continue accounting.')
    try:
        date.fromisoformat(context.get('cutoff_date', ''))
    except (TypeError, ValueError) as exc:
        raise ValueError('Historical context requires an ISO cutoff date.') from exc
    names = cfg.get('evaluator_only_files', [])
    if not {'reviewer-checks.json', 'exposure-watchlist.json'} <= set(names):
        raise ValueError('Reviewer checks and exposure watchlist must be evaluator-only.')
    for name in names:
        path = (pack / name).resolve()
        if not path.is_relative_to(pack.resolve()) or not path.is_file():
            raise ValueError('Evaluator metadata is missing or outside the pack.')
        if any(f['sha256'] == digest(path) for f in cfg['files'].values()):
            raise ValueError('Evaluator metadata cannot be an agent upload.')
    watchlist = json.loads((pack / 'exposure-watchlist.json').read_text())
    if watchlist.get('evaluator_only') is not True or watchlist.get('never_upload') is not True:
        raise ValueError('Exposure watchlist must remain evaluator-only.')
    entries = watchlist.get('references')
    if not isinstance(entries, list) or not entries:
        raise ValueError('Exposure watchlist requires reference metadata.')
    for entry in entries:
        ref = cfg['evaluator_reference_files'].get(entry['reference_id'])
        if not ref or entry['sha256'] != ref['sha256']:
            raise ValueError('Watchlist hash must match its declared evaluator reference.')
        if not isinstance(entry.get('known_urls'), list) or not entry['known_urls'] or not entry.get('provenance'):
            raise ValueError('Watchlist requires known source URLs and verification provenance.')
        for url in entry['known_urls']:
            parsed = urlsplit(url)
            if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError('Watchlist requires public HTTP(S) source URLs.')


def validate_run(run, *, require_v2=False):
    run = Path(run).resolve()
    cfg = json.loads((run / 'scenarios.json').read_text())
    if require_v2 and (cfg.get('benchmark_version') != 'document-reading-v2' or list(run.glob('*-sha256.json'))):
        raise ValueError('Execution requires a new, unsealed v2 run. Leave historical/frozen runs unchanged.')
    module = shared()
    module.PACK = run
    module.validate(cfg)
    check_frozen_files(run, cfg)


def check_frozen_files(run, cfg):
    """Check evaluator metadata integrity without reopening private PDFs."""
    import hashlib
    identity = json.loads((run / 'code-identity.json').read_text())
    for name in ['scenarios.json', *cfg.get('evaluator_only_files', ['reviewer-checks.json'])]:
        path = (run / name).resolve()
        if not path.is_relative_to(run.resolve()):
            raise ValueError('Frozen evaluator metadata is outside the run.')
        if hashlib.sha256(path.read_bytes()).hexdigest() != identity['runner_hashes'][name]:
            raise ValueError('Frozen evaluation pack changed: ' + name)


def main():
    if len(sys.argv) == 3 and sys.argv[1] == '--validate-run':
        validate_run(sys.argv[2], require_v2=True)
        print('Frozen upload allowlist and held-out references validated.')
        return
    module = shared()
    if '--validate-only' in sys.argv:
        module.main()
        return
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        module.main()
    run = Path(output.getvalue().strip().splitlines()[-1])
    # The shared freezer already hashes all runner files, but copies only its
    # original evaluator key. Copy additional metadata before returning this run.
    cfg = json.loads((run / 'scenarios.json').read_text())
    for name in cfg.get('evaluator_only_files', []):
        if name != 'reviewer-checks.json':
            shutil.copyfile(PACK / name, run / name)
    path = run / 'runtime-configuration.json'
    runtime = json.loads(path.read_text())
    runtime['reading_limits'] = {key: int(os.getenv(key, default)) for key, default in (
        ('DOCUMENT_READING_INPUT_TOKENS', '128000'), ('READING_NOTES_BRIEF_TOKENS', '8000'),
        ('SOURCE_SEARCH_RESPONSE_TOKENS', '8000'))}
    path.write_text(json.dumps(runtime, indent=2) + '\n')
    print(run)


if __name__ == '__main__':
    main()
