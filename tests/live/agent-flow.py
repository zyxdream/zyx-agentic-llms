#!/usr/bin/env python3
"""Live end-to-end agent loop for one catalog model, without Celery or Redis.

Example:
    ZYX_LIVE_AGENT_FLOW=1 .venv/bin/python tests/live/agent-flow.py \
        --model subq-savant --query "List the documents you can see, then finish."

The script creates an independent SQLite database under instance/, submits a
real WorkspaceRun, and advances the saved steps in-process exactly as the worker
does. Provider calls are real. Publication, tools, leases and compaction are the
application's normal code paths. Only Celery delivery and the optional brief
maintenance task are stubbed, because they need Redis and are unrelated to
model transport.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / '.env', override=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--model', default='subq-savant')
    parser.add_argument('--query', default='List the documents you can see, then finish with a one-line answer.')
    parser.add_argument('--max-steps', type=int, default=12)
    parser.add_argument('--database', default='instance/zyx-agentic-llms-provider-check.db')
    parser.add_argument('--keep', action='store_true')
    parser.add_argument('--debug-errors', action='store_true')
    args = parser.parse_args()
    if not args.live or os.environ.get('ZYX_LIVE_AGENT_FLOW') != '1':
        raise SystemExit('Live agent flow requires --live and ZYX_LIVE_AGENT_FLOW=1.')

    import logging
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(name)s %(message)s')

    database = (ROOT / args.database).resolve()
    if database.exists():
        database.unlink()
    os.environ['ENVIRONMENT'] = 'dev-monica'
    os.environ['ZYX_E2E'] = '0'
    os.environ['ZYX_DATABASE_URL'] = f'sqlite:///{database}'
    os.environ.setdefault('ZYX_FLASK_SECRET_KEY', 'provider-check-only-secret')
    os.environ['WORKSPACE_LIVE_PROGRESS'] = '0'

    from backend.app import create_app
    from backend.database import db
    from backend.models import ChatThread, ConversationTurn, Project, User, WorkspaceRun, WorkspaceUsage
    from backend.util import document_preparation as preparation
    from backend.util import workspace_service as service
    from backend.util import workspace_store
    from backend.workspace import state as workspace_state
    from backend import agent_tasks

    app = create_app()
    results = {}
    try:
        with app.app_context():
            db.create_all()
            db.session.add(User(email='provider-check@example.invalid', password_hash=None))
            db.session.commit()
            user = User.query.one()
            db.session.add(Project(name='Provider check', userId=user.id))
            db.session.commit()
            project = Project.query.one()
            chat = ChatThread(display_name='Provider check', projectId=project.id)
            db.session.add(chat)
            db.session.commit()
            workspace_store.initialize(chat.id, workspace_state.create_empty_state())
            snapshot = preparation.build_snapshot(user.id, chat.public_id, {})
            row = service.submit(user.id, {
                'conversation_id': chat.public_id, 'chat_thread_id': chat.public_id,
                'query': args.query, 'model_selection': args.model,
                'document_snapshot': snapshot,
            })
            db.session.commit()
            selection = json.loads(row.data_json)['model_selection']

            # Celery delivery and background brief maintenance need Redis; the
            # saved step loop itself runs here unchanged.
            agent_tasks.dispatch = lambda *a, **kw: None
            workspace_state._enqueue_brief_update = lambda *a, **kw: None
            if args.debug_errors:
                from backend.ai import base as ai_base
                original_stream = ai_base._stream_response

                def debug_stream(request_kwargs, **kwargs):
                    try:
                        return original_stream(request_kwargs, **kwargs)
                    except Exception as error:  # noqa: BLE001 - live diagnostics
                        body = getattr(error, 'body', None)
                        print('REQUEST_KEYS', sorted(request_kwargs))
                        print('INPUT_ITEM_TYPES', [item.get('type') or item.get('role')
                                                   for item in request_kwargs.get('input', [])])
                        print('PROVIDER_ERROR', getattr(error, 'status_code', ''), body)
                        raise

                ai_base._stream_response = debug_stream

            for _ in range(args.max_steps):
                db.session.expire_all()
                current = db.session.get(WorkspaceRun, row.id)
                if current.status != 'running':
                    break
                task_id = current.expected_task_id
                agent_tasks.advance.push_request(id=task_id)
                try:
                    outcome = agent_tasks.advance.run(row.id)
                finally:
                    agent_tasks.advance.pop_request()
                print('advance', outcome)
                time.sleep(0.2)

            db.session.expire_all()
            run = db.session.get(WorkspaceRun, row.id)
            steps = agent_tasks.steps(run).all()
            steps = [{'sequence': step.sequence, 'kind': step.kind, 'name': step.name,
                      'state': step.state, 'summary': json.loads(step.summary_json or '{}')}
                     for step in steps]
            turn = ConversationTurn.query.filter_by(run_id=run.id).first()
            usage = WorkspaceUsage.query.filter_by(chat_thread_id=chat.id).first()
            results = {
                'model': selection,
                'status': run.status,
                'error': run.error_message,
                'steps': steps,
                'response': (json.loads(run.result_json or '{}').get('response') or '')[:400],
                'published_turn': bool(turn),
                'llm_calls': getattr(usage, 'llmCallCount', None),
                'tokens': getattr(usage, 'totalTokens', None),
            }
    finally:
        if not args.keep and database.exists():
            database.unlink()

    print(json.dumps(results, indent=2, sort_keys=True))
    ok = results.get('status') == 'completed' and results.get('published_turn')
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
