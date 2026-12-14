"""SubQ Snap Decisions client (POST /v1/systemone).

Snap returns typed answers and probabilities, not generated text and not tool
calls, so this client is deliberately outside the agent role table. It exists for
a future comparison judge and for explicit verification only.

Errors never include the credential. The response body is returned unchanged so
callers can read probabilities, confidence and usage.
"""
from __future__ import annotations

import httpx
import math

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


def _probability(value):
    return type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1


def validate_answers(payload, questions):
    """Reject missing, unrelated or malformed decisions before application use.

    Native probability metadata is optional to callers, but must be valid when
    present. It is provider metadata, never a numerical quality score.
    """
    answers = payload.get('answers') if isinstance(payload, dict) else None
    if not isinstance(answers, dict) or set(answers) != set(questions):
        raise DecisionsError('The Decisions response does not match the requested questions.')
    for name, question in questions.items():
        answer = answers[name]
        kind = question['type']
        if not isinstance(answer, dict) or answer.get('type') != kind:
            raise DecisionsError('The Decisions response has an invalid answer type.')
        if kind == 'noul':
            if not _probability(answer.get('noul')):
                raise DecisionsError('The Decisions response has an invalid yes/no probability.')
            options = None
        elif kind == 'choice':
            criteria = question['criteria']
            options = set(criteria) if isinstance(criteria, dict) else set()
            if not isinstance(answer.get('choice'), str) or answer['choice'] not in options:
                raise DecisionsError('The Decisions response selected an unavailable option.')
        else:
            criteria = question['criteria']
            levels = len(criteria) if isinstance(criteria, list) else 0
            score = answer.get('score')
            if type(score) not in (int, float) or not math.isfinite(score) or not 0 <= score <= levels - 1:
                raise DecisionsError('The Decisions response has an invalid ordered score.')
            options = {str(index) for index in range(levels)}
        if 'confidence' in answer and not _probability(answer['confidence']):
            raise DecisionsError('The Decisions response has invalid confidence metadata.')
        if 'probabilities' in answer:
            probabilities = answer['probabilities']
            if (options is None or not isinstance(probabilities, dict) or set(probabilities) != options
                    or not all(_probability(value) for value in probabilities.values())
                    or not math.isclose(sum(probabilities.values()), 1, abs_tol=1e-4)):
                raise DecisionsError('The Decisions response has invalid probability metadata.')
    return payload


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
    return validate_answers(payload, questions)
