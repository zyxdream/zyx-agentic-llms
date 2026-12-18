#!/usr/bin/env python3
"""Frozen completed-work presentation and writer checks; never automatic live calls."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
HISTORICAL = ROOT / 'artifacts/gap-plan-live-20261217-204546-workspace-openai-sol-20261217-204641'
EVIDENCE = HISTORICAL / 'evidence/20261218-034800-846771'
ORIGINALS = ROOT / 'artifacts/gap-plan-live-20261217-204546/agent-inputs'
CASES = {
    'filing': ('wf_5435fa3c-3e81-4311-9c36-e060101cbb18', '045e183d-38c0-4c2f-9740-00a0a21a3cb9'),
    'umi': ('wf_8e21bce2-9f50-4c1e-8946-f75c933f7745', '79f76d4f-e9f1-40c5-8836-e79d860bc765'),
}
MODEL, EFFORT = 'gpt-6.1-sol', 'medium'


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def current_questions(evidence):
    current = {}
    for artifact in evidence['artifacts']:
        if artifact['kind'] != 'research_follow_up':
            continue
        question = artifact['content']
        old = current.get(question['question_id'])
        if old is None or question['revision'] > old['revision']:
            current[question['question_id']] = question
    questions = sorted(current.values(), key=lambda q: (q['opened_at'], q['question_id']))
    assert all(q['status'] in ('answered', 'unresolved', 'superseded') for q in questions)
    return [q for q in questions if q['status'] != 'superseded']


def freeze_case(name, directory):
    run_id, candidate_id = CASES[name]
    path = EVIDENCE / f'{run_id}.json'
    evidence = json.loads(path.read_text())
    selected = next(a for a in evidence['artifacts'] if a['id'] == candidate_id)
    draft = selected['content']['draft']
    reviews = [a for a in evidence['artifacts'] if a['kind'] == 'draft_review'
               and a['content']['candidate_id'] == candidate_id]
    assert reviews, f'{name}: selected immutable draft lacks saved review'
    review = reviews[-1]
    original_markdown = (HISTORICAL / 'final-outputs' / f'{name}-draft.md').read_text()
    assert draft['markdown'].strip() in original_markdown, 'Draft export differs from immutable artifact'
    questions = current_questions(evidence)
    completed = {
        'test_kind': 'presentation-stage completed-work replay, not independent issue discovery or exact historical prompt replay',
        'original_assignment': evidence['request']['query'],
        'selected_candidate_id': candidate_id,
        'saved_output': draft,
        'recorded_research_outcomes': questions,
        'accepted_review': {'artifact_id': review['id'], 'candidate_id': candidate_id,
                            'text': review['content']['text'], 'delivery': review['content']['delivery']},
        'available_output_action': 'The normal chat Output action opens this exact selected candidate.',
    }
    # Historical published reply is measured separately; it is never included in model input.
    historical_reply = evidence['result']['response']
    encoded = json.dumps(completed, ensure_ascii=False)
    assert historical_reply not in encoded
    case_dir = directory / name
    case_dir.mkdir()
    dump(case_dir / 'completed-work-input.json', completed)
    (case_dir / 'baseline-reply.md').write_text(historical_reply)
    (case_dir / 'baseline-draft.md').write_text(original_markdown)
    dump(case_dir / 'baseline.json', {
        'historical_run_id': run_id, 'historical_candidate_id': candidate_id,
        'historical_reply_words': len(historical_reply.split()),
        'historical_reply_sha256': hashlib.sha256(historical_reply.encode()).hexdigest(),
        'historical_draft_sha256': hashlib.sha256(draft['markdown'].encode()).hexdigest(),
        'evidence_path': str(path.relative_to(ROOT)), 'evidence_sha256': digest(path),
        'historical_reply_in_model_input': False, 'reviewer_rubric_in_model_input': False,
    })
    return evidence, selected, review, completed


def writer_input(evidence, selected, review):
    by_id = {a['id']: a for a in evidence['artifacts']}
    materials = [{'artifact_id': ident, 'kind': by_id[ident]['kind'], 'content': by_id[ident]['content']}
                 for ident in selected['content']['material_ids']]
    originals = []
    for path in sorted((ORIGINALS / 'filing').glob('*.txt')):
        originals.append({'filename': path.name, 'sha256': digest(path), 'text': path.read_text()})
    notes = [a for a in evidence['artifacts'] if a['kind'] == 'reading_notes'][-1:]
    return {
        'assignment': evidence['request']['query'],
        'instructions': ('Prepare the requested concise counsel-facing assessment using the completed verified analysis '
                         'and saved sources supplied here. This is a writer-stage presentation check: no new research '
                         'is available. Preserve substantive findings, consequential qualifications and specific source '
                         'locations. Follow the original assignment and normal assessment conventions.'),
        'conversation': {'stage': 'Completed investigation; one normal writer call with current writing instructions.',
                         'recorded_research_outcomes': current_questions(evidence),
                         'reading_notes': [a['content'] for a in notes],
                         'verified_saved_review': review['content']},
        'materials': [*materials, {'kind': 'original_uploaded_records', 'files': originals}],
        'target': None, 'answers': [], 'model': MODEL, 'reasoning_effort': EFFORT,
        'domain': 'legal', 'skill_fragments': '', 'presentation_version': 1,
    }


def fresh_app(directory):
    from flask import Flask
    from backend.database import db
    from backend import models  # Register every table before creating this isolated database.
    app = Flask('concise_handoff_replay')
    app.config.update(SQLALCHEMY_DATABASE_URI='sqlite:///' + str(directory / 'replay.sqlite'),
                      SQLALCHEMY_TRACK_MODIFICATIONS=False, TESTING=True)
    db.init_app(app)
    with app.app_context():
        db.create_all()
    return app


def fixture(completed, case_name):
    from backend.database import db
    from backend.models import User, Project, ChatThread, WorkspaceRun, AgentStep, AgentArtifact
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    user = User(email=f'concise-{case_name}-{uuid.uuid4()}@example.invalid')
    db.session.add(user); db.session.flush()
    project = Project(name=f'Isolated completed-work {case_name}', userId=user.id)
    db.session.add(project); db.session.flush()
    chat = ChatThread(display_name=f'{case_name} handoff replay', projectId=project.id)
    db.session.add(chat); db.session.flush()
    run = WorkspaceRun(id='replay_' + str(uuid.uuid4()), user_id=user.id, chat_thread_id=chat.id,
        status='running', data_json=json.dumps({'query': completed['original_assignment'],
        '_research_follow_up': True, '_handoff_presentation': {'version': 1},
        'document_snapshot': {'files': []}}), payload_json='{}', draft_hash='isolated',
        created_at=now, updated_at=now, last_progress_at=now, deadline=now + timedelta(hours=1))
    db.session.add(run); db.session.flush()
    step = AgentStep(run_id=run.id, sequence=0, kind='tool', name='import_completed_work_fixture',
        state='ready', arguments_json='{}', result_json='{}', created_at=now, updated_at=now)
    db.session.add(step); db.session.flush()
    for question in completed['recorded_research_outcomes']:
        db.session.add(AgentArtifact(run_id=run.id, step_id=step.id, kind='research_follow_up',
            content_json=json.dumps(question), created_at=now))
    db.session.commit()
    return run, chat


def usage(chat_id):
    from backend.models import WorkspaceUsage
    row = WorkspaceUsage.query.filter_by(chat_thread_id=chat_id).first()
    return {'successful_model_calls': row.llmCallCount if row else 0,
            'total_tokens': row.totalTokens if row else 0}


def present(completed, case_dir, row, chat):
    from backend.ai import agent_tools
    from backend.ai.providers import current_provider
    from backend.agent_tasks import SYSTEM, FINAL_RESPONSE_GUIDANCE, CONCISE_HANDOFF_GUIDANCE
    from backend.util import completion_presentation
    from backend.util.task_analytics import task_llm_usage_scope
    from backend.workspace.state import finalize_llm_response_for_display
    tools = [t for t in agent_tools.definitions(row, legal=False) if t['name'] == 'complete_task']
    messages = [{'role': 'system', 'content': SYSTEM + FINAL_RESPONSE_GUIDANCE + CONCISE_HANDOFF_GUIDANCE},
        {'role': 'user', 'content': ('All research, drafting and saved-draft review are already complete in this '
        'frozen completed-work fixture. Perform only the finalization stage with complete_task. Do not describe '
        'these imported records as new research. Publish the exact selected candidate and use its actual saved '
        'review identifier. The original assignment and completed work follow:\n' + json.dumps(completed, ensure_ascii=False))}]
    manifest = {'model': MODEL, 'reasoning_effort': EFFORT, 'messages': messages, 'tools': tools,
        'excluded': ['historical final reply', 'reviewer rubric'], 'max_validation_attempts': 3}
    dump(case_dir / 'controller-request-input.json', manifest)
    provider = current_provider()
    attempts, start = [], time.monotonic()
    for attempt in range(1, 4):
        decision = provider.decide(model=MODEL, effort=EFFORT, tools=tools,
            prepare_input=lambda _request: messages, capture_completion_prompt=True)
        dump(case_dir / f'controller-request-{attempt}.json', decision.completion_prompt)
        calls = decision.tool_calls
        assert len(calls) == 1 and calls[0]['name'] == 'complete_task'
        call = calls[0]
        raw = json.loads(call['arguments'])
        record = {'attempt': attempt, 'tool_call': call,
                  'decision_diagnostics': decision.checkpoint['decision_diagnostics']}
        try:
            args = agent_tools.arguments('complete_task', raw)
            assert args.candidate_id in ('working_draft', completed['selected_candidate_id']), 'Unselected candidate'
            assert args.draft_review_id == completed['accepted_review']['artifact_id'], 'Wrong saved review ID'
            cleaned, _, _ = finalize_llm_response_for_display(args.response, {}, None, verify_citations=False)
            metadata = completion_presentation.prepare(row, args, cleaned, completed['selected_candidate_id'], completed['saved_output'])
            record.update(accepted=True, metadata=metadata)
            attempts.append(record)
            (case_dir / 'reply.md').write_text(cleaned)
            dump(case_dir / 'attempts.json', attempts)
            return {'status': 'accepted', 'reply_words': len(cleaned.split()),
                    'validation_recoveries': attempt - 1, 'elapsed_seconds': round(time.monotonic()-start, 2),
                    'selected_draft_unchanged': True, **usage(chat.id)}
        except (ValueError, AssertionError) as exc:
            details = getattr(exc, 'details', {'message': str(exc)})
            record.update(accepted=False, validation_error=details)
            attempts.append(record); dump(case_dir / 'attempts.json', attempts)
            # Keep the real tool-result recovery path. Every attempt is saved; no fabricated final answer.
            messages.extend(decision.checkpoint['output'])
            messages.append({'type': 'function_call_output', 'call_id': call['call_id'],
                             'output': json.dumps({'error': str(exc), **details}, ensure_ascii=False)})
    return {'status': 'validation_failed', 'validation_recoveries': 2,
            'elapsed_seconds': round(time.monotonic()-start, 2), **usage(chat.id)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', help='Send authorized real-model requests; also requires ZYX_LIVE_HANDOFF=1')
    parser.add_argument('--stage', choices=['all', 'presentation', 'writer'], default='all')
    args = parser.parse_args()
    if args.live and os.environ.get('ZYX_LIVE_HANDOFF') != '1':
        parser.error('--live also requires ZYX_LIVE_HANDOFF=1')
    directory = ROOT / 'artifacts' / ('concise-handoff-replays-' + datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:6])
    directory.mkdir(parents=True)
    cases = {name: freeze_case(name, directory) for name in CASES}
    writer = writer_input(cases['filing'][0], cases['filing'][1], cases['filing'][2])
    dump(directory / 'filing' / 'writer-input.json', writer)
    manifest = {'created_at': datetime.now(timezone.utc).isoformat(), 'live': args.live, 'stage': args.stage,
        'model': MODEL, 'effort': EFFORT, 'paid_calls_authorized_by_flag': args.live,
        'historical_sources_read_only': True, 'primary_database_accessed': False,
        'test_scope': 'presentation and writing only; no independent legal-discovery or product-comparison claims',
        'implementation_sources': {str(p.relative_to(ROOT)): digest(p) for p in [
            ROOT / 'backend/agent_tasks.py', ROOT / 'backend/ai/agent_tools.py',
            ROOT / 'backend/util/document_drafts.py', ROOT / 'backend/util/completion_presentation.py']},
        'input_files': {str(p.relative_to(directory)): digest(p) for p in sorted(directory.glob('*/*')) if p.is_file()}}
    dump(directory / 'manifest.json', manifest)
    print('Prepared', directory.relative_to(ROOT), flush=True)
    if not args.live:
        print('No provider calls. Use --live with the explicit environment flag after implementation checks pass.')
        return
    from dotenv import load_dotenv
    load_dotenv(ROOT / '.env', override=False)
    app = fresh_app(directory)
    results = {}
    with app.app_context():
        from backend.util.task_analytics import task_llm_usage_scope
        if args.stage in ('all', 'presentation'):
            for name, (_, _, _, completed) in cases.items():
                row, chat = fixture(completed, name)
                try:
                    with task_llm_usage_scope(chat.id, 'chat'):
                        results[name] = present(completed, directory / name, row, chat)
                except Exception as exc:
                    results[name] = {'status': 'provider_or_harness_failed', 'error_type': type(exc).__name__,
                                     'error': str(exc)[:1000], **usage(chat.id)}
                dump(directory / 'results.json', results)
                print(name, json.dumps(results[name]), flush=True)
        if args.stage in ('all', 'writer'):
            from backend.ai import base
            from backend.util.document_drafts import write_document, draft_word_count
            _, chat = fixture(cases['filing'][3], 'filing-writer')
            start = time.monotonic()
            original_parse = base.chat_completion_parse
            def record_writer_request(prompt, schema, **options):
                dump(directory / 'filing' / 'writer-request-input.json', {
                    'prompt': prompt, 'schema': schema.model_json_schema(), 'options': options})
                return original_parse(prompt, schema, **options)
            try:
                base.chat_completion_parse = record_writer_request
                with task_llm_usage_scope(chat.id, 'chat'):
                    draft = write_document(**writer)
                result = draft.model_dump(mode='json')
                dump(directory / 'filing' / 'writer-result.json', result)
                (directory / 'filing' / 'writer-draft.md').write_text(result['markdown'])
                canonical_draft = {'format_version': 2, 'source_format': 'markdown', **result}
                results['filing_writer'] = {'status': 'generated', 'words': draft_word_count(canonical_draft),
                    'elapsed_seconds': round(time.monotonic()-start, 2), **usage(chat.id)}
            except Exception as exc:
                results['filing_writer'] = {'status': 'provider_or_harness_failed', 'error_type': type(exc).__name__,
                    'error': str(exc)[:1000], 'elapsed_seconds': round(time.monotonic()-start, 2), **usage(chat.id)}
            finally:
                base.chat_completion_parse = original_parse
            dump(directory / 'results.json', results)
            print('filing_writer', json.dumps(results['filing_writer']), flush=True)
    # Re-check immutable inputs after all stages. This also protects the historical evidence and draft copies.
    manifest['input_hashes_unchanged'] = all(digest(directory / p) == sha for p, sha in manifest['input_files'].items())
    manifest['historical_evidence_hashes_unchanged'] = all(
        digest(EVIDENCE / f'{CASES[name][0]}.json') == json.loads((directory / name / 'baseline.json').read_text())['evidence_sha256']
        for name in CASES)
    manifest['model_request_files'] = {str(p.relative_to(directory)): digest(p)
        for p in sorted(directory.glob('*/*request*.json'))}
    dump(directory / 'manifest.json', manifest)


if __name__ == '__main__':
    main()
