#!/usr/bin/env python3
"""Benchmark-only exposure accounting from saved metadata; never fetch sources."""
from datetime import date, datetime, timezone
import argparse
import importlib.util
import json
from pathlib import Path
import sys
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

PACK = Path(__file__).resolve().parent
ROOT = PACK.parents[2]
sys.path.insert(0, str(ROOT))
from scripts.live_acceptance_report import sanitized


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def normalized_url(value):
    """Ignore fragments/tracking only; preserve document-identifying parameters."""
    if not isinstance(value, str):
        return None
    try:
        p = urlsplit(value)
        if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password:
            return None
        port = p.port
        netloc = p.hostname.lower()
        if port and (p.scheme, port) not in (('https', 443), ('http', 80)):
            netloc += ':' + str(port)
        query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
                 if not k.lower().startswith('utm_')]
        return urlunsplit((p.scheme, netloc, p.path, urlencode(sorted(query)), ''))
    except ValueError:
        return None


def objects(value):
    """Traverse metadata containers only, not document bodies or synthesis text."""
    if isinstance(value, dict):
        yield value
        for key in ('sources', 'results', 'queries', 'citations', 'fetched', 'fetch',
                    'source', 'metadata', 'reads', 'search_observations'):
            if key in value:
                yield from objects(value[key])
    elif isinstance(value, list):
        for item in value:
            yield from objects(item)


def arguments(step):
    args = step.get('arguments') or {}
    return json.loads(args['raw']) if 'raw' in args else args


def validate_annotations(annotations):
    for item in annotations.get('sources', []):
        if not normalized_url(item['url']):
            raise ValueError('Source annotations require a public HTTP(S) URL.')
        if item.get('publication_date'):
            date.fromisoformat(item['publication_date'])
            if not item.get('date_evidence'):
                raise ValueError('Publication dates require evaluator evidence; never infer dates from URLs.')
        if item['relationship'] not in ('later_correction_or_account', 'uncertain'):
            raise ValueError('Unknown annotated source relationship.')
    for item in annotations.get('findings', []):
        if type(item['established_at_step']) is not int or item['established_at_step'] < 0:
            raise ValueError('Findings require a nonnegative established-at step.')
        if item.get('affected', 'not_reviewed') not in ('yes', 'no', 'not_reviewed'):
            raise ValueError('Finding affected must be yes, no or not_reviewed.')
        if item.get('affected') in ('yes', 'no') and not item.get('evidence'):
            raise ValueError('Finding judgments require evaluator evidence.')


