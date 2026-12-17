#!/usr/bin/env python3
"""Offline diagnostic replay of retained Sullivan records, not the original model response."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from backend.domains.legal.authority_mentions import matches, resolve_mention, ResolutionError
from backend.domains.legal.authority_research import _iter_lookup_windows
from backend.util.source_fragments import recover_fragments, iter_candidates


def reconstruct(items, text, blocks):
    windows = list(_iter_lookup_windows(text, blocks))
    results = []
    for item in items:
        location = item['source_location']
        w = next((w for w in windows if w['core_start'] == location['start'] and w['core_end'] == location['end']), None)
        outcome = {'review_item_id': item['review_item_id'], 'reported_citation': item['citation'],
                   'reconstructed_locator': True}
        if w is None:
            results.append({**outcome, 'status': 'unavailable_window'})
            continue
        candidates = [c for c in matches(text, item['citation'], w['start'], w['end'])
                      if w['core_start'] <= c['start'] < w['core_end']]
        if len(candidates) != 1:
            if candidates:
                results.append({**outcome, 'status': 'ambiguous', 'candidate_count': len(candidates)})
            else:
                # The original failed locator is unavailable. Search the core as
                # a reconstructed scope, never as a guessed model occurrence.
                recovery = recover_fragments(text, item['citation'], w,
                    {'start': w['core_start'], 'end': w['core_end']}, blocks=blocks)
                if recovery['candidate_count']:
                    first = next(iter_candidates(recovery))
                    example = {**first, 'fragments': [{**span, 'text': text[span['start']:span['end']]}
                                                      for span in first['fragments']]}
                    if first['interruption']:
                        gap = first['interruption']
                        example['interruption'] = {**gap, 'text': text[gap['start']:gap['end']]}
                    results.append({**outcome,
                        'status': 'interruption_candidates' if recovery['paired_count'] else 'leading_fragment_candidates',
                        'candidate_count': recovery['candidate_count'], 'paired_count': recovery['paired_count'],
                        'leading_only_count': recovery['leading_only_count'], 'example': example,
                        'contiguous_match': False, 'occurrence_index_applied': False, 'header_classification': 'not_performed'})
                else:
                    results.append({**outcome, 'status': 'no_match', 'candidate_count': 0})
            continue
        candidate = candidates[0]
        unit = next(u for u in w['units'] if u['start'] <= candidate['start'] < u['end'])
        mention = {'citation_as_written': item['citation'], 'case_name': item.get('case_name'),
                   'unit_id': unit['id'], 'occurrence_index': 1, 'proposition': item.get('proposition')}
        try:
            found = resolve_mention(mention, text, w)
            results.append({**outcome, 'status': 'resolved', 'method': found['matching_method'],
                'start': found['start'], 'end': found['end'], 'canonical_wording': found['citation_as_written'],
                'case_name_status': found['case_name_validation']['status']})
        except ResolutionError as exc:
            results.append({**outcome, 'status': exc.reason})
    return results


def replay(run, database):
    path = run / 'results/evidence.json'
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    evidence = json.loads(path.read_text())
    selected = next((r, s) for r in evidence['runs'] for s in r['steps']
                    if s.get('name') in {'lookup_authorities', 'lookup_courtlistener_citations'} and s.get('result', {}).get('review_items')
                    and s['result'].get('coverage', {}).get('failed_chunks'))
    recorded_run, step = selected
    items = [i for i in step['result']['review_items'] if i.get('location_uncertain') and i.get('context')]
    artifact_id = items[0]['source_location']['prepared_artifact_id']
    connection = sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)
    try:
        connection.execute('PRAGMA query_only=ON')
        row = connection.execute('''SELECT a.manifest_json,u.content FROM document_prepared_artifacts a
            JOIN document_preparations p ON p.id=a.document_id JOIN uploaded_files u ON u.id=p.uploaded_file_id
            WHERE a.id=?''', (artifact_id,)).fetchone()
    finally:
        connection.close()
    if row is None:
        raise ValueError('Original prepared source is unavailable; do not reconstruct it from a different version.')
    manifest, text = json.loads(row[0]), row[1]
    if hashlib.sha256(text.encode()).hexdigest() != manifest['parsed_hash']:
        raise ValueError('Canonical text no longer matches the accepted preparation.')
    results = reconstruct(items, text, manifest['blocks'])
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    return {'run_id': recorded_run['id'], 'step': step['sequence'], 'evidence_sha256': before,
        'prepared_artifact_id': artifact_id, 'canonical_hash_verified': True,
        'original_failure_records': len(step['result']['coverage']['failed_chunks']),
        'retained_unlocated_records_with_context': len(items),
        'outcomes': dict(Counter(r['status'] for r in results)),
        'resolved_methods': dict(Counter(r['method'] for r in results if r['status'] == 'resolved')),
        'limitations': ['Original model unit IDs and occurrence indexes were not retained for failed mentions.',
            'Locators are reconstructed only for unique matches; ambiguous occurrences are not selected.',
            'This measures resolvability of retained records, not proven recovery of every original failure.',
            'Fragment candidates remain unconfirmed; intervening text is neither classified nor omitted.',
            'Historical records contain no structured quotation extraction; quotation quality requires separate evaluation.'],
        'results': results}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run', type=Path)
    parser.add_argument('--database', type=Path, default=ROOT / 'instance/zyx-agentic-llms.db')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    run, output = args.run.resolve(), args.output.resolve()
    if output.is_relative_to(run):
        parser.error('Write diagnostic output outside the historical run.')
    result = replay(run, args.database)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + '\n')
    print(json.dumps({k: v for k, v in result.items() if k != 'results'}, indent=2))
