"""Collect a prompt-layout benchmark run into comparable CSV and Markdown."""
import argparse
import csv
import json
import statistics
from datetime import datetime
from pathlib import Path


def load_raw(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def parse_time(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None


def usage(entry):
    value = (entry.get('response') or {}).get('usage') or {}
    details = value.get('input_tokens_details') or {}
    return {'input_tokens': value.get('input_tokens') or 0,
            'output_tokens': value.get('output_tokens') or 0,
            'cached_tokens': details.get('cached_tokens') or 0,
            'cache_write_tokens': details.get('cache_write_tokens') or 0,
            'total_tokens': value.get('total_tokens') or 0}


def call_kind(entry):
    request = entry.get('request') or {}
    names = {tool.get('name') for tool in request.get('tools') or [] if isinstance(tool, dict)}
    return 'controller' if request.get('tool_choice') == 'required' and 'list_documents' in names else 'internal'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--run', required=True, help='Suite run directory')
    parser.add_argument('--raw', required=True, help='Proxy JSONL capture')
    parser.add_argument('--out', required=True, help='Output directory')
    args = parser.parse_args()
    run = Path(args.run)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    state = json.loads((run / 'state.json').read_text())
    raw = load_raw(args.raw)
    windows = []
    for turn in state.get('turns', []):
        start = parse_time(turn.get('admitted_at'))
        end = parse_time(turn.get('captured_at')) or parse_time(turn.get('failed_at'))
        if start is not None:
            windows.append((turn, start, end or start + 3600))
    calls = []
    for entry in raw:
        at = parse_time(entry.get('at'))
        selected = None
        for turn, start, end in windows:
            if at is not None and start <= at <= end:
                selected = turn
                break
        if selected is None and windows:
            selected = min(windows, key=lambda item: abs((at or 0) - item[1]))[0]
        turn_id = selected.get('id') if selected else 'unassigned'
        arm = selected.get('project') if selected else 'unassigned'
        rep = selected.get('conversation') if selected else 'unassigned'
        calls.append({'arm': arm, 'rep': rep, 'turn': turn_id,
                      'call_kind': call_kind(entry),
                      'schema': ((entry.get('request') or {}).get('text') or {}).get('format', {}).get('name', ''),
                      'model': (entry.get('request') or {}).get('model'),
                      'status': entry.get('status'), 'at': entry.get('at'),
                      'duration_ms': entry.get('duration_ms') or 0,
                      **usage(entry)})
    fields = ['arm', 'rep', 'turn', 'call_kind', 'schema', 'model', 'status', 'at',
              'duration_ms', 'input_tokens', 'output_tokens', 'cached_tokens',
              'cache_write_tokens', 'total_tokens']
    with (out / 'calls.csv').open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(calls)

    turns = []
    for turn in state.get('turns', []):
        selected = [row for row in calls if row['turn'] == turn.get('id')]
        input_tokens = sum(row['input_tokens'] for row in selected)
        cached = sum(row['cached_tokens'] for row in selected)
        durations = [row['duration_ms'] for row in selected]
        start = parse_time(turn.get('admitted_at'))
        end = parse_time(turn.get('captured_at')) or parse_time(turn.get('failed_at'))
        result = turn.get('run') or {}
        turns.append({
            'arm': turn.get('project'), 'rep': turn.get('conversation'), 'turn': turn.get('id'),
            'status': turn.get('status'), 'calls': len(selected),
            'controller_calls': sum(row['call_kind'] == 'controller' for row in selected),
            'internal_calls': sum(row['call_kind'] == 'internal' for row in selected),
            'input_tokens': input_tokens,
            'output_tokens': sum(row['output_tokens'] for row in selected),
            'cached_tokens': cached,
            'cache_write_tokens': sum(row['cache_write_tokens'] for row in selected),
            'cache_ratio': round(cached / input_tokens, 3) if input_tokens else None,
            'sum_call_ms': sum(durations),
            'median_call_ms': round(statistics.median(durations)) if durations else None,
            'wall_seconds': round(end - start, 1) if start and end else None,
            'tool_calls': sum((result.get('tool_counts') or {}).values()),
            'tool_errors': len(result.get('tool_errors') or []),
            'response_chars': (turn.get('response') or {}).get('characters') or 0,
        })
    with (out / 'turns.csv').open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(turns[0]) if turns else ['arm'])
        writer.writeheader()
        writer.writerows(turns)

    arms = []
    for arm in sorted({turn.get('project') for turn in state.get('turns', [])}):
        selected = [row for row in turns if row['arm'] == arm]
        input_tokens = sum(row['input_tokens'] for row in selected)
        cached = sum(row['cached_tokens'] for row in selected)
        durations = [row['median_call_ms'] for row in selected if row['median_call_ms'] is not None]
        arms.append({
            'arm': arm, 'turns': len(selected), 'calls': sum(row['calls'] for row in selected),
            'input_tokens': input_tokens,
            'output_tokens': sum(row['output_tokens'] for row in selected),
            'cached_tokens': cached,
            'cache_write_tokens': sum(row['cache_write_tokens'] for row in selected),
            'cache_ratio': round(cached / input_tokens, 3) if input_tokens else None,
            'sum_call_ms': sum(row['sum_call_ms'] for row in selected),
            'wall_seconds': round(sum(row['wall_seconds'] or 0 for row in selected), 1),
            'tool_calls': sum(row['tool_calls'] for row in selected),
            'tool_errors': sum(row['tool_errors'] for row in selected),
        })
    with (out / 'arms.csv').open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(arms[0]) if arms else ['arm'])
        writer.writeheader()
        writer.writerows(arms)
    quality = []
    for turn in state.get('turns', []):
        response = ((turn.get('run') or {}).get('result') or {}).get('response') or ''
        lower = response.lower()
        checks = []
        if turn.get('id', '').endswith('E1'):
            checks = [('formula_review', 'formula' in lower),
                      ('payment_review', 'payment' in lower)]
        elif turn.get('id', '').endswith('E2'):
            outputs = ((turn.get('run') or {}).get('result') or {}).get('output_files') or []
            checks = [('two_outputs', len(outputs) >= 2),
                      ('revised_total', '385,657.29' in response),
                      ('variance', '157,426.17' in response)]
        elif turn.get('id', '').endswith('E3'):
            checks = [('revised_total', '385,657.29' in response),
                      ('variance', '157,426.17' in response),
                      ('prior_workbook', any(term in lower for term in ('prior revised', 'previously delivered', 'prior csv', 'revised workbook'))),
                      ('unchanged', any(term in lower for term in ('unchanged', 'not changed', 'neither')))]
        quality.append({'arm': turn.get('project'), 'rep': turn.get('conversation'), 'turn': turn.get('id'),
                        'checks_passed': sum(ok for _, ok in checks), 'checks_total': len(checks),
                        'details': json.dumps({name: ok for name, ok in checks})})
    with (out / 'quality.csv').open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=['arm', 'rep', 'turn', 'checks_passed', 'checks_total', 'details'])
        writer.writeheader()
        writer.writerows(quality)

    lines = ['# Prompt-layout benchmark report', '',
             f'Run: `{run}`', f'Raw capture: `{args.raw}`', '',
             '## Arms', '',
             '| Arm | Turns | Calls | Input tokens | Output tokens | Cached tokens | Cache ratio | Provider time | Wall time | Tool calls | Tool errors |',
             '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for row in arms:
        lines.append(f"| {row['arm']} | {row['turns']} | {row['calls']} | {row['input_tokens']} | "
                     f"{row['output_tokens']} | {row['cached_tokens']} | {row['cache_ratio']} | "
                     f"{row['sum_call_ms']} ms | {row['wall_seconds']} s | {row['tool_calls']} | {row['tool_errors']} |")
    lines += ['', '## Per-turn results', '',
              '| Arm | Rep | Turn | Calls | Input | Output | Cached | Cache ratio | Provider time | Wall time | Tool calls | Tool errors |',
              '| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for row in turns:
        lines.append(f"| {row['arm']} | {row['rep']} | {row['turn']} | {row['calls']} | {row['input_tokens']} | "
                     f"{row['output_tokens']} | {row['cached_tokens']} | {row['cache_ratio']} | "
                     f"{row['sum_call_ms']} ms | {row['wall_seconds']} s | {row['tool_calls']} | {row['tool_errors']} |")
    lines += ['', '## Quality checks', '',
              '| Arm | Rep | Turn | Passed | Total | Details |',
              '| --- | --- | --- | ---: | ---: | --- |']
    for row in quality:
        lines.append(f"| {row['arm']} | {row['rep']} | {row['turn']} | {row['checks_passed']} | "
                     f"{row['checks_total']} | `{row['details']}` |")
    lines += ['', '## Notes', '',
              '- Compare medians across repetitions, not a single run.',
              '- Report cache cold/warm state separately.',
              '- Cost requires provider price rates; use `calls.csv` token categories.',
              '- Reviewer checks remain separate from transport metrics.']
    (out / 'README.md').write_text('\n'.join(lines) + '\n')
    print(json.dumps({'arms': arms, 'turns': len(turns), 'calls': len(calls)}, indent=2))


if __name__ == '__main__':
    main()