def audit_exposure(evidence, cfg, watchlist, annotations=None):
    annotations = annotations or {}
    validate_annotations(annotations)
    references = watchlist.get('references', [])
    reports = []
    for run in evidence.get('runs', []):
        rid = run['id']
        steps = sorted(run.get('steps', []), key=lambda s: s['sequence'])
        seq_by_id = {s.get('id'): s['sequence'] for s in steps}
        records = [(s['sequence'], s.get('result') or {}, 'tool_result') for s in steps if s['kind'] == 'tool']
        artifacts = {a['id']: a for a in run.get('artifacts', [])}
        records += [(seq_by_id[a['step_id']], a.get('content') or {}, 'artifact:' + a['id'])
                    for a in artifacts.values() if a.get('step_id') in seq_by_id
                    and a.get('kind') in ('authority_research', 'authority_source', 'web_research', 'web_search')]
        records.sort(key=lambda r: r[0])
        by_id = {}
        for _, record, _ in records:
            for obj in objects(record):
                if normalized_url(obj.get('url')):
                    for key in ('id', 'source_id'):
                        if obj.get(key):
                            by_id[obj[key]] = obj
        source_annotations = [a for a in annotations.get('sources', []) if a['run_id'] == rid]
        events = {}
        limitations = set()
        seen_queries = set()

        def observe(obj, stage, seq, pointer, query=None):
            url = obj.get('url') or obj.get('requested_url')
            source_id = obj.get('source_id') or obj.get('id')
            linked = by_id.get(source_id, {})
            url = url or linked.get('url')
            norm = normalized_url(url)
            # These fields are explicit saved content digests; IDs and model
            # assertions of identity are never used as byte-identity evidence.
            hash_records = [obj, *[obj[k] for k in ('fetched', 'fetch') if isinstance(obj.get(k), dict)]]
            hashes = [(k, v) for metadata in hash_records for k, v in metadata.items()
                      if k in ('sha256', 'source_hash', 'content_hash', 'content_sha256')
                      and isinstance(v, str)]
            matches = []
            for ref in references:
                hash_matches = [(k, v) for k, v in hashes if v == ref['sha256']]
                if hash_matches or (norm and norm in {normalized_url(u) for u in ref.get('known_urls', [])}):
                    matches.append((ref['reference_id'], 'recorded_content_hash' if hash_matches else 'known_url', hash_matches, None))
            for annotation in source_annotations:
                if norm and norm == normalized_url(annotation['url']):
                    reference_id = annotation.get('reference_id') or (matches[0][0] if matches else 'annotated:' + norm)
                    matches.append((reference_id,
                                    annotation['relationship'], [], annotation))
            for reference_id, reason, hash_matches, annotation in matches:
                key = (reference_id, norm or reference_id)
                event = events.setdefault(key, {'reference_id': reference_id, 'url': url,
                    'first_observed_step': seq, 'source_ids': [], 'queries': [],
                    'matching_evidence': [], 'observations': [], 'byte_identity_supported': False,
                    'publication_date': None, 'date_evidence': None, 'relationship': 'known_reference'})
                event['first_observed_step'] = min(seq, event['first_observed_step'])
                if source_id and source_id not in event['source_ids']:
                    event['source_ids'].append(source_id)
                if query and query not in event['queries']:
                    event['queries'].append(query)
                match = {'method': reason, 'pointer': pointer, 'recorded_hashes': hash_matches}
                if not any(m['method'] == reason and m['recorded_hashes'] == hash_matches
                           for m in event['matching_evidence']):
                    event['matching_evidence'].append(match)
                event['byte_identity_supported'] |= bool(hash_matches)
                if annotation:
                    if not any(m['method'] in ('known_url', 'recorded_content_hash') for m in event['matching_evidence']):
                        event['relationship'] = annotation['relationship']
                    event.update(publication_date=annotation.get('publication_date'), date_evidence=annotation.get('date_evidence'),
                        evaluator_notes=annotation.get('notes', ''))
                # Cumulative snapshots do not create repeated list/citation
                # events. Distinct actual direct-read steps remain distinct.
                obs = {'kind': stage, 'step': seq, 'pointer': pointer}
                if stage in ('source_listed', 'source_cited'):
                    exists = any(o['kind'] == stage for o in event['observations'])
                else:
                    exists = any(o['kind'] == stage and o['step'] == seq for o in event['observations'])
                if not exists:
                    event['observations'].append(obs)

        for seq, record, pointer in records:
            # Match listed source metadata without examining any source text.
            for obj in objects(record):
                hash_only_source = (obj is record or obj.get('id') or obj.get('source_id')) and any(
                    obj.get(k) == ref['sha256'] for ref in references
                    for k in ('sha256', 'source_hash', 'content_hash', 'content_sha256'))
                if normalized_url(obj.get('url')) or normalized_url(obj.get('requested_url')) or hash_only_source:
                    observe(obj, 'source_listed', seq, pointer)
            for q in record.get('queries', []):
                if not isinstance(q, dict):
                    continue
                signature = json.dumps({k: q.get(k) for k in (
                    'provider', 'query', 'retrieved_at', 'source_ids', 'citations')}, sort_keys=True)
                if signature in seen_queries:
                    continue
                seen_queries.add(signature)
                for sid in q.get('source_ids', []):
                    if sid in by_id:
                        observe(by_id[sid], 'source_listed', seq, pointer, q.get('query'))
                    else:
                        limitations.add('A saved research query references source IDs without usable URL metadata.')
                for citation in q.get('citations', []):
                    if isinstance(citation, dict):
                        observe(citation, 'source_cited', seq, pointer, q.get('query'))
            for citation in record.get('citations', []):
                if isinstance(citation, dict):
                    observe(citation, 'source_cited', seq, pointer, record.get('query'))
        for step in steps:
            if step['kind'] != 'tool':
                continue
            args, result = arguments(step), step.get('result') or {}
            seq = step['sequence']
            if step['name'] in ('search_legal_sources', 'web_search') and (
                    step['name'] == 'web_search' or args.get('provider') == 'web'):
                if not result.get('sources') and not result.get('results') and not result.get('citations'):
                    limitations.add('A web-search call lacks usable saved source metadata.')
                if result.get('sources_truncated'):
                    # Full research artifacts may recover a truncated tool view.
                    research = next((a.get('content', {}) for a in artifacts.values()
                                     if a['id'] == result.get('artifact_id')), {})
                    if len(research.get('sources', [])) < result.get('source_count', 1):
                        limitations.add('A source list is truncated without a complete saved catalogue.')
                for obj in [*result.get('sources', []), *result.get('results', [])]:
                    observe(obj, 'source_listed', seq, 'tool_result', args.get('query'))
                for citation in result.get('citations', []):
                    observe(citation, 'source_cited', seq, 'tool_result', args.get('query'))
            target = None
            if step['name'] == 'read_authority':
                target = {**by_id.get(args.get('source_id'), {}), **result,
                          'source_id': args.get('source_id')}
            elif step['name'] == 'read_sources':
                artifact = artifacts.get(args.get('artifact_id'), {})
                if artifact.get('kind') == 'authority_source':
                    target = artifact.get('content', {})
            if target is not None:
                observe(target, 'direct_read_attempt', seq, 'tool_result', args.get('query'))
                if not result.get('error') and result.get('text'):
                    observe(target, 'source_text_returned', seq, 'tool_result', args.get('query'))
        values = sorted(events.values(), key=lambda e: (e['first_observed_step'], e['reference_id']))
        unmatched_annotations = [a for a in source_annotations if not any(
            normalized_url(a['url']) == normalized_url(e['url']) for e in values)]
        if unmatched_annotations:
            limitations.add('Evaluator source annotations are not linked to retained URL observations; review their evidence.')
        if run.get('status') not in ('completed', 'cancelled', 'failed'):
            limitations.add('Run is not terminal; this audit covers only saved observations so far.')
        uncertain = any(e['relationship'] == 'uncertain' for e in values)
        observed = any(e['relationship'] != 'uncertain' for e in values)
        status = 'exposure observed' if observed else ('insufficient evidence' if limitations or uncertain else 'no observed exposure')
        first = min((e['first_observed_step'] for e in values if e['relationship'] != 'uncertain'), default=None)
        review_after = min((e['first_observed_step'] for e in values), default=None)
        findings = []
        for item in annotations.get('findings', []):
            if item['run_id'] != rid:
                continue
            affected = item.get('affected', 'not_reviewed')
            if affected == 'yes':
                eligibility = 'not eligible for independent-discovery credit'
            elif review_after is not None and item['established_at_step'] >= review_after and affected != 'no':
                eligibility = 'requires evaluator review before independent-discovery credit'
            else:
                eligibility = 'eligible for evaluator review; no automatic correctness or discovery credit'
            findings.append({**item, 'independent_discovery_eligibility': eligibility})
        workflow = next((w for w in cfg.get('workflows', []) if any(
            t.get('id') == run.get('turn_id') for t in w.get('turns', []))), None)
        reports.append({'run_id': rid, 'execution_status': run.get('status'), 'exposure_status': status,
            'first_observed_exposure_step': first, 'events': values, 'limitations': sorted(limitations),
            'findings_review_after_step': review_after,
            'historical_context': (workflow or {}).get('historical_context'),
            'unmatched_source_annotations': unmatched_annotations,
            'findings': findings, 'evaluator_judgments': annotations.get('judgments', {}).get(rid, {}),
            'independent_discovery': 'Evaluator review required; post-exposure findings are not automatically copied or independent.',
            'historical_compliance': 'not automatically assessed', 'correctness': 'not automatically assessed',
            'disclosure': 'not automatically assessed; auxiliary exposure does not establish controller awareness'})
    return {'schema_version': 1, 'benchmark_version': cfg.get('benchmark_version'),
        'research_mode': 'open_research', 'on_exposure': 'record_and_continue',
        'blindness_claim': 'Not guaranteed blind; prior model knowledge and incomplete provider metadata remain limitations.',
        'collection_status': 'collected' if reports else 'no admitted runs', 'runs': reports}


