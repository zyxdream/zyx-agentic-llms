#!/usr/bin/env python3
"""Explicit live provider smoke checks outside pytest and the offline guard.

Example:
    ZYX_LIVE_PROVIDER_SMOKE=1 .venv/bin/python tests/live/provider-smoke.py \
        --providers subq-savant,subq-snap

This script sends real requests to paid/free external providers. It is never
imported by the offline suite and never runs without --live plus the explicit
environment flag. It prints only pass/fail summaries, provider error codes and
token counts; it never prints API keys or full response bodies.

Checks per text provider (Responses API):
    text        plain text output
    structured  text.format JSON Schema parsed into a Pydantic model
    tools       one function tool with tool_choice="required"
    replay      function_call + function_call_output continuation
    streaming   response.completed terminal event

Checks for SubQ Snap (Decisions API):
    decisions   noul, choice and score questions against /v1/systemone
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402 - load the ignored root .env first

load_dotenv(ROOT / '.env', override=False)

PROVIDERS = {
    'openai': {
        'api_key_env': 'OPENAI_API_KEY',
        'base_url': None,
        'model': 'gpt-6.1-sol',
        'kind': 'responses',
    },
    'deepseek': {
        'api_key_env': 'DEEPSEEK_API_KEY',
        'base_url': 'https://api.deepseek.com',
        'model': 'deepseek-flash',
        'kind': 'responses',
    },
    'subq-savant': {
        'api_key_env': 'ZYX_SUBQ_KEY',
        'base_url': 'https://api.subq.ai/v1',
        'model': 'subq-savant-1.4',
        'kind': 'responses',
    },
    'subq-snap': {
        'api_key_env': 'ZYX_SUBQ_KEY',
        'base_url': 'https://api.subq.ai/v1',
        'model': 'subq-snap-1.3',
        'kind': 'decisions',
    },
}

TOOL = {
    'type': 'function',
    'name': 'record_choice',
    'description': 'Record the requested colour.',
    'parameters': {
        'type': 'object',
        'properties': {'colour': {'type': 'string', 'description': 'A colour name.'}},
        'required': ['colour'],
        'additionalProperties': False,
    },
    'strict': True,
}


class Findings:
    """One provider's check results."""

    def __init__(self, name):
        self.name = name
        self.results = {}

    def record(self, check, ok, detail=''):
        self.results[check] = {'ok': bool(ok), 'detail': detail}
        state = 'PASS' if ok else 'FAIL'
        print(f'  {state:4} {check}: {detail}'.rstrip())

    @property
    def ok(self):
        return all(item['ok'] for item in self.results.values())


def client_for(spec):
    from openai import OpenAI
    key = os.environ.get(spec['api_key_env'])
    if not key:
        raise SystemExit(f'{spec["api_key_env"]} is not set; cannot run live smoke checks.')
    options = {'api_key': key, 'max_retries': 0,
               'default_headers': {'Accept-Encoding': 'gzip, deflate'}}
    if spec['base_url']:
        options['base_url'] = spec['base_url']
    return OpenAI(**options)


def text_check(client, model):
    response = client.responses.create(
        model=model,
        input='Reply with exactly the word READY and nothing else.',
    )
    value = (response.output_text or '').strip()
    return bool(value), value.splitlines()[0][:60] if value else 'empty output'


def structured_check(client, model):
    from pydantic import BaseModel, ConfigDict

    class Answer(BaseModel):
        model_config = ConfigDict(extra='forbid')
        colour: str
        count: int

    response = client.responses.parse(
        model=model,
        input='The answer is teal and there are three of them. Return the colour and the count.',
        text_format=Answer,
    )
    parsed = response.output_parsed
    ok = bool(parsed) and isinstance(parsed.colour, str) and isinstance(parsed.count, int)
    return ok, f'colour={getattr(parsed, "colour", None)!r} count={getattr(parsed, "count", None)!r}'


def tools_check(client, model, *, streaming=False):
    call = None
    if streaming:
        with client.responses.stream(
            model=model,
            input='Call record_choice with the colour blue. Do not answer in text.',
            tools=[TOOL],
            tool_choice='required',
            parallel_tool_calls=False,
        ) as stream:
            terminal = None
            for event in stream:
                if getattr(event, 'type', '') in (
                        'response.completed', 'response.failed', 'response.incomplete'):
                    terminal = event.type
            response = stream.get_final_response()
        detail_prefix = f'terminal={terminal} '
    else:
        response = client.responses.create(
            model=model,
            input='Call record_choice with the colour blue. Do not answer in text.',
            tools=[TOOL],
            tool_choice='required',
            parallel_tool_calls=False,
        )
        detail_prefix = ''
    calls = [item for item in (response.output or [])
             if getattr(item, 'type', None) == 'function_call']
    if calls:
        call = calls[0]
    detail = (f'{detail_prefix}calls={len(calls)} '
              f'name={getattr(call, "name", None)} args={getattr(call, "arguments", None)}')
    return call is not None, detail, response, call


def replay_check(client, model, call):
    """Send the call plus its saved output back, exactly as agent_context replays."""
    arguments = call.arguments
    item = {'type': 'function_call', 'call_id': call.call_id,
            'name': call.name, 'arguments': arguments}
    response = client.responses.create(
        model=model,
        input=[
            {'role': 'user', 'content': 'Call record_choice with the colour blue.'},
            item,
            {'type': 'function_call_output', 'call_id': call.call_id,
             'output': json.dumps({'recorded': True, 'colour': 'blue'})},
        ],
        tools=[TOOL],
    )
    text = (response.output_text or '').strip()
    return bool(text), text.splitlines()[0][:60] if text else 'no final text'


