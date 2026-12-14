"""Throttled live progress for the step a worker is currently executing.

This is an ephemeral activity snapshot, not evidence and not an application
record. It is stored in ``agent_steps.summary_json`` for the running step only,
overwritten when the step completes, and read by the existing progress endpoint.
"""
import json
import os
import re
import time

from sqlalchemy import update
from sqlalchemy.orm import sessionmaker

from backend.database import db
from backend.models import AgentStep
from backend.util import workspace_service as service

ENABLED = os.getenv('WORKSPACE_LIVE_PROGRESS', '1') != '0'
FLUSH_SECONDS = float(os.getenv('WORKSPACE_LIVE_PROGRESS_SECONDS', '2.5'))
MAX_CHARS = int(os.getenv('WORKSPACE_LIVE_PROGRESS_CHARS', '2000'))
_CONTROL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')

_state = {}
_run_steps = {}


def _session():
    """Short independent session; never disturb the worker's unit of work."""
    return sessionmaker(bind=db.engine, expire_on_commit=False)()


def _step_id(session, run_id):
    cached = _run_steps.get(run_id)
    if cached:
        return cached
    found = (session.query(AgentStep.id)
             .filter(AgentStep.run_id == run_id, AgentStep.state == 'running')
             .order_by(AgentStep.sequence.desc()).first())
    if found is None:
        return None
    _run_steps[run_id] = found[0]
    return found[0]


def _entry(step_id):
    return _state.setdefault(step_id, {'kind': 'reasoning', 'buffer': '', 'text': None, 'last': 0.0})


def _write(session, run_id, step_id, entry):
    text = entry.get('text')
    if text is None:
        text = _CONTROL.sub('', entry.get('buffer') or '')
    text = text[-MAX_CHARS:]
    value = {'kind': entry.get('kind') or 'reasoning', 'text': text,
             'updated_at': service.now().isoformat()}
    affected = session.execute(
        update(AgentStep)
        .where(AgentStep.id == step_id, AgentStep.state == 'running')
        .values(summary_json=json.dumps({'live': value}))).rowcount
    session.commit()
    if not affected:
        _state.pop(step_id, None)
        _run_steps.pop(run_id, None)


def record(kind, text):
    """Append a streamed delta; flush at most once per FLUSH_SECONDS."""
    if not ENABLED or not isinstance(text, str) or not text:
        return
    context = service.current_execution()
    if not context or not context.get('id'):
        return
    run_id = context['id']
    step_id = _run_steps.get(run_id)
    if step_id is None:
        session = _session()
        try:
            step_id = _step_id(session, run_id)
        finally:
            session.close()
        if step_id is None:
            return
    entry = _entry(step_id)
    entry['kind'] = kind if kind in ('reasoning', 'output') else 'reasoning'
    entry['text'] = None
    entry['buffer'] = ((entry.get('buffer') or '') + text)[-MAX_CHARS * 2:]
    instant = time.monotonic()
    if instant - entry['last'] < FLUSH_SECONDS:
        return
    entry['last'] = instant
    session = _session()
    try:
        _write(session, run_id, step_id, entry)
    finally:
        session.close()


def activity(kind, amount, label=None):
    """Record counted activity such as structured output or tool arguments.

    The UI shows a compact counter instead of raw structured JSON. Flushing is
    throttled like ``record`` so a fast stream does not write on every delta.
    """
    if not ENABLED or not isinstance(amount, int) or amount <= 0:
        return
    context = service.current_execution()
    if not context or not context.get('id'):
        return
    run_id = context['id']
    step_id = _run_steps.get(run_id)
    if step_id is None:
        session = _session()
        try:
            step_id = _step_id(session, run_id)
        finally:
            session.close()
        if step_id is None:
            return
    entry = _entry(step_id)
    entry['kind'] = 'activity'
    entry['count'] = entry.get('count', 0) + amount
    entry['text'] = f'{label or kind} · {entry["count"]:,} chars'
    entry['buffer'] = ''
    instant = time.monotonic()
    if instant - entry['last'] < FLUSH_SECONDS:
        return
    entry['last'] = instant
    session = _session()
    try:
        _write(session, run_id, step_id, entry)
    finally:
        session.close()


def phase(text):
    """Record a short activity line such as a retry or a pending decision."""
    if not ENABLED or not isinstance(text, str) or not text:
        return
    context = service.current_execution()
    if not context or not context.get('id'):
        return
    run_id = context['id']
    session = _session()
    try:
        step_id = _step_id(session, run_id)
        if step_id is None:
            return
        entry = _entry(step_id)
        entry['kind'] = 'phase'
        entry['text'] = text[-MAX_CHARS:]
        entry['buffer'] = ''
        entry['last'] = time.monotonic()
        _write(session, run_id, step_id, entry)
    finally:
        session.close()


def finish(run_id=None):
    """Drop in-process throttle state at a step or task boundary."""
    if run_id is None:
        _state.clear()
        _run_steps.clear()
        return
    _run_steps.pop(run_id, None)