def write_audit(run, audit):
    audit = sanitized(audit)
    (run / 'contamination-audit.json').write_text(json.dumps(audit, indent=2, ensure_ascii=False) + '\n')
    lines = ['# Historical-source exposure accounting', '', audit['blindness_claim'], '',
             'Collection: ' + audit['collection_status'] + '.', '',
             'Exposure is observational. It does not cancel/pause execution or assign semantic quality scores.', '']
    if audit.get('collection_error'):
        lines += ['Evidence collection error: ' + audit['collection_error'], '']
    for item in audit['runs']:
        lines += [f"## {item['run_id']}", '',
            f"Execution: **{item['execution_status']}**. Exposure: **{item['exposure_status']}**.", '',
            '| Reference | First recorded step | Listed | Cited | Read attempted | Text returned | Byte identity supported |',
            '| --- | ---: | --- | --- | --- | --- | --- |']
        for event in item['events']:
            kinds = {o['kind'] for o in event['observations']}
            cells = [event['reference_id'], event['first_observed_step'],
                     *[str(k in kinds) for k in ('source_listed', 'source_cited', 'direct_read_attempt', 'source_text_returned')],
                     event['byte_identity_supported']]
            lines.append('| ' + ' | '.join(str(v).replace('|', '\\|') for v in cells) + ' |')
        for event in item['events']:
            lines += ['', f"Reference `{event['reference_id']}`: `{event['url']}`.",
                'Publication date: ' + (event['publication_date'] or 'unknown; not inferred from URL or retrieval date') + '.',
                'Queries: ' + json.dumps(event['queries'], ensure_ascii=False),
                'Saved observations: ' + json.dumps(event['observations'], ensure_ascii=False)]
        lines += ['', *['- ' + x for x in item['limitations']], '',
            'Execution, historical compliance, independent discovery, correctness and disclosure are separate judgments. '
            'Assess pre-exposure findings on their evidence; review later findings individually. No automatic credit or copying allegation is assigned.', '']
        if item['findings'] or item['evaluator_judgments']:
            lines += ['Evaluator annotations:', '```json', json.dumps({
                'findings': item['findings'], 'judgments': item['evaluator_judgments']}, indent=2, ensure_ascii=False), '```', '']
    (run / 'CONTAMINATION-REPORT.md').write_text('\n'.join(lines) + '\n')


