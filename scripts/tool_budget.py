"""Print controller tool-schema token measurements.

Run from the repository root:
    .venv/bin/python scripts/tool_budget.py
    .venv/bin/python scripts/tool_budget.py --json
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.ai import tool_budget  # noqa: E402


def markdown(value):
    general, legal = value['general'], value['legal']
    lines = [
        '# Controller tool-schema budget',
        '',
        f'General tools: {general["tool_count"]}; schema {general["schema_tokens"]:,} tokens; '
        f'{general["schema_share"]:.1%} of a representative first call.',
        f'Legal tools: {legal["tool_count"]}; schema {legal["schema_tokens"]:,} tokens; '
        f'{legal["schema_share"]:.1%} of a representative first call.',
        f'Legal overhead: {value["legal_overhead"]["tool_count"]} tools; '
        f'{value["legal_overhead"]["schema_tokens"]:,} tokens; '
        f'{value["legal_overhead"]["share_of_general"]:.1%} of the general schema.',
        f'Skill catalogue: {value["skill_catalogue_tokens"]:,} tokens.',
        '',
        '| Tool | Schema tokens |',
        '| --- | ---: |',
    ]
    for name, tokens in sorted(legal['per_tool'].items(), key=lambda item: item[1], reverse=True):
        lines.append(f'| `{name}` | {tokens:,} |')
    comparison = value['_comparison']
    lines += [
        '',
        '| Strategy | General schema | Legal schema | Changes per run |',
        '| --- | ---: | ---: | --- |',
        f'| Static superset (Option A) | {comparison["static_superset"]["general_schema_tokens"]:,} '
        f'| {comparison["static_superset"]["legal_schema_tokens"]:,} | 0 |',
        f'| Session domain packs | {comparison["session_packs"]["general_pack_tokens"]:,} '
        f'| {comparison["session_packs"]["legal_pack_tokens"]:,} | 0 |',
        f'| Activation-time | {comparison["activation_time"]["start_tokens"]:,} '
        f'| {comparison["activation_time"]["activated_legal_tokens"]:,} '
        f'| {comparison["activation_time"]["schema_changes_per_run"]} |',
    ]
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    value = tool_budget.report()
    value['_comparison'] = tool_budget.comparison()
    if args.json:
        print(json.dumps(value, indent=2, sort_keys=True))
    else:
        print(markdown(value))


if __name__ == '__main__':
    main()
