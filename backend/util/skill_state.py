"""Run-scoped active skill state and compaction rehydration.

A task is one agent run: the run ID plus the assignment query. Clarification
answers refine the same task. A payload whose assignment no longer matches the
stored task key is treated as a different task, so its loaded skills are
suspended until the controller loads them again.

Only skill IDs, titles and load sequences live in ``agent_context``. Procedure
text stays in the registry and is re-injected only after its original
``load_skill`` tool result has been compacted out of the controller input.
"""
import hashlib
import json

from backend.models import AgentStep
from backend.util import workspace_service as service

CONTEXT_KEY = 'active_skills'


def _assignment(row):
    try:
        return json.loads(row.data_json).get('query') or ''
    except (TypeError, ValueError, AttributeError):
        return ''


def task_key(row):
    return hashlib.sha256(service.encode([row.id, _assignment(row)]).encode()).hexdigest()


def _empty(row):
    return {'task_key': task_key(row), 'skills': {}}


def _context(row):
    try:
        return json.loads(row.payload_json or '{}').get('agent_context') or {}
    except (TypeError, ValueError):
        return {}


def _reconstruct(row):
    """Backfill active skills from ready load_skill steps for older payloads."""
    skills = {}
    steps = (AgentStep.query.filter_by(
        run_id=row.id, kind='tool', name='load_skill', state='ready')
        .order_by(AgentStep.sequence).all())
    for step in steps:
        try:
            result = json.loads(step.result_json or '{}')
            if result.get('error'):
                continue
            value = json.loads(step.arguments_json or '{}')
            value = json.loads(value['raw']) if isinstance(value, dict) and 'raw' in value else value
            names = value.get('skill_names') or []
        except (TypeError, ValueError, AttributeError):
            continue
        for name in names:
            if isinstance(name, str) and name and name not in skills:
                skills[name] = {'loaded_sequence': step.sequence, 'title': ''}
    return {'task_key': task_key(row), 'skills': skills}


def _state(row):
    value = _context(row).get(CONTEXT_KEY)
    if value is None:
        return _reconstruct(row)
    if not isinstance(value, dict) or value.get('task_key') != task_key(row):
        return _empty(row)
    skills = value.get('skills')
    if not isinstance(skills, dict):
        return _empty(row)
    kept = {}
    for name, entry in skills.items():
        if (isinstance(name, str) and name and isinstance(entry, dict)
                and isinstance(entry.get('loaded_sequence'), int)):
            kept[name] = entry
    return {'task_key': value['task_key'], 'skills': kept}


def active(row):
    return _state(row)['skills']


def activate(row, loaded, sequence):
    """Record newly loaded skills in the saved payload without committing."""
    state = _state(row)
    for item in loaded:
        name = item.get('id') if isinstance(item, dict) else None
        if not isinstance(name, str) or not name:
            continue
        entry = state['skills'].get(name) or {}
        state['skills'][name] = {
            'loaded_sequence': sequence,
            'title': (item.get('title') or entry.get('title') or '')}
    payload = json.loads(row.payload_json or '{}')
    payload.setdefault('agent_context', {})[CONTEXT_KEY] = state
    row.payload_json = service.encode(payload)


def clear(row):
    """Record an empty active-skill set for the current task without committing."""
    payload = json.loads(row.payload_json or '{}')
    payload.setdefault('agent_context', {})[CONTEXT_KEY] = _empty(row)
    row.payload_json = service.encode(payload)


def _legal_enabled():
    from flask import current_app, has_app_context
    return not has_app_context() or current_app.config.get('WORKSPACE_LEGAL_ENABLED', True)


def rehydrated(row, through, *, legal=None):
    """Return compacted active skill procedure for pinning into the next input."""
    legal = _legal_enabled() if legal is None else legal
    from backend.ai.skills import get_skill
    skills, unavailable = [], []
    for name, entry in active(row).items():
        if entry.get('loaded_sequence', 0) > through:
            continue
        try:
            skill = get_skill(name, legal=legal)
        except ValueError:
            unavailable.append({'id': name, 'title': entry.get('title') or '',
                                'reason': 'unavailable in the current catalog'})
            continue
        skills.append({'id': skill.id, 'title': skill.title, 'content': skill.controller})
    if not skills and not unavailable:
        return None
    return {'task_key': task_key(row), 'skills': skills, 'unavailable': unavailable}
