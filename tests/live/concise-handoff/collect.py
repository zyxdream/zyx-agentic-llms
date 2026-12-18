#!/usr/bin/env python3
"""Read-only collection of one explicitly selected completed fresh-audit run."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from scripts.live_acceptance_report import collect, decoded, sanitized


def write(path, value):
    path.write_text(json.dumps(sanitized(value), indent=2, ensure_ascii=False, default=str) + '\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--project-id', required=True, type=int)
    parser.add_argument('--database', type=Path, default=ROOT / 'instance/workspace-primary.db')
    parser.add_argument('--output-run', required=True, type=Path)
    args = parser.parse_args()
    c = sqlite3.connect(args.database.resolve().as_uri() + '?mode=ro', uri=True)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA query_only=ON'); c.execute('BEGIN')
    row = c.execute('SELECT r.*,t.projectId,t.public_id FROM workspace_runs r JOIN chat_threads t ON t.id=r.chat_thread_id WHERE r.id=?', (args.run_id,)).fetchone()
    if row is None or row['projectId'] != args.project_id:
        parser.error('The exact selected run does not belong to the selected project.')
    if row['status'] != 'completed':
        print(json.dumps({'run_id': args.run_id, 'status': row['status'], 'collected': False}))
        return
    folder = args.output_run.resolve() / 'evidence' / datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-%f')
    folder.mkdir(parents=True)
    collect(args.database, [args.project_id], [args.run_id], folder)
    data, result = decoded(row['data_json'], {}), decoded(row['result_json'], {})
    turns = [dict(r) for r in c.execute('SELECT id,run_id,position,user_text,assistant_text,metadata_json,created_at FROM conversation_turns WHERE run_id=?', (args.run_id,))]
    for turn in turns:
        turn['metadata'] = decoded(turn.pop('metadata_json'), {})
    versions = [dict(r) for r in c.execute('SELECT v.*,d.chat_thread_id FROM published_draft_versions v JOIN draft_documents d ON d.id=v.document_id WHERE d.chat_thread_id=? ORDER BY v.draft_version', (row['chat_thread_id'],))]
    for version in versions:
        version['draft'] = decoded(version.pop('draft_json'), {})
    decisions = []
    for step in c.execute("SELECT sequence,result_json,summary_json FROM agent_steps WHERE run_id=? AND kind='model' ORDER BY sequence", (args.run_id,)):
        record, summary = decoded(step['result_json'], {}), decoded(step['summary_json'], {})
        calls = [{k: v for k, v in item.items() if k in ('type', 'name', 'call_id', 'arguments')}
                 for item in record.get('output', []) if item.get('type') == 'function_call']
        decisions.append({'sequence': step['sequence'], 'tool_calls': calls,
                          'decision_diagnostics': summary.get('decision_diagnostics') if isinstance(summary, dict) else None})
    preparations = [dict(r) for r in c.execute('SELECT p.id,p.filename,p.status,p.source_hash,p.artifact_id,p.file_size,p.uploaded_file_id FROM document_preparations p JOIN document_upload_groups g ON g.id=p.group_id WHERE g.project_id=? ORDER BY p.filename', (args.project_id,))]
    chat_runs = c.execute('SELECT COUNT(*) FROM workspace_runs WHERE chat_thread_id=?', (row['chat_thread_id'],)).fetchone()[0]
    c.close()
    write(folder / 'policy.json', {k: v for k, v in data.items() if k.startswith('_')})
    write(folder / 'turns.json', turns); write(folder / 'published-versions.json', versions)
    write(folder / 'model-decisions.json', decisions); write(folder / 'source-preparations.json', preparations)
    evidence = json.loads((folder / f'{args.run_id}.json').read_text())
    metadata = turns[0]['metadata'] if len(turns) == 1 else {}
    candidate_id = (metadata.get('research_application') or result.get('research_application') or {}).get('candidate_id')
    selected = [v for v in versions if v.get('candidate_id') == candidate_id]
    if not selected and len(versions) == 1:
        selected = versions
    if len(selected) != 1:
        raise ValueError('Cannot identify exactly one selected immutable published version.')
    version, draft = selected[0], selected[0]['draft']
    candidate = next((a for a in evidence['artifacts'] if a['id'] == version['candidate_id']), None)
    response = result.get('response', '')
    (folder / 'response.md').write_text(response)
    (folder / 'output.md').write_text(draft.get('markdown', ''))
    write(folder / 'output.json', draft)
    from backend.util.document_drafts import draft_word_count
    from backend.util.completion_presentation import duplicate_large_tables
    from backend.util.workspace_service import fingerprint
    complete_steps = [s for s in evidence['steps'] if s['name'] == 'complete_task']
    errors = [s for s in evidence['steps'] if s['kind'] == 'tool' and isinstance(s.get('result'), dict) and s['result'].get('error')]
    complete_args = complete_steps[-1].get('arguments', {}) if complete_steps else {}
    if isinstance(complete_args.get('raw'), str):
        complete_args = json.loads(complete_args['raw'])
    raw = complete_args.get('response', '')
    from backend.workspace.state import finalize_llm_response_for_display
    cleaned, _, _ = finalize_llm_response_for_display(raw, {}, None, verify_citations=False)
    saved_presentation = metadata.get('research_application') or result.get('research_application')
    q_latest = {}
    for artifact in evidence['artifacts']:
        if artifact['kind'] == 'research_follow_up':
            q = artifact['content']; old = q_latest.get(q['question_id'])
            if old is None or old['revision'] < q['revision']:
                q_latest[q['question_id']] = q
    usage_log = []
    for line in (ROOT / 'instance/dev/agent.log').read_text(errors='replace').splitlines():
        m = re.search(r'Recorded Workspace LLM usage: draft_id=(\d+) category=(\w+) model=([^ ]+) total_tokens=(\d+)', line)
        if m and int(m[1]) == row['chat_thread_id']:
            usage_log.append({'chat_thread_id': int(m[1]), 'category': m[2], 'model': m[3], 'total_tokens': int(m[4])})
    write(folder / 'actual-model-usage.json', usage_log)
    metrics = {
        'run_id': args.run_id, 'project_id': args.project_id, 'chat_thread_id': row['chat_thread_id'],
        'conversation_public_id': row['public_id'], 'database_read_only': True, 'status': row['status'],
        'wall_seconds': evidence['wall_seconds'], 'reply_words': len(response.split()),
        'output_rendered_words': draft_word_count(draft), 'tool_counts': evidence['tool_counts'],
        'controller_decisions': len(decisions), 'tool_error_count': len(errors),
        'completion_validation_rejections': sum(s['name'] == 'complete_task' for s in errors),
        'explicit_run_retries': row['attempts'], 'comparison_calls': 0,
        'presentation_policy': data.get('_handoff_presentation'),
        'research_registry_enabled': bool(data.get('_research_follow_up')),
        'research_question_count': len(q_latest), 'research_application': saved_presentation,
        'one_conversation_turn': len(turns) == 1, 'conversation_run_count': chat_runs,
        'published_candidate_id': version['candidate_id'], 'published_version_id': version['id'],
        'published_draft_version': version['draft_version'], 'published_version_count': len(versions),
        'agent_publication_count': sum(v['source'] == 'agent' for v in versions),
        'candidate_equals_immutable_published_version': bool(candidate and candidate['content']['draft'] == draft),
        'published_response_equals_controller_cleaned_response': response == cleaned,
        'published_response_digest_matches': bool(saved_presentation and saved_presentation.get('published_response_digest') == fingerprint(response)),
        'duplicate_large_tables': duplicate_large_tables(response, draft.get('markdown', '')),
        'source_preparation_count': len(preparations), 'all_sources_ready': all(p['status'] == 'ready' for p in preparations),
        'saved_source_artifacts': sum(a['kind'] == 'source' for a in evidence['artifacts']),
        'models_from_usage_log': dict(Counter(u['model'] for u in usage_log)),
        'successful_model_responses_from_usage_log': len(usage_log),
        'tokens_from_usage_log': sum(u['total_tokens'] for u in usage_log),
        'reviewer_material_in_uploaded_names': any('reviewer' in p['filename'].lower() for p in preparations),
    }
    write(folder / 'metrics.json', metrics)
    write(folder / 'input-integrity.json', {
        'actual_request': evidence['request']['query'],
        'assignment_matches_frozen_A1': evidence['request']['query'].strip() == (args.output_run / 'prompts/A1.txt').read_text().strip(),
        'source_preparations': preparations,
        'source_files': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted((ROOT / 'tests/live/concise-handoff/inputs').glob('*'))},
        'no_model_calls_from_collection': True,
    })
    print(json.dumps({'output': str(folder), 'run_id': args.run_id, 'status': row['status'],
                      'reply_words': metrics['reply_words'], 'output_words': metrics['output_rendered_words']}))


if __name__ == '__main__':
    main()