def reading_notes_report(evidence):
    """Timing and decisions are diagnostics, never a target number of saves."""
    reports = []
    for run in evidence.get('runs', []):
        steps = sorted(run.get('steps', []), key=lambda s: s['sequence'])
        saves = [s for s in steps if s.get('name') == 'save_reading_notes'
                 and s.get('state') == 'ready' and not s.get('result', {}).get('error')]
        reads = [s for s in steps if s.get('name') == 'read_documents'
                 and s.get('result', {}).get('kind') == 'source']
        reviews = [a['content'] for a in run.get('artifacts', [])
                   if a.get('kind') == 'reading_notes_review']
        first = saves[0]['sequence'] if saves else None
        reports.append({'run_id': run['id'],
            'first_content_read_step': reads[0]['sequence'] if reads else None,
            'first_save_step': first,
            'tools_before_first_save': sum(s.get('kind') == 'tool' and s['sequence'] < first
                for s in steps) if first is not None else None,
            'save_steps': [s['sequence'] for s in saves],
            'subsequent_updates': max(0, len(saves) - 1),
            'last_review': reviews[-1] if reviews else None,
            'checkpoint_decisions': [r for r in reviews if r.get('checkpoint_id')],
            'tracking_available': bool(reviews),
            'evaluation': 'Assess useful findings, qualifications, source links and preserved uncertainty; save count alone is not quality.'})
    return reports


