#!/usr/bin/env python3
"""Collect only this frozen suite's runs, tool observations and published work."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from scripts.live_acceptance_report import decoded, sanitized, seconds


def write(path, value):
    path.write_text(json.dumps(sanitized(value), indent=2, ensure_ascii=False, default=str) + '\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run_directory', type=Path)
    args = parser.parse_args()
    run = args.run_directory.resolve()
    state = json.loads((run / 'state.json').read_text())
    config = json.loads((run / 'scenarios.json').read_text())
    documents = json.loads((run / 'documents.json').read_text())
    allowed = {Path(item['path']).name: item['sha256'] for item in documents['documents']}
    database = Path(json.loads((run / 'database.json').read_text())['database_path']).resolve()
    if not database.is_relative_to(ROOT / 'instance'):
        raise ValueError('Live suite database must be inside this repository instance directory.')
    connection = sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute('PRAGMA query_only=ON')
    connection.execute('BEGIN')
    out = run / 'evidence' / datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-%f')
    out.mkdir(parents=True)
    metrics = []
    for turn in state['turns']:
        if not turn.get('run_id'):
            continue
        project = state['projects'][turn['project']]['project_id']
        row = connection.execute('SELECT r.*,c.projectId FROM workspace_runs r JOIN chat_threads c '
                                 'ON c.id=r.chat_thread_id WHERE r.id=?', (turn['run_id'],)).fetchone()
        if row is None or row['projectId'] != project:
            raise ValueError('Selected run does not belong to the frozen suite project.')
        folder = out / turn['id']
        folder.mkdir()
        data, result = decoded(row['data_json'], {}), decoded(row['result_json'], {})
        steps = []
        for step in connection.execute('SELECT id,sequence,kind,name,state,arguments_json,result_json,'
                'created_at,updated_at FROM agent_steps WHERE run_id=? ORDER BY sequence', (row['id'],)):
            item = dict(step)
            if item['kind'] == 'tool':
                item['arguments'] = decoded(item['arguments_json'], {})
                item['result'] = decoded(item['result_json'], {})
            item.pop('arguments_json')
            item.pop('result_json')  # Do not export raw model reasoning/checkpoints.
            steps.append(item)
        kinds = ('source', 'authority_source', 'authority_research', 'analysis', 'draft',
                 'draft_review', 'research_follow_up', 'gap_plan', 'web_search')
        artifacts = []
        for artifact in connection.execute('SELECT id,step_id,kind,content_json FROM agent_artifacts '
                'WHERE run_id=? ORDER BY created_at,id', (row['id'],)):
            if artifact['kind'] in kinds:
                artifacts.append({'id': artifact['id'], 'step_id': artifact['step_id'],
                                  'kind': artifact['kind'], 'content': decoded(artifact['content_json'], {})})
        versions = []
        for version in connection.execute('SELECT v.* FROM published_draft_versions v JOIN draft_documents d '
                'ON d.id=v.document_id WHERE d.chat_thread_id=? ORDER BY v.draft_version', (row['chat_thread_id'],)):
            item = dict(version)
            item['draft'] = decoded(item.pop('draft_json'), {})
            versions.append(item)
        turns = [dict(item) for item in connection.execute('SELECT id,user_text,assistant_text,metadata_json '
                  'FROM conversation_turns WHERE run_id=?', (row['id'],))]
        preparations = [dict(item) for item in connection.execute('SELECT p.filename,p.source_hash,p.status '
            'FROM document_preparations p JOIN document_upload_groups g ON g.id=p.group_id '
            'WHERE g.project_id=? ORDER BY p.filename', (project,))]
        case = next(case for case in config['projects'] if case['id'] == turn['project'])
        spec = next(item for item in case['turns'] if item['id'] == turn['id'])
        expected_names = {Path(name).name for name in case['documents']}
        prompt = (run / spec['prompt_file']).read_text()
        integrity = {'request_matches_prompt': data['query'].strip() == prompt.strip(),
            'prompt_hash_matches': hashlib.sha256(prompt.encode()).hexdigest() == spec['prompt_sha256'],
            'uploaded_names_and_hashes_match': {item['filename'] for item in preparations} == expected_names and all(
                item['filename'] in allowed and item['source_hash'] == allowed[item['filename']]
                for item in preparations), 'uploaded_count': len(preparations)}
        usage = connection.execute('SELECT llmCallCount,totalTokens FROM workspace_usage '
                                   'WHERE chat_thread_id=?', (row['chat_thread_id'],)).fetchone()
        errors = [item for item in steps if item['kind'] == 'tool'
                  and isinstance(item.get('result'), dict) and item['result'].get('error')]
        source_failures = sum(item['result'].get('read_status') == 'source_unavailable' for item in errors)
        skipped = sum(str(item['result'].get('message', '')).startswith('Skipped after a tool error') for item in errors)
        draft = versions[-1]['draft'] if versions else {}
        from backend.util.document_drafts import draft_word_count
        from markdown_it import MarkdownIt
        tokens = MarkdownIt('commonmark').enable('table').parse(draft.get('markdown', ''))
        context_steps = {item['step_id'] for item in artifacts if item['content'].get('issue_context_refs')}
        context_steps.update(item['id'] for item in steps if isinstance(item.get('result'), dict)
                             and item['result'].get('issue_context_refs'))
        counts = Counter(item['name'] for item in steps if item['kind'] == 'tool')
        item_metrics = {'case': turn['project'], 'run_id': row['id'], 'status': row['status'],
            'wall_seconds': seconds(row['created_at'], row['updated_at']),
            'controller_decisions': sum(item['kind'] == 'model' and item['name'] == 'choose_next_action' for item in steps),
            'tool_counts': dict(counts), 'tool_errors': len(errors),
            'source_read_failures': source_failures, 'skipped_tool_calls': skipped,
            'other_tool_errors': len(errors) - source_failures - skipped,
            'reply_words': len(result.get('response', '').split()), 'output_words': draft_word_count(draft),
            'markdown_headings': sum(item.type == 'heading_open' for item in tokens),
            'markdown_tables': sum(item.type == 'table_open' for item in tokens),
            'output_newlines': draft.get('markdown', '').count('\n'),
            'issue_context_calls': len(context_steps),
            'writer_conflict_reports': sum(len(item.get('result', {}).get('context_conflicts', []))
                                           for item in steps if item['kind'] == 'tool'
                                           and item['name'] in ('create_draft', 'revise_draft')),
            'conversation_turns': len(turns), 'published_versions': len(versions),
            'agent_publications': sum(item['source'] == 'agent' for item in versions),
            'candidate_matches_published_version': bool(versions and any(
                item['kind'] == 'draft' and item['id'] == versions[-1]['candidate_id']
                and item['content'].get('draft') == draft for item in artifacts)),
            'conversation_usage': dict(usage) if usage else {}, 'input_integrity': integrity,
            'note': 'Usage includes successful conversation utility calls; elapsed includes orchestration.'}
        metrics.append(item_metrics)
        write(folder / 'metrics.json', item_metrics)
        write(folder / 'trace.json', {'policy': {k: v for k, v in data.items() if k.startswith('_')},
              'model_settings': data.get('model_settings'), 'steps': steps, 'artifacts': artifacts,
              'published_versions': versions, 'conversation_turns': turns, 'preparations': preparations})
        (folder / 'response.md').write_text(result.get('response', ''))
        (folder / 'output.md').write_text(draft.get('markdown', ''))
    connection.close()
    write(out / 'metrics.json', metrics)
    print(json.dumps({'evidence': str(out), 'metrics': metrics}))


if __name__ == '__main__':
    main()
