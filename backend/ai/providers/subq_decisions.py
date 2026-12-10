"""SubQ Snap Decisions client (POST /v1/systemone).

Snap returns typed answers and probabilities, not generated text and not tool
calls, so this client is deliberately outside the agent role table. It exists for
a future comparison judge and for explicit verification only.

Errors never include the credential. The response body is returned unchanged so
callers can read probabilities, confidence and usage.
"""
from __future__ import annotations

import httpx

DEFAULT_MODEL = 'subq-snap-1.3'
QUESTION_TYPES = frozenset({'noul', 'choice', 'score'})


class DecisionsError(RuntimeError):
    """A Decisions request failed; ``status`` and ``error_type`` are provider facts."""

    def __init__(self, message, *, status=None, error_type=None):
        super().__init__(message)
        self.status = status
        self.error_type = error_type


def validate_questions(questions):
    if not isinstance(questions, dict) or not questions:
        raise ValueError('Decisions requires a nonempty questions object.')
    if len(questions) > 256:
        raise ValueError('Decisions accepts at most 256 questions per request.')
    for name, question in questions.items():
        if not isinstance(name, str) or not name or len(name) > 100:
            raise ValueError('Each Decisions question needs a name of at most 100 characters.')
        if not isinstance(question, dict) or question.get('type') not in QUESTION_TYPES:
            raise ValueError(f"Question {name} must use type noul, choice or score.")
        if not isinstance(question.get('instructions'), str) or not question['instructions'].strip():
            raise ValueError(f'Question {name} requires instructions.')
        if 'criteria' not in question:
            raise ValueError(f'Question {name} requires criteria.')
    return questions


def decide(state, questions, *, model=DEFAULT_MODEL, images=None, timeout=60, post=None):
    """Return ``{'model', 'answers', 'usage'}`` for one typed decision request."""
    from backend.ai import model_catalog
    if isinstance(state, str) and not state.strip():
        raise ValueError('Decisions requires a nonempty state.')
    validate_questions(questions)
    body = {'model': model, 'state': state, 'questions': questions}
    if images:
        body['images'] = list(images)
    caller = post or httpx.post
    response = caller(
        f"{model_catalog.PROVIDER_BASE_URLS['subq']}/systemone",
        headers={'Authorization': f"Bearer {model_catalog.api_key('subq')}",
                 'Content-Type': 'application/json'},
        json=body,
        timeout=timeout,
    )
    try:
        payload = response.json()
    except ValueError:
        raise DecisionsError('The Decisions provider returned a non-JSON response.',
                             status=response.status_code) from None
    if response.status_code != 200:
        detail = payload.get('detail') if isinstance(payload, dict) else None
        detail = detail if isinstance(detail, dict) else {}
        raise DecisionsError(
            detail.get('message') or f'The Decisions provider returned HTTP {response.status_code}.',
            status=response.status_code, error_type=detail.get('error_type'))
    if not isinstance(payload, dict) or not isinstance(payload.get('answers'), dict):
        raise DecisionsError('The Decisions provider returned no answers.',
                             status=response.status_code)
    return payload