def run_responses_provider(name, spec):
    findings = Findings(name)
    client = client_for(spec)
    model = spec['model']
    print(f'\n{name} ({model})')
    for label, call in (
        ('text', lambda: text_check(client, model)),
        ('structured', lambda: structured_check(client, model)),
    ):
        try:
            ok, detail = call()
            findings.record(label, ok, detail)
        except Exception as exc:  # noqa: BLE001 - report provider failures
            findings.record(label, False, f'{type(exc).__name__}: {str(exc)[:300]}')
    call = None
    try:
        ok, detail, _response, call = tools_check(client, model)
        findings.record('tools', ok, detail)
    except Exception as exc:  # noqa: BLE001
        findings.record('tools', False, f'{type(exc).__name__}: {str(exc)[:300]}')
    if call is not None:
        try:
            ok, detail = replay_check(client, model, call)
            findings.record('replay', ok, detail)
        except Exception as exc:  # noqa: BLE001
            findings.record('replay', False, f'{type(exc).__name__}: {str(exc)[:300]}')
    else:
        findings.record('replay', False, 'no function_call from the tools check')
    try:
        ok, detail, _response, _call = tools_check(client, model, streaming=True)
        findings.record('streaming', ok, detail)
    except Exception as exc:  # noqa: BLE001
        findings.record('streaming', False, f'{type(exc).__name__}: {str(exc)[:300]}')
    return findings


def run_decisions_provider(name, spec):
    """Probe SubQ Snap's typed Decisions endpoint; no text generation."""
    import httpx

    findings = Findings(name)
    key = os.environ.get(spec['api_key_env'])
    if not key:
        raise SystemExit(f'{spec["api_key_env"]} is not set; cannot run live smoke checks.')
    body = {
        'model': spec['model'],
        'state': 'The service agreement is signed and the invoice is paid in full.',
        'questions': {
            'executed': {
                'type': 'noul',
                'instructions': 'Is the agreement signed?',
                'criteria': {'true': 'The agreement is signed.', 'false': 'It is not signed.'},
            },
            'status': {
                'type': 'choice',
                'instructions': 'What is the invoice status?',
                'criteria': {
                    'paid': 'Paid in full.',
                    'unpaid': 'Still owed.',
                },
            },
            'confidence': {
                'type': 'score',
                'instructions': 'How confident is the statement that the invoice is paid?',
                'criteria': [
                    'Not established.',
                    'Possible.',
                    'Clearly stated.',
                ],
            },
        },
    }
    print(f'\n{name} ({spec["model"]})')
    try:
        response = httpx.post(
            f'{spec["base_url"]}/systemone',
            headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'},
            json=body,
            timeout=60,
        )
        payload = response.json()
        if response.status_code != 200:
            detail = json.dumps(payload.get('detail', payload))[:300]
            findings.record('decisions', False, f'http {response.status_code}: {detail}')
            return findings
        answers = payload.get('answers') or {}
        ok = (answers.get('executed', {}).get('type') == 'noul'
              and answers.get('status', {}).get('type') == 'choice'
              and answers.get('confidence', {}).get('type') == 'score')
        detail = ('executed=' + str(answers.get('executed', {}).get('noul'))
                  + ' status=' + str(answers.get('status', {}).get('choice'))
                  + ' confidence=' + str(answers.get('confidence', {}).get('score'))
                  + ' usage=' + str(payload.get('usage')))
        findings.record('decisions', ok, detail)
    except Exception as exc:  # noqa: BLE001
        findings.record('decisions', False, f'{type(exc).__name__}: {str(exc)[:300]}')
    return findings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true',
                        help='Required acknowledgement that real provider calls will run.')
    parser.add_argument('--providers', default='subq-savant,subq-snap',
                        help='Comma-separated providers: ' + ','.join(PROVIDERS))
    parser.add_argument('--json-out', default='',
                        help='Optional path for a machine-readable result summary.')
    args = parser.parse_args()
    if not args.live or os.environ.get('ZYX_LIVE_PROVIDER_SMOKE') != '1':
        raise SystemExit('Live smoke checks require --live and ZYX_LIVE_PROVIDER_SMOKE=1.')
    names = [value.strip() for value in args.providers.split(',') if value.strip()]
    unknown = [name for name in names if name not in PROVIDERS]
    if unknown:
        raise SystemExit('Unknown providers: ' + ', '.join(unknown))
    results = {}
    for name in names:
        spec = PROVIDERS[name]
        try:
            findings = (run_decisions_provider(name, spec)
                        if spec['kind'] == 'decisions'
                        else run_responses_provider(name, spec))
        except Exception:  # noqa: BLE001 - setup failures are reported, not raised
            traceback.print_exc(limit=2)
            continue
        results[name] = {'model': spec['model'], 'ok': findings.ok,
                         'checks': findings.results}
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(results, indent=2, sort_keys=True))
    print('\nSummary')
    for name, result in results.items():
        failed = [check for check, value in result['checks'].items() if not value['ok']]
        print(f'  {name:14} {result["model"]:20} '
              + ('PASS' if result['ok'] else 'FAIL ' + ','.join(failed)))
    return 0 if all(result['ok'] for result in results.values()) else 1


if __name__ == '__main__':
    raise SystemExit(main())