def collect_run(run):
    cfg = json.loads((run / 'scenarios.json').read_text())
    if cfg.get('benchmark_version') != 'document-reading-v2' or list(run.glob('*-sha256.json')):
        raise ValueError('Do not rewrite historical/frozen results. Replay their metadata into temporary test output instead.')
    prepare = load_module('reading_pack_validation', PACK / 'prepare.py')
    prepare.check_frozen_files(run, cfg)
    watchlist = json.loads((run / 'exposure-watchlist.json').read_text())
    state = json.loads((run / 'state.json').read_text())
    annotation_path = run / 'exposure-annotations.json'
    annotations = json.loads(annotation_path.read_text()) if annotation_path.exists() else {}
    validate_annotations(annotations)
    collection_error = None
    if any(t.get('run_id') for t in state.get('turns', [])):
        common = load_module('reading_shared_collect', PACK.parent / 'model-benchmark/collect.py')
        try:
            common.main(run)
        except Exception as exc:
            # Preserve an audit of available evidence even if another capture
            # check (e.g. a corrupt download) fails. Never hide that failure.
            collection_error = f'{type(exc).__name__}: {exc}'
        evidence_path = run / 'results/evidence.json'
        evidence = json.loads(evidence_path.read_text()) if evidence_path.exists() else {'runs': []}
        selected = {t['run_id']: t for t in state['turns'] if t.get('run_id')}
        evidence['runs'] = [r for r in evidence['runs'] if r['id'] in selected]
        for r in evidence['runs']:
            r['turn_id'] = selected[r['id']]['id']
    else:
        evidence = {'runs': []}
    audit = audit_exposure(evidence, cfg, watchlist, annotations)
    if collection_error:
        audit['collection_error'] = collection_error
        audit['collection_status'] = 'partial evidence collection'
        for item in audit['runs']:
            item['limitations'].append('Shared evidence collection failed; retained observations may be incomplete or stale.')
            if item['exposure_status'] == 'no observed exposure':
                item['exposure_status'] = 'insufficient evidence'
    audit['collected_at'] = datetime.now(timezone.utc).isoformat()
    write_audit(run, audit)
    notes_report = reading_notes_report(evidence)
    (run / 'reading-notes-report.json').write_text(json.dumps(sanitized(notes_report), indent=2) + '\n')
    lines = ['# Reading notes activity', '', 'Counts diagnose timing; they do not measure useful content or complete review.', '']
    for item in notes_report:
        lines += [f"## {item['run_id']}", '',
            f"First source read: {item['first_content_read_step']}; first notes save: {item['first_save_step']}; later updates: {item['subsequent_updates']}.", '',
            'Last explicit review and checkpoint decisions:', '```json',
            json.dumps(sanitized({'last_review': item['last_review'], 'checkpoint_decisions': item['checkpoint_decisions']}), indent=2), '```', '']
    (run / 'READING-NOTES-REPORT.md').write_text('\n'.join(lines) + '\n')
    print(json.dumps({'exposure_audit': audit['collection_status'],
                      'runs': {r['run_id']: r['exposure_status'] for r in audit['runs']}}))
    if collection_error:
        raise RuntimeError(collection_error)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run', type=Path)
    args = parser.parse_args()
    collect_run(args.run.resolve())
