#!/usr/bin/env python3
"""Collect read-only E1-E3 skill/domain evidence and instruction token estimates."""
import argparse
from collections import Counter
from pathlib import Path
import hashlib
import json
import os
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ['TIKTOKEN_CACHE_DIR'] = str(ROOT / 'instance/cache/tiktoken')
from backend.ai.token_budget import estimate_text_tokens as tokens
from backend.ai.skills import SKILLS
from backend.domains.legal import skills as _legal_skills
from backend.domains.legal.instructions import LEGAL_ANALYSIS_GUIDANCE, LEGAL_DOMAIN_GUIDANCE
from backend.util.document_drafts import LEGAL_DRAFT_INSTRUCTIONS


def parse(value):
    return json.loads(value) if isinstance(value, str) else value


def arguments(step):
    value = parse(step['arguments_json'])
    return parse(value['raw']) if 'raw' in value else value


def write(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('run', type=Path)
    p.add_argument('--raw', type=Path)
    args = p.parse_args()
    run = args.run.resolve()
    state = parse((run / 'state.json').read_text())
    raw = args.raw or run / '_raw/provider.jsonl'
    calls = [parse(line) for line in raw.read_text().splitlines() if line.strip()] if raw.is_file() else []
    if args.raw and not raw.is_file():
        p.error('Raw capture file does not exist: ' + str(raw))
    db = sqlite3.connect((ROOT / 'instance/zyx-agentic-llms.db').as_uri() + '?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    output = run / 'audit'
    output.mkdir(exist_ok=True)
    report = {'tokenizer': 'cl100k_base; component estimates, not provider billing',
              'limitations': ['Unchanged fixtures retain legal labels.', 'One conversation; no general reliability claim.'],
              'turns': [], 'legal_events': [], 'calls': []}
    if not raw.is_file():
        report['limitations'].append('No raw provider capture; instruction component estimates are unavailable. Calls captured counts raw records only.')
    for turn in state['turns']:
        if not turn.get('run_id'):
            continue
        row = db.execute('SELECT * FROM workspace_runs WHERE id=?', (turn['run_id'],)).fetchone()
        steps = [dict(s) for s in db.execute('SELECT * FROM agent_steps WHERE run_id=? ORDER BY sequence', (turn['run_id'],))]
        artifacts = [dict(s) for s in db.execute('SELECT * FROM agent_artifacts WHERE run_id=? ORDER BY created_at', (turn['run_id'],))]
        write(output / (turn['id'] + '-sql.json'), {'run': dict(row), 'steps': steps, 'artifacts': artifacts})
        tool_steps = [s for s in steps if s['kind'] == 'tool']
        parsed_summaries = [parse(s['summary_json']) for s in steps
                            if s['kind'] == 'model' and s.get('summary_json')]
        diagnostics = [item.get('decision_diagnostics') for item in parsed_summaries
                       if isinstance(item, dict)]
        diagnostics = [d for d in diagnostics if isinstance(d, dict)]
        info = {'turn': turn['id'], 'run_id': row['id'], 'status': row['status'],
                'tool_counts': dict(Counter(s['name'] for s in tool_steps)), 'operations': [], 'files': [],
                'decision_retries': sum(1 for d in diagnostics if d.get('retry_used')),
                'no_tool_first': sum(1 for d in diagnostics if d.get('first_had_function_call') is False)}
        for s in tool_steps:
            a = arguments(s)
            operation = {'sequence': s['sequence'], 'name': s['name'], 'state': s['state'], 'arguments': a}
            info['operations'].append(operation)
            reasons = []
            if s['name'] == 'load_skill' and any(i.startswith('legal-') for i in a.get('skill_names', [])):
                reasons.append('controller selected legal skill')
            if any(i.startswith('legal-') for i in a.get('skill_ids', [])):
                reasons.append('operation selected legal fragment')
            if a.get('domain') == 'legal':
                reasons.append('operation selected legal domain')
            if s['name'] in {'lookup_authorities', 'lookup_courtlistener_citations',
                             'search_legal_sources', 'read_authority'}:
                reasons.append('legal authority tool')
            if reasons:
                report['legal_events'].append({'turn': turn['id'], **operation, 'reasons': reasons})
        for art in artifacts:
            if art['kind'] != 'derived_file':
                continue
            data = parse(art['content_json'])
            key = data.get('storage_key')
            path = ROOT / 'instance/workspace/python' / key if key else None
            item = {'id': art['id'], 'metadata': data, 'exists': bool(path and path.is_file())}
            if item['exists']:
                item['sha256'] = hashlib.sha256(path.read_bytes()).hexdigest()
                dest = output / 'files' / turn['id'] / art['id'] / (data.get('filename') or path.name)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(path.read_bytes())
                item['copy'] = str(dest.relative_to(run))
            info['files'].append(item)
        report['turns'].append(info)
        # Publication timestamps precede the final session-brief call. The
        # browser's terminal observation includes that call without borrowing
        # work from the next turn, which the runner submits afterward.
        start = row['created_at']
        end = turn.get('finished_at', row['updated_at']).replace('T', ' ').replace('Z', '').replace('+00:00', '')
        for index, call in enumerate(calls):
            at = call.get('at', '').replace('T', ' ').replace('+00:00', '')
            if not (start <= at <= end):
                continue
            req = call.get('request') or {}
            inp = req.get('input') or []
            if not isinstance(inp, list):
                inp = []
            tools = req.get('tools') or []
            controller = any(t.get('name') == 'load_skill' for t in tools)
            systems = [m.get('content', '') for m in inp if m.get('role') in {'system', 'developer'}]
            system = '\n'.join(v for v in systems if isinstance(v, str))
            item = {'turn': turn['id'], 'raw_index': index, 'at': call['at'],
                    'role': 'controller' if controller else ((req.get('text') or {}).get('format') or {}).get('name', 'internal'),
                    'system_instruction_tokens': tokens(system), 'tool_schema_tokens': tokens(tools),
                    'skill_catalogue_tokens': sum(tokens(t.get('description', '')) for t in tools if t.get('name') == 'load_skill'),
                    'legal_banner_tokens': tokens(LEGAL_DOMAIN_GUIDANCE) if LEGAL_DOMAIN_GUIDANCE in system else 0,
                    'legal_addenda': [], 'skill_fragments': [], 'procedure_occurrences': [],
                    'usage': (call.get('response') or {}).get('usage', {}), 'duration_ms': call.get('duration_ms')}
            for name, text in [('legal-analysis', LEGAL_ANALYSIS_GUIDANCE), ('legal-drafting', LEGAL_DRAFT_INSTRUCTIONS)]:
                if text and text in system:
                    item['legal_addenda'].append({'name': name, 'tokens': tokens(text)})
            for skill in SKILLS.values():
                for section in ('analysis', 'drafting'):
                    text = getattr(skill, section)
                    if text and text in system:
                        item['skill_fragments'].append({'id': skill.id, 'section': section, 'tokens': tokens(text)})
            # Count actual load outputs or rehydrated pins, not incidental mentions in source/history.
            for message in inp:
                text = None
                if message.get('type') == 'function_call_output':
                    try:
                        value = parse(message.get('output', '{}'))
                        for loaded in value.get('loaded', []) if isinstance(value, dict) else []:
                            if loaded.get('id') in SKILLS:
                                item['procedure_occurrences'].append({'id': loaded['id'], 'tokens': tokens(loaded.get('content', '')), 'kind': 'tool_output'})
                    except (ValueError, TypeError):
                        pass
                elif isinstance(message.get('content'), str) and '<active_skill_procedure' in message['content']:
                    text = message['content']
                if text:
                    for skill in SKILLS.values():
                        if skill.controller and skill.controller in text:
                            item['procedure_occurrences'].append({'id': skill.id, 'tokens': tokens(skill.controller), 'kind': 'rehydrated'})
            item['base_system_tokens'] = tokens(system.replace(LEGAL_DOMAIN_GUIDANCE, '') if controller else system)
            if not controller:
                base = system
                for text in (LEGAL_ANALYSIS_GUIDANCE, LEGAL_DRAFT_INSTRUCTIONS):
                    base = base.replace(text, '')
                for skill in SKILLS.values():
                    for section in ('analysis', 'drafting'):
                        text = getattr(skill, section)
                        if text:
                            base = base.replace(text, '')
                item['base_system_tokens'] = tokens(base)
            if item['legal_addenda'] or item['role'] == 'PleadingFormatResult':
                report['legal_events'].append({'turn': turn['id'], 'raw_index': index, 'role': item['role'], 'legal_addenda': item['legal_addenda']})
            report['calls'].append(item)
    db.close()
    report['decision_retries'] = sum(t['decision_retries'] for t in report['turns'])
    report['no_tool_first'] = sum(t['no_tool_first'] for t in report['turns'])
    write(output / 'audit.json', report)
    lines = ['# Excel E1–E3 skill and instruction audit', '',
             f"Legal events found: **{len(report['legal_events'])}**.", '',
             'Unchanged input files retain legal labels. Visible legal banner/catalogue is distinct from loaded procedure.', '',
             '| Turn | Status | Calls captured | Loaded skills | Operation domains |',
             '| --- | --- | ---: | --- | --- |']
    for t in report['turns']:
        skills = [i for o in t['operations'] if o['name'] == 'load_skill' for i in o['arguments'].get('skill_names', [])]
        domains = [o['arguments']['domain'] for o in t['operations'] if 'domain' in o['arguments']]
        lines.append(f"| {t['turn']} | {t['status']} | {sum(c['turn'] == t['turn'] for c in report['calls'])} | {', '.join(skills) or 'none'} | {', '.join(domains) or 'none'} |")
    if not raw.is_file():
        lines += ['', 'No raw provider capture. Instruction component estimates are unavailable; calls captured counts raw records only.', '']
        (output / 'README.md').write_text('\n'.join(lines))
        print(json.dumps({'turns': len(report['turns']), 'calls': 0,
            'legal_events': len(report['legal_events']), 'decision_retries': report['decision_retries'],
            'no_tool_first': report['no_tool_first'], 'audit': str(output)}))
        return
    lines += ['', '## Instruction estimates', '',
              'cl100k_base component counts; catalogue is included in schema. Components are not additive provider billing counts.', '',
              '| Turn | Controller calls | Base system × calls | Schemas × calls | Catalogue × calls | Legal banner × calls | Skill procedure × occurrences | Analysis/writer system |',
              '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for t in report['turns']:
        cs = [c for c in report['calls'] if c['turn'] == t['turn'] and c['role'] == 'controller']
        internal = [c for c in report['calls'] if c['turn'] == t['turn'] and c['role'] in {'MarkdownDraftResult', 'MarkdownRevisionResult', 'internal'}]
        lines.append('| ' + ' | '.join(map(str, [t['turn'], len(cs), sum(c['base_system_tokens'] for c in cs), sum(c['tool_schema_tokens'] for c in cs), sum(c['skill_catalogue_tokens'] for c in cs), sum(c['legal_banner_tokens'] for c in cs), sum(p['tokens'] for c in cs for p in c['procedure_occurrences']), sum(c['system_instruction_tokens'] for c in internal)])) + ' |')
    lines += ['', 'Full arguments, raw-call indexes, fragment detections, file copies/hashes and per-call estimates: [audit.json](audit.json).', '']
    (output / 'README.md').write_text('\n'.join(lines))
    print(json.dumps({'turns': len(report['turns']), 'calls': len(report['calls']),
        'legal_events': len(report['legal_events']), 'decision_retries': report['decision_retries'],
        'no_tool_first': report['no_tool_first'], 'audit': str(output)}))


if __name__ == '__main__':
    main()
