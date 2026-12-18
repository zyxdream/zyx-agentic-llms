#!/usr/bin/env python3
"""Isolated production reviewer replay against read-only, saved synthetic work.

--prepare makes no provider call. --run requires the exact approved first-input
hash. A harness-selected correction may follow once; this is not a controller,
worker, publication or external-research test. No application SQL is changed.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

CASES = {'general': 'wf_a3fc1872-10ed-4c80-8d9c-a9255cbaeddb',
         'legal': 'wf_894eaf56-13f5-46e8-98f1-8858d431a311'}
FOCUS = ('Review the exact saved assessment against the original assignment and supplied original texts. '
         'Distinguish supported conclusions, defects and consequential missing proof. '
         'Do not change the draft or add outside research. This is an isolated reviewer-stage check.')


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2)


def digest(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def write(path, value):
    path.write_text(encoded(value) + '\n')


def replay(args):
    from backend.app import create_app
    from backend.ai import agent_tools, base
    from backend.database import db
    from backend.models import AgentArtifact, AgentStep, WorkspaceRun
    from backend.util import draft_review

    database = ROOT / 'instance/workspace-primary.db'
    app = create_app({'TESTING': True,
        'SQLALCHEMY_DATABASE_URI': f'sqlite:///file:{database}?mode=ro&uri=true',
        'WORKSPACE_STORAGE_DIR': str(ROOT / 'instance/workspace-primary'),
        'DOCUMENT_PREPARATION_SOURCE_DIR': str(ROOT / 'instance/workspace-primary/sources')})
    case_dir = args.output.resolve() / args.case
    case_dir.mkdir(parents=True, exist_ok=True)
    live = bool(args.run)
    result_dir = case_dir / datetime.now(timezone.utc).strftime('run-%Y%m%d-%H%M%S-%f') if live else case_dir
    result_dir.mkdir(exist_ok=True)
    original_parse, original_attempts = base.chat_completion_parse, draft_review._attempts
    history, requests = [], []
    with app.app_context(), db.session.no_autoflush:
        db.session.execute(db.text('PRAGMA query_only=ON'))
        row = db.session.get(WorkspaceRun, CASES[args.case])
        if row is None or row.status != 'completed':
            raise ValueError('The selected original synthetic run is not completed.')
        data = json.loads(row.data_json)
        if len(data['document_snapshot']['files']) != 2:
            raise ValueError('Expected exactly the two authorized synthetic original files.')
        sequence = db.session.query(db.func.max(AgentStep.sequence)).filter_by(run_id=row.id).scalar() + 1
        step = SimpleNamespace(id='isolated-review-' + str(uuid.uuid4()), sequence=sequence)
        ops = agent_tools.Operations(row, step, None)
        head = ops.context['working_candidate_id']
        candidate = db.session.get(AgentArtifact, head)
        if candidate is None or candidate.run_id != row.id:
            raise ValueError('The exact saved candidate is unavailable.')
        request = agent_tools.arguments('analyze_material', {'mode': 'saved_draft_review',
            'target_ids': ['working_draft'], 'material_ids': [], 'domain': args.case, 'instructions': FOCUS})

        def save(kind, value, **kwargs):
            if not live:
                raise AssertionError('Preparation cannot create an accepted review.')
            identifier = 'local-' + str(uuid.uuid4())
            write(result_dir / 'accepted-review.json', {'id': identifier, 'kind': kind, 'content': value})
            return identifier

        def parse(prompt, schema, **kwargs):
            payload = {'prompt': prompt, 'system_prompt': kwargs['sys_prompt'],
                'model': kwargs['model'], 'reasoning_effort': kwargs['reasoning_effort'],
                'response_schema': schema.model_json_schema()}
            if not requests:
                input_hash = digest(payload)
                if live:
                    frozen = json.loads((case_dir / 'prepared-model-input.json').read_text())
                    if input_hash != args.authorized_input_sha256 or digest(frozen) != input_hash:
                        raise RuntimeError('The current review input differs from the explicitly approved input.')
                else:
                    write(case_dir / 'prepared-model-input.json', payload)
            requests.append(payload)
            if live:
                write(result_dir / f'request-{len(requests)}.json', payload)
                return original_parse(prompt, schema, **kwargs)
            return None

        def attempts(current_ops, state_key):
            return original_attempts(current_ops, state_key) + [
                item for item in history if item['review_state_key'] == state_key]

        ops.save = save  # Local result sink; the application database stays query-only.
        started = time.monotonic()
        results = []
        with patch.object(base, 'chat_completion_parse', parse), patch.object(draft_review, '_attempts', attempts):
            for number in range(1, 3 if live else 2):
                result = draft_review.analyze(ops, request)
                if not live:
                    break
                write(result_dir / f'result-{number}.json', result)
                results.append(result)
                if not result.get('error') or not result.get('retryable'):
                    break
                for receipt in result.get('diagnostics', {}).get('attempts', []):
                    history.append({**receipt, 'step_id': step.id})
                step.id = 'isolated-review-' + str(uuid.uuid4())
        if not requests:
            raise RuntimeError('No review request was prepared; inspect the original saved state.')
        if live:
            receipts = [receipt for result in results for receipt in result.get('diagnostics', {}).get('attempts', [])]
            providers = [p for receipt in receipts for p in receipt.get('provider', {}).get('provider_attempts', [])]
            summary = {'case': args.case, 'test_kind': 'isolated reviewer replay, not controller or publication replay',
                'database_read_only': True, 'published': False, 'procedure_version': draft_review.PROCEDURE_VERSION,
                'model': requests[0]['model'], 'effort': requests[0]['reasoning_effort'],
                'review_invocations': len(requests), 'provider_attempts': len(providers),
                'elapsed_seconds': round(time.monotonic() - started, 3),
                'accepted_by_review_validators': not results[-1].get('error'),
                'finding_count': len(results[-1].get('findings', [])),
                'tokens_observed': sum(p.get('usage', {}).get('total_tokens', 0) for p in providers),
                'result_codes': [r.get('code', 'accepted') for r in results],
                'approved_input_sha256': args.authorized_input_sha256}
            write(result_dir / 'summary.json', summary)
        else:
            summary = {'case': args.case, 'original_run_id': row.id, 'candidate_id': head,
                'candidate_digest': digest(json.loads(candidate.content_json)['draft']),
                'input_sha256': digest(requests[0]), 'provider_calls': 0, 'database_read_only': True,
                'input': str(case_dir / 'prepared-model-input.json')}
            write(case_dir / 'manifest.json', summary)
        db.session.rollback()
    print(json.dumps(summary, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('case', choices=CASES)
    parser.add_argument('--output', type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--prepare', action='store_true')
    mode.add_argument('--run', action='store_true')
    parser.add_argument('--authorized-input-sha256')
    args = parser.parse_args()
    if args.run and not args.authorized_input_sha256:
        parser.error('--run requires the explicitly authorized prepared input SHA256')
    replay(args)
