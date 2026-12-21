from openai import APIConnectionError, APIStatusError, OpenAI, OpenAIError, Timeout
import json
import os
import random
from email.utils import parsedate_to_datetime
import tiktoken
from typing import Callable, Optional, TypeVar
from celery.exceptions import SoftTimeLimitExceeded
from pydantic import BaseModel, ValidationError
import re
from time import sleep
import time
from datetime import datetime, timezone
import logging
from backend.util.task_analytics import record_scoped_llm_response
client = None
_provider_clients = {}
from pathlib import Path
SYSTEM_PROMPT = (Path(__file__).parent/'prompts'/'SYSTEM').read_text()
GPT_6_1_SOL_MODEL = 'gpt-6.1-sol'
GPT_6_2_SOL_MODEL = 'gpt-6.2-sol'
DEFAULT_MODEL = GPT_6_2_SOL_MODEL
GPT_6_SOL_MODEL = 'gpt-6-sol'
MAX_RETRIES = 50
CHAT_COMPLETION_MAX_ATTEMPTS = 4
CHAT_COMPLETION_MAX_RETRY_DELAY_SECONDS = 60
# Worker provider calls stream by default. A stalled connection then surfaces as
# an idle-read timeout within seconds and the attempt is retried inside the same
# step, instead of occupying the whole Celery execution budget.
OPENAI_STREAMING = os.getenv('OPENAI_STREAMING', '1') != '0'
STREAM_CONNECT_TIMEOUT_SECONDS = float(os.getenv('OPENAI_STREAM_CONNECT_TIMEOUT_SECONDS', '15'))
STREAM_READ_TIMEOUT_SECONDS = float(os.getenv('OPENAI_STREAM_READ_TIMEOUT_SECONDS', '90'))
STREAM_WRITE_TIMEOUT_SECONDS = float(os.getenv('OPENAI_STREAM_WRITE_TIMEOUT_SECONDS', '30'))
STREAM_POOL_TIMEOUT_SECONDS = float(os.getenv('OPENAI_STREAM_POOL_TIMEOUT_SECONDS', '15'))
STREAM_HEARTBEAT_SECONDS = float(os.getenv('OPENAI_STREAM_HEARTBEAT_SECONDS', '30'))
STREAM_NO_PROGRESS_SECONDS = float(os.getenv('OPENAI_STREAM_NO_PROGRESS_SECONDS', '180'))
# Absolute provider budgets. They sit below Celery's 1200s soft step limit so a
# stalled or runaway provider call fails at the provider layer instead of
# occupying the whole worker. Writer calls use a tighter budget because a
# structured draft/revision should be bounded.
PROVIDER_ATTEMPT_SECONDS = float(os.getenv('PROVIDER_ATTEMPT_SECONDS', '600'))
PROVIDER_OPERATION_SECONDS = float(os.getenv('PROVIDER_OPERATION_SECONDS', '900'))
PROVIDER_WRITER_ATTEMPT_SECONDS = float(os.getenv('PROVIDER_WRITER_ATTEMPT_SECONDS', '300'))
PROVIDER_WRITER_OPERATION_SECONDS = float(os.getenv('PROVIDER_WRITER_OPERATION_SECONDS', '600'))
WRITER_RESPONSE_MODELS = frozenset({'MarkdownDraftResult', 'MarkdownRevisionResult'})
_STREAM_TERMINAL_EVENTS = {'response.completed', 'response.failed', 'response.incomplete'}
_STREAM_IDLE_EVENTS = {'response.in_progress', 'response.queued'}
_OPENAI_RETRY_HINT_PATTERN = re.compile('Please try again in (?:(\\d+(?:\\.\\d+)?)ms|(\\d+(?:\\.\\d+)?)s)')
_ResponseValue = TypeVar('_ResponseValue')
_ParsedModel = TypeVar('_ParsedModel', bound=BaseModel)
_CHAT_COMPLETION_NON_RETRYABLE_RATE_LIMIT_CODES = {'billing_hard_limit_reached', 'billing_not_active', 'credit_balance_exhausted', 'insufficient_quota', 'organization_spend_limit_exceeded', 'organization_usage_limit_exceeded', 'project_spend_limit_exceeded'}
_CHAT_COMPLETION_TRANSIENT_RESPONSE_CODES = {'rate_limit_exceeded', 'server_error', 'server_is_overloaded', 'slow_down'}
logger = logging.getLogger(__name__)

def _execution_client(value):
    """Recheck scoped worker account/workflow access and end the transaction.

    The agent worker enters service.execution before nested drafting calls.
    That context lets this shared provider adapter recheck SQL cancellation and
    worker ownership without each drafting helper accepting workflow arguments.
    End the validation transaction before provider I/O. with_options disables
    network timeouts only for this execution; the cached default client used
    by other callers is unchanged. Celery bounds the complete task, including
    all its provider calls. This check does not count planning operations;
    before_call and save_classification in workspace_service handle that
    separately.
    """
    from backend.util.workspace_service import current_execution, validate_execution
    if current_execution():
        from backend.database import db
        validate_execution()
        db.session.commit()
        return value.with_options(timeout=None)
    return value


def get_openai_client():
    """Create the OpenAI client lazily and recheck scoped worker access."""
    global client
    from backend.util.account_access import check_current_account
    check_current_account()
    if client is None:
        # The installed Brotli binding cannot satisfy httpx's bounded decoder
        # interface. Negotiate the supported compression formats explicitly.
        client = OpenAI(api_key=os.environ.get('OPENAI_API_KEY'), max_retries=0,
                        default_headers={'Accept-Encoding': 'gzip, deflate'})
    return _execution_client(client)


def get_provider_client(provider='openai'):
    """Return the cached SDK client for one transport provider.

    OpenAI keeps the shared ``client`` global so existing transport tests and
    the worker timeout copy behave unchanged. Other providers are Responses
    API compatible and differ only in base URL and credential.
    """
    if provider == 'openai':
        return get_openai_client()
    from backend.util.account_access import check_current_account
    from backend.ai.providers import api_key, base_url
    check_current_account()
    cached = _provider_clients.get(provider)
    if cached is None:
        url = base_url(provider)
        if not url:
            raise ValueError(f'Unsupported model provider: {provider}')
        cached = OpenAI(api_key=api_key(provider), base_url=url, max_retries=0,
                        default_headers={'Accept-Encoding': 'gzip, deflate'})
        _provider_clients[provider] = cached
    return _execution_client(cached)

def _extract_openai_retry_hint(error_message: str) -> tuple[int | None, str | None]:
    match = _OPENAI_RETRY_HINT_PATTERN.search(error_message)
    if match is None:
        return (None, None)
    if match.group(1):
        seconds = float(match.group(1)) / 1000.0
        retry_after = 1 if seconds < 1 else int(seconds + 1)
    else:
        retry_after = int(float(match.group(2)) + 1)
    return (retry_after, match.group(0))

def _value_from_object(value, key: str, default=None):
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)

def _chat_completion_error_code(error) -> str | None:
    direct_code = getattr(error, 'code', None)
    if direct_code:
        return str(direct_code)
    body = getattr(error, 'body', None)
    if isinstance(body, dict):
        nested_error = body.get('error', body)
        if isinstance(nested_error, dict):
            code = nested_error.get('code') or nested_error.get('type')
            if code:
                return str(code)
    return None

def _chat_completion_response_error_code(response) -> str | None:
    response_error = _value_from_object(response, 'error')
    code = _value_from_object(response_error, 'code')
    return str(code) if code else None

def _chat_completion_has_refusal(response) -> bool:
    for output_item in _value_from_object(response, 'output', []) or []:
        if _value_from_object(output_item, 'type') == 'refusal':
            return True
        for content_item in _value_from_object(output_item, 'content', []) or []:
            if _value_from_object(content_item, 'type') == 'refusal':
                return True
    return False

def _chat_completion_retry_hint(error) -> tuple[float | None, str, str | None]:
    response = getattr(error, 'response', None)
    headers = getattr(response, 'headers', None)
    if headers:
        retry_after_ms = headers.get('retry-after-ms')
        if retry_after_ms is not None:
            try:
                return (max(0.0, float(retry_after_ms) / 1000.0), 'retry-after-ms', None)
            except (TypeError, ValueError):
                pass
        retry_after = headers.get('retry-after')
        if retry_after is not None:
            try:
                return (max(0.0, float(retry_after)), 'retry-after', None)
            except (TypeError, ValueError):
                try:
                    retry_at = parsedate_to_datetime(str(retry_after))
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=timezone.utc)
                    seconds = max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
                    return (seconds, 'retry-after', None)
                except (TypeError, ValueError, OverflowError):
                    pass
    message = getattr(error, 'message', None) or str(error)
    (parsed_delay, matched_wait) = _extract_openai_retry_hint(message)
    if parsed_delay is not None:
        return (float(parsed_delay), 'message', matched_wait)
    return (None, 'fallback', None)

def _chat_completion_backoff_seconds(retry_number: int) -> float:
    base_delay = min(2 ** max(0, retry_number - 1), 10)
    return base_delay + random.uniform(0.0, 0.25)

def _chat_completion_503_backoff_seconds(retry_number: int) -> float:
    return min(5 * 2 ** max(0, retry_number - 1), 20) + random.uniform(0.0, 1.0)

def _chat_completion_status_retry_delay(error: APIStatusError, attempt: int, *, operation: str, model: str) -> float:
    (retry_delay, hint_source, matched_wait) = _chat_completion_retry_hint(error)
    parsed_hint_seconds = retry_delay
    if retry_delay is None:
        if getattr(error, 'status_code', None) == 503:
            retry_delay = _chat_completion_503_backoff_seconds(attempt)
        else:
            retry_delay = _chat_completion_backoff_seconds(attempt)
    if getattr(error, 'status_code', None) == 503:
        matched_wait_log = ' matched_wait={0!r}'.format(matched_wait) if matched_wait else ''
        logger.warning('%s http_503 model=%s attempt=%s status_code=503 hint_source=%s parsed_hint_seconds=%s delay=%s%s', operation, model, attempt, hint_source, parsed_hint_seconds, retry_delay, matched_wait_log)
    return retry_delay

def _chat_completion_should_retry_status_error(error: APIStatusError) -> bool:
    status_code = getattr(error, 'status_code', None)
    if status_code == 429:
        error_code = _chat_completion_error_code(error)
        return error_code not in _CHAT_COMPLETION_NON_RETRYABLE_RATE_LIMIT_CODES
    return status_code in {408, 409} or (isinstance(status_code, int) and status_code >= 500)

def _chat_completion_response_total_tokens(response) -> int:
    usage = _value_from_object(response, 'usage')
    value = _value_from_object(usage, 'total_tokens', 0)
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0

def _effective_reasoning_effort(model: str, reasoning_effort: str | None) -> str | None:
    """Return the effort to send, or None when the provider default applies.

    Selectable non-OpenAI models leave reasoning at the provider default; the
    catalog records the effort only for display and snapshot purposes.
    """
    from backend.ai import model_catalog
    if not model_catalog.sends_reasoning(model):
        return None
    if reasoning_effort is not None:
        return reasoning_effort
    return 'medium' if model in {GPT_6_SOL_MODEL, GPT_6_1_SOL_MODEL, GPT_6_2_SOL_MODEL} else None

class StreamNoProgress(RuntimeError):
    """A streamed provider call stopped producing semantic events."""

    def __init__(self, message, *, diagnostics=None):
        super().__init__(message)
        self.diagnostics = diagnostics or {}


class StreamAttemptTimeout(StreamNoProgress):
    """One provider attempt exceeded its absolute wall-clock budget."""


class ProviderDeadlineExceeded(ValueError):
    """A provider operation exceeded its total budget across attempts."""

    def __init__(self, message, *, operation=None, elapsed=None, attempts=None, diagnostics=None):
        super().__init__(message)
        self.operation = operation
        self.elapsed = elapsed
        self.attempts = attempts
        self.diagnostics = diagnostics or {}


def _provider_budget(response_model=None):
    """Return (attempt_seconds, operation_seconds) for a structured call."""
    if getattr(response_model, '__name__', None) in WRITER_RESPONSE_MODELS:
        return PROVIDER_WRITER_ATTEMPT_SECONDS, PROVIDER_WRITER_OPERATION_SECONDS
    return PROVIDER_ATTEMPT_SECONDS, PROVIDER_OPERATION_SECONDS


def _attempt_timeout(seconds):
    return Timeout(connect=STREAM_CONNECT_TIMEOUT_SECONDS, read=seconds,
                   write=STREAM_WRITE_TIMEOUT_SECONDS, pool=STREAM_POOL_TIMEOUT_SECONDS)


def _stream_activity(event):
    """Return (semantic_units, category) for one streamed event.

    Empty deltas, created/in-progress events, keepalives and unknown metadata
    are not progress. Counting only semantic payloads prevents a provider that
    emits empty ``delta`` events from defeating the no-progress watchdog.
    """
    kind = getattr(event, 'type', '')
    if kind in _STREAM_IDLE_EVENTS or kind == 'response.created':
        return 0, None
    if kind in _STREAM_TERMINAL_EVENTS:
        return 1, 'terminal'
    delta = getattr(event, 'delta', None)
    if isinstance(delta, str):
        if not delta:
            return 0, 'empty_delta' if kind.endswith('.delta') else None
        if kind == 'response.output_text.delta':
            return len(delta), 'output'
        if kind in ('response.reasoning_text.delta', 'response.reasoning_summary_text.delta'):
            return len(delta), 'reasoning'
        if kind == 'response.function_call_arguments.delta':
            return len(delta), 'arguments'
        return len(delta), 'other'
    item = getattr(event, 'item', None)
    if item is not None:
        item_type = _value_from_object(item, 'type')
        if item_type == 'function_call':
            arguments = _value_from_object(item, 'arguments') or ''
            return max(1, len(arguments)), 'function_call'
        if item_type == 'message':
            parts = _value_from_object(item, 'content', []) or []
            text = ''.join(_value_from_object(part, 'text') or '' for part in parts)
            return len(text), 'message'
        if item_type == 'reasoning':
            # Encrypted reasoning is opaque; completion of the item is still a
            # semantic event even when no readable text is supplied.
            return 1 if (_value_from_object(item, 'encrypted_content')
                          or _value_from_object(item, 'summary')) else 0, 'reasoning_item'
    if kind in ('response.output_text.done', 'response.function_call_arguments.done',
                'response.reasoning_text.done', 'response.reasoning_summary_text.done'):
        text = getattr(event, 'text', '') or ''
        return len(text), kind
    return 0, None


class _StreamWatch:
    """Wall-clock guard for one streamed provider attempt.

    Ticked by decoded bytes as well as emitted events. Providers can keep an
    SSE connection open with comment-only keepalive frames, which the SDK drops
    before it yields an event; an event-only guard can therefore be starved for
    a whole Celery step. Byte ticks enforce the same budgets without refreshing
    the semantic-progress clock.
    """

    def __init__(self, operation, attempt_seconds):
        self.operation = operation
        self.attempt_seconds = attempt_seconds
        now = time.monotonic()
        self.started = self.last_semantic = self.last_beat = now
        self.events = self.empty_deltas = 0
        self.reasoning_bytes = self.output_bytes = self.argument_bytes = 0
        self.bytes_received = self.byte_ticks = 0

    def received(self, count):
        """Record transport bytes; they prove liveness, not semantic progress."""
        self.bytes_received += count
        self.byte_ticks += 1
        self._check(time.monotonic(), triggered_by='bytes')

    def record(self, event):
        """Record one decoded event and refresh progress when it is semantic."""
        now = time.monotonic()
        self.events += 1
        activity, category = _stream_activity(event)
        if activity:
            self.last_semantic = now
            if category == 'reasoning':
                self.reasoning_bytes += activity
            elif category == 'output':
                self.output_bytes += activity
            elif category == 'arguments':
                self.argument_bytes += activity
        elif category == 'empty_delta':
            self.empty_deltas += 1
        self._check(now, triggered_by='event')

    def _check(self, now, *, triggered_by):
        if now - self.started > self.attempt_seconds:
            raise StreamAttemptTimeout(
                self.operation + ' exceeded its provider attempt budget',
                diagnostics=self.diagnostics(now))
        if now - self.last_semantic > STREAM_NO_PROGRESS_SECONDS:
            message = (self.operation + ' received transport bytes without semantic events'
                       if triggered_by == 'bytes'
                       else self.operation + ' streamed events stopped advancing')
            raise StreamNoProgress(message, diagnostics=self.diagnostics(now))
        if now - self.last_beat >= STREAM_HEARTBEAT_SECONDS:
            _stream_heartbeat()
            self.last_beat = now

    def diagnostics(self, now=None):
        now = time.monotonic() if now is None else now
        return {
            'attempt_seconds': round(now - self.started, 3),
            'events': self.events,
            'empty_delta_events': self.empty_deltas,
            'reasoning_bytes': self.reasoning_bytes,
            'output_bytes': self.output_bytes,
            'argument_bytes': self.argument_bytes,
            'bytes_received': self.bytes_received,
            'byte_ticks': self.byte_ticks,
            'last_activity_seconds': round(now - self.last_semantic, 3),
        }


def _watch_stream_bytes(stream, watch):
    """Tie the guard to transport bytes, not only to decoded events.

    The SDK's SSE decoder drops comment-only keepalive frames, so the event
    loop can be starved while the socket stays alive. The response body
    iterator is the only layer that observes those bytes. A stream without a
    patchable response keeps the existing event-level guard.
    """
    response = getattr(stream, '_response', None)
    if response is None:
        response = getattr(stream, 'response', None)
    if response is None:
        response = getattr(getattr(stream, '_raw_stream', None), 'response', None)
    iterator = getattr(response, 'iter_bytes', None)
    if not callable(iterator):
        logger.warning('stream_watchdog_unavailable operation=%s', watch.operation)
        return

    def watched(*args, **kwargs):
        for chunk in iterator(*args, **kwargs):
            watch.received(len(chunk))
            yield chunk

    try:
        response.iter_bytes = watched
    except (AttributeError, TypeError):
        logger.warning('stream_watchdog_unavailable operation=%s', watch.operation)


def _stream_heartbeat():
    """Recheck ownership during a stream; no-op outside an owned agent step."""
    from backend.util.workspace_service import current_execution, heartbeat
    if current_execution():
        heartbeat()


def _stream_progress(event, text_format):
    """Publish best-effort live activity; never let progress fail the call."""
    from backend.util import live_progress
    kind = getattr(event, 'type', '')
    if kind == 'response.created':
        live_progress.phase('Waiting for model')
    elif kind == 'response.reasoning_summary_text.delta':
        live_progress.record('reasoning', getattr(event, 'delta', ''))
    elif kind == 'response.reasoning_text.delta':
        live_progress.record('reasoning', getattr(event, 'delta', ''))
    elif kind == 'response.output_text.delta':
        delta = getattr(event, 'delta', '') or ''
        if delta:
            if text_format is None:
                live_progress.record('output', delta)
            else:
                # Structured output is JSON; show a byte counter instead of raw text.
                live_progress.activity('output', len(delta), 'Writing document')
    elif kind == 'response.function_call_arguments.delta':
        delta = getattr(event, 'delta', '') or ''
        if delta:
            live_progress.activity('arguments', len(delta), 'Preparing tool call')
    elif kind == 'response.output_item.added':
        item_type = _value_from_object(getattr(event, 'item', None), 'type')
        if item_type == 'function_call':
            live_progress.phase('Choosing next action')
        elif item_type == 'reasoning':
            live_progress.phase('Model reasoning')


def _stream_response(request_kwargs, *, client, text_format=None, operation='stream', attempt_seconds=None, diagnostics=None):
    """Run one streamed Responses attempt and return its final response.

    A stalled transport raises ``APITimeoutError``; a stream that only emits
    non-semantic events or keepalive bytes raises ``StreamNoProgress``. An
    attempt that exceeds its absolute budget raises ``StreamAttemptTimeout``.
    All three are retried by ``_responses_with_retries`` inside the same worker
    step. ``WorkflowStopped`` from a lost lease or cancellation aborts the
    stream immediately.
    """
    attempt_seconds = PROVIDER_ATTEMPT_SECONDS if attempt_seconds is None else attempt_seconds
    kwargs = {key: value for key, value in request_kwargs.items() if key != 'text_format'}
    kwargs['timeout'] = Timeout(connect=STREAM_CONNECT_TIMEOUT_SECONDS,
                                read=STREAM_READ_TIMEOUT_SECONDS,
                                write=STREAM_WRITE_TIMEOUT_SECONDS,
                                pool=STREAM_POOL_TIMEOUT_SECONDS)
    if text_format is not None:
        kwargs['text_format'] = text_format
    terminal = None
    watch = _StreamWatch(operation, attempt_seconds)
    with client.responses.stream(**kwargs) as stream:
        _watch_stream_bytes(stream, watch)
        for event in stream:
            if diagnostics is not None:
                from backend.util.tool_errors import capture_output
                capture_output(diagnostics, getattr(event, 'response', None))
                if getattr(event, 'type', '') == 'response.output_text.delta':
                    diagnostics['output_text'] = diagnostics.get('output_text', '') + (getattr(event, 'delta', '') or '')
                    diagnostics['output_availability'] = 'partial'
            try:
                _stream_progress(event, text_format)
            except Exception:
                logger.debug('Live progress update failed', exc_info=True)
            watch.record(event)
            if getattr(event, 'type', '') in _STREAM_TERMINAL_EVENTS:
                terminal = event
        if terminal is not None and getattr(terminal, 'type', '') == 'response.completed':
            return stream.get_final_response()
    return getattr(terminal, 'response', None)


def _responses_with_retries(*, model: str, operation: str, request: Callable[[], object], extract: Callable[[object], _ResponseValue | None], token_counter=None, raise_on_incomplete=False, attempt_seconds=None, operation_seconds=None, retry_invalid_output=True) -> _ResponseValue | None:
    """Run one Responses request with bounded retries and per-attempt accounting.

    ``operation_seconds`` caps the total wall clock across attempts, below the
    Celery soft step limit. Exceeding it raises ``ProviderDeadlineExceeded``
    instead of letting the worker be killed.
    """
    from backend.util.workspace_service import WorkflowStopped
    from backend.util.attachment_parser import WorkPending
    attempt_seconds = PROVIDER_ATTEMPT_SECONDS if attempt_seconds is None else attempt_seconds
    operation_seconds = PROVIDER_OPERATION_SECONDS if operation_seconds is None else operation_seconds
    operation_started = time.monotonic()
    last_diagnostics = None
    for attempt in range(1, CHAT_COMPLETION_MAX_ATTEMPTS + 1):
        elapsed = time.monotonic() - operation_started
        # Do not start an attempt that cannot fit in the remaining operation
        # budget; otherwise a retry could run into Celery's soft limit.
        if operation_seconds is not None and elapsed + attempt_seconds > operation_seconds:
            raise ProviderDeadlineExceeded(
                '{0} exceeded its {1:g}s provider budget after {2} attempt(s).'.format(
                    operation, operation_seconds, attempt - 1),
                operation=operation, elapsed=elapsed, attempts=attempt - 1,
                diagnostics=last_diagnostics)
        retry_delay = None
        response_id = None
        status = None
        try:
            response = request()
        except (APIConnectionError, StreamNoProgress, json.JSONDecodeError, UnicodeDecodeError) as error:
            # A malformed or truncated stream chunk is a transport failure, not
            # a provider decision. Retry it inside the same worker step.
            failure_class = type(error).__name__
            last_diagnostics = getattr(error, 'diagnostics', None)
            retry_delay = _chat_completion_backoff_seconds(attempt)
        except APIStatusError as error:
            failure_class = 'http_{0}'.format(getattr(error, 'status_code', 'unknown'))
            if not _chat_completion_should_retry_status_error(error):
                logger.warning('%s terminal model=%s attempt=%s failure_class=%s code=%s', operation, model, attempt, failure_class, _chat_completion_error_code(error))
                return None
            retry_delay = _chat_completion_status_retry_delay(error, attempt, operation=operation, model=model)
        except OpenAIError as error:
            if raise_on_incomplete and 'LengthFinishReason' in type(error).__name__:
                from backend.ai.token_budget import IncompleteStructuredOutput
                raise IncompleteStructuredOutput('Structured provider output was incomplete') from error
            logger.warning('%s terminal model=%s attempt=%s failure_class=%s', operation, model, attempt, type(error).__name__)
            return None
        except (SoftTimeLimitExceeded, WorkflowStopped, WorkPending):
            raise
        except Exception as error:
            logger.warning('%s terminal model=%s attempt=%s failure_class=%s', operation, model, attempt, type(error).__name__)
            return None
        else:
            record_scoped_llm_response(response, model=model)
            if token_counter is not None:
                token_counter['total'] = token_counter.get('total', 0) + _chat_completion_response_total_tokens(response)
            response_id = _value_from_object(response, 'id')
            status = _value_from_object(response, 'status') or 'completed'
            if _chat_completion_has_refusal(response):
                failure_class = 'refusal'
            elif status == 'incomplete':
                if raise_on_incomplete:
                    from backend.ai.token_budget import IncompleteStructuredOutput
                    raise IncompleteStructuredOutput('Structured provider output was incomplete')
                reason = _value_from_object(_value_from_object(response, 'incomplete_details'), 'reason', 'unknown')
                failure_class = 'incomplete:{0}'.format(reason)
            elif status == 'failed':
                code = _chat_completion_response_error_code(response)
                failure_class = 'failed:{0}'.format(code or 'unknown')
                if code in _CHAT_COMPLETION_TRANSIENT_RESPONSE_CODES:
                    retry_delay = _chat_completion_backoff_seconds(attempt)
                else:
                    logger.warning('%s terminal model=%s attempt=%s response_id=%s status=%s failure_class=%s', operation, model, attempt, response_id, status, failure_class)
                    return None
            elif status != 'completed':
                failure_class = 'status:{0}'.format(status)
            else:
                try:
                    output = extract(response)
                except SoftTimeLimitExceeded:
                    raise
                except ValidationError as error:
                    # A schema-invalid structured response is retryable once
                    # more. Log field paths only; never log input values.
                    fields = ['.'.join(str(part) for part in item['loc'])
                              for item in error.errors(include_input=False)]
                    logger.warning('%s retry model=%s attempt=%s response_id=%s status=%s failure_class=validation_error fields=%s',
                                   operation, model, attempt, response_id, status, fields)
                    failure_class = 'validation_error'
                    retry_delay = _chat_completion_backoff_seconds(attempt) if retry_invalid_output else None
                except Exception as error:
                    logger.warning('%s terminal model=%s attempt=%s response_id=%s status=%s failure_class=%s', operation, model, attempt, response_id, status, type(error).__name__)
                    return None
                else:
                    if output is not None and (not isinstance(output, str) or output.strip()):
                        return output
                    failure_class = 'empty_output'
                    retry_delay = _chat_completion_backoff_seconds(attempt) if retry_invalid_output else None
            if retry_delay is None:
                logger.warning('%s terminal model=%s attempt=%s response_id=%s status=%s failure_class=%s', operation, model, attempt, response_id, status, failure_class)
                return None
        if attempt == CHAT_COMPLETION_MAX_ATTEMPTS:
            break
        if retry_delay > CHAT_COMPLETION_MAX_RETRY_DELAY_SECONDS:
            logger.warning('%s terminal model=%s attempt=%s response_id=%s status=%s failure_class=retry_delay_too_long delay=%s', operation, model, attempt, response_id, status, retry_delay)
            return None
        elapsed = time.monotonic() - operation_started
        if operation_seconds is not None and elapsed + retry_delay > operation_seconds:
            raise ProviderDeadlineExceeded(
                '{0} exceeded its {1:g}s provider budget after {2} attempt(s).'.format(
                    operation, operation_seconds, attempt),
                operation=operation, elapsed=elapsed, attempts=attempt,
                diagnostics=last_diagnostics)
        logger.warning('%s retry model=%s attempt=%s response_id=%s status=%s failure_class=%s delay=%s diagnostics=%s',
                       operation, model, attempt, response_id, status, failure_class, retry_delay,
                       last_diagnostics)
        try:
            from backend.util import live_progress
            live_progress.phase(f'Retrying model call ({attempt + 1}/{CHAT_COMPLETION_MAX_ATTEMPTS})')
        except Exception:
            logger.debug('Live progress retry notice failed', exc_info=True)
        sleep(retry_delay)
    logger.warning('%s attempts_exhausted model=%s attempts=%s diagnostics=%s',
                   operation, model, CHAT_COMPLETION_MAX_ATTEMPTS, last_diagnostics)
    return None

def chat_completion(prompt: str, model: str=DEFAULT_MODEL, *, sys_prompt: str=SYSTEM_PROMPT, token_counter=None, reasoning_effort: str | None=None, attempt_seconds=None, operation_seconds=None) -> str | None:
    """Return a free-text Responses API result, or ``None`` on terminal failure."""
    attempt_seconds = PROVIDER_ATTEMPT_SECONDS if attempt_seconds is None else attempt_seconds
    operation_seconds = PROVIDER_OPERATION_SECONDS if operation_seconds is None else operation_seconds
    request_kwargs = {'model': model, 'input': [{'role': 'system', 'content': sys_prompt}, {'role': 'user', 'content': prompt}]}
    effective_effort = _effective_reasoning_effort(model, reasoning_effort)
    if effective_effort is not None:
        request_kwargs['reasoning'] = {'effort': effective_effort}
    response = responses_completion(request_kwargs, token_counter=token_counter,
                                    attempt_seconds=attempt_seconds, operation_seconds=operation_seconds)
    return _value_from_object(response, 'output_text') if response is not None else None

def _controller_output(response):
    """Accept a completed response that carries text or at least one action."""
    output_text = _value_from_object(response, 'output_text')
    if output_text is not None and str(output_text).strip():
        return response
    if any(_value_from_object(item, 'type') == 'function_call'
           for item in _value_from_object(response, 'output', []) or []):
        return response
    return None

def _parsed_output(response, response_model):
    """Return SDK-parsed output, or parse the final message for other providers.

    OpenAI populates ``output_parsed``. DeepSeek and SubQ return the JSON text in
    the final message item, so the same schema is validated client-side.
    """
    parsed = _value_from_object(response, 'output_parsed')
    if parsed is not None:
        return parsed
    texts = []
    for item in _value_from_object(response, 'output', []) or []:
        if _value_from_object(item, 'type') != 'message':
            continue
        parts = _value_from_object(item, 'content', []) or []
        text = ''.join(str(_value_from_object(part, 'text') or '') for part in parts
                       if _value_from_object(part, 'type') == 'output_text')
        if text.strip():
            texts.append(text)
    if not texts:
        return None
    return response_model.model_validate_json(texts[-1])


def responses_completion(request_kwargs, *, token_counter=None, provider=None,
                         attempt_seconds=None, operation_seconds=None):
    """Send prepared context and available tool definitions to the LLM.

    Return the complete model response so the controller can read its requested
    tool calls. Worker calls stream by default; ``OPENAI_STREAMING=0`` restores
    the unary request path. The provider is resolved from the model ID.
    """
    from backend.ai.providers import provider_for
    from backend.ai.token_budget import validate_text_request
    validate_text_request(request_kwargs)
    attempt_seconds = PROVIDER_ATTEMPT_SECONDS if attempt_seconds is None else attempt_seconds
    operation_seconds = PROVIDER_OPERATION_SECONDS if operation_seconds is None else operation_seconds
    model = request_kwargs['model']
    client = get_provider_client(provider or provider_for(model))
    if OPENAI_STREAMING:
        request = lambda: _stream_response(request_kwargs, client=client, operation='chat_completion',
                                           attempt_seconds=attempt_seconds)
    else:
        request = lambda: client.responses.create(**request_kwargs, timeout=_attempt_timeout(attempt_seconds))
    return _responses_with_retries(model=model, operation='chat_completion', request=request,
                                   extract=_controller_output, token_counter=token_counter,
                                   attempt_seconds=attempt_seconds, operation_seconds=operation_seconds)

def chat_completion_j(prompt: str, model=DEFAULT_MODEL, sys_prompt=SYSTEM_PROMPT, token_counter=None, reasoning_effort: str | None=None) -> str | None:
    """Deprecated raw-JSON compatibility path for callers without typed schemas."""
    from backend.ai.providers import provider_for
    attempt_seconds = PROVIDER_ATTEMPT_SECONDS
    operation_seconds = PROVIDER_OPERATION_SECONDS
    request_kwargs = {'model': model, 'input': [{'role': 'system', 'content': sys_prompt}, {'role': 'user', 'content': prompt}], 'text': {'format': {'type': 'json_object'}}}
    effective_effort = _effective_reasoning_effort(model, reasoning_effort)
    if effective_effort is not None:
        request_kwargs['reasoning'] = {'effort': effective_effort}
    from backend.ai.token_budget import validate_text_request
    validate_text_request(request_kwargs)
    client = get_provider_client(provider_for(model))
    request = (lambda: _stream_response(request_kwargs, client=client, operation='chat_completion_j',
                                        attempt_seconds=attempt_seconds)) if OPENAI_STREAMING else (
        lambda: client.responses.create(**request_kwargs, timeout=_attempt_timeout(attempt_seconds)))
    return _responses_with_retries(model=model, operation='chat_completion_j', request=request,
                                   extract=lambda response: _value_from_object(response, 'output_text'),
                                   token_counter=token_counter, attempt_seconds=attempt_seconds,
                                   operation_seconds=operation_seconds)

def chat_completion_parse(prompt: str, response_model: type[_ParsedModel], *, model: str, reasoning_effort: str | None, sys_prompt: str=SYSTEM_PROMPT, token_counter=None, max_output_tokens: int | None=None, raise_on_incomplete: bool=False, attempt_seconds=None, operation_seconds=None, diagnostics=None, retry_invalid_output=True) -> _ParsedModel | None:
    """Return a validated Pydantic result from a single-turn Responses request."""
    request_kwargs = {'model': model, 'input': [{'role': 'system', 'content': sys_prompt}, {'role': 'user', 'content': prompt}], 'text_format': response_model}
    if max_output_tokens is not None:
        request_kwargs['max_output_tokens'] = max_output_tokens
    effective_effort = _effective_reasoning_effort(model, reasoning_effort)
    if effective_effort is not None:
        request_kwargs['reasoning'] = {'effort': effective_effort}
    writer_attempt, writer_operation = _provider_budget(response_model)
    attempt_seconds = writer_attempt if attempt_seconds is None else attempt_seconds
    operation_seconds = writer_operation if operation_seconds is None else operation_seconds
    from backend.ai.providers import provider_for
    from backend.ai.token_budget import validate_text_request
    from backend.ai.parse_diagnostics import parse_response
    validate_text_request(request_kwargs)
    diagnostic_directory = os.environ.get('LLM_PARSE_DIAGNOSTICS_DIR')
    client = get_provider_client(provider_for(model))
    def request():
        receipt = None
        if diagnostics is not None:
            receipt = {'started_at': time.time(), 'output_availability': 'unavailable'}
            diagnostics.setdefault('provider_attempts', []).append(receipt)
        try:
            if OPENAI_STREAMING and not diagnostic_directory:
                response = _stream_response(request_kwargs, client=client, text_format=response_model,
                    operation='chat_completion_parse', attempt_seconds=attempt_seconds,
                    **({'diagnostics': receipt} if receipt is not None else {}))
            else:
                unary_kwargs = {**request_kwargs, 'timeout': _attempt_timeout(attempt_seconds)}
                response = parse_response(client, unary_kwargs,
                    **({'diagnostics': receipt} if receipt is not None else {}))
            if receipt is not None:
                from backend.util.tool_errors import capture_output
                capture_output(receipt, response)
            return response
        except Exception as exc:
            if receipt is not None:
                receipt['exception_type'] = type(exc).__name__
                status = getattr(exc, 'status_code', None)
                if status is not None:
                    receipt['http_status'] = status
                if isinstance(exc, ValidationError):
                    receipt['issues'] = exc.errors(include_input=False, include_url=False)
            raise
        finally:
            if receipt is not None:
                receipt['finished_at'] = time.time()
    return _responses_with_retries(model=model, operation='chat_completion_parse', request=request,
                                   extract=lambda response: _parsed_output(response, response_model),
                                   token_counter=token_counter, raise_on_incomplete=raise_on_incomplete,
                                   attempt_seconds=attempt_seconds, operation_seconds=operation_seconds,
                                   retry_invalid_output=retry_invalid_output)


def web_search_completion(prompt: str, model: str=DEFAULT_MODEL, allowed_domains: Optional[list[str]]=None, return_meta: bool=False, reasoning_effort: str | None=None, *, sys_prompt: str | None=None, prev_prompt_output: list[tuple[str, str]] | None=None):
    """Run a web-enabled response and return the text.

    Optionally returns best-effort source/annotation metadata for callers that
    need to verify exact matches.
    """
    tool = {'type': 'web_search'}
    if allowed_domains:
        tool['filters'] = {'allowed_domains': allowed_domains[:100]}
    messages = []
    if sys_prompt is not None:
        messages.append({'role': 'system', 'content': sys_prompt})
    for (previous_prompt, previous_output) in prev_prompt_output or []:
        messages.append({'role': 'user', 'content': previous_prompt})
        messages.append({'role': 'assistant', 'content': previous_output})
    messages.append({'role': 'user', 'content': prompt})
    request_kwargs = {'model': model, 'input': messages, 'tools': [tool], 'include': ['web_search_call.action.sources']}
    effective_effort = _effective_reasoning_effort(model, reasoning_effort)
    if effective_effort is not None:
        request_kwargs['reasoning'] = {'effort': effective_effort}
    attempt_seconds = PROVIDER_ATTEMPT_SECONDS
    operation_seconds = PROVIDER_OPERATION_SECONDS
    operation_started = time.monotonic()
    for attempt in range(1, CHAT_COMPLETION_MAX_ATTEMPTS + 1):
        try:
            # Provider-side web search is an OpenAI built-in tool; keep this path
            # on the OpenAI client regardless of the run's selected model.
            resp = (_stream_response(request_kwargs, client=get_openai_client(),
                                     operation='web_search_completion',
                                     attempt_seconds=attempt_seconds)
                    if OPENAI_STREAMING else get_openai_client().responses.create(
                        **request_kwargs, timeout=_attempt_timeout(attempt_seconds)))
        except (APIConnectionError, StreamNoProgress) as error:
            last_error = error
            retry_delay = _chat_completion_backoff_seconds(attempt)
        except APIStatusError as error:
            if not _chat_completion_should_retry_status_error(error):
                raise
            last_error = error
            retry_delay = _chat_completion_status_retry_delay(error, attempt, operation='web_search_completion', model=model)
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            raise
        else:
            record_scoped_llm_response(resp, model=model)
            break
        if attempt == CHAT_COMPLETION_MAX_ATTEMPTS or retry_delay > CHAT_COMPLETION_MAX_RETRY_DELAY_SECONDS:
            raise last_error
        elapsed = time.monotonic() - operation_started
        if operation_seconds is not None and elapsed + attempt_seconds > operation_seconds:
            raise ProviderDeadlineExceeded(
                'web_search_completion exceeded its {0:g}s provider budget after {1} attempt(s).'.format(
                    operation_seconds, attempt),
                operation='web_search_completion', elapsed=elapsed, attempts=attempt,
                diagnostics=getattr(last_error, 'diagnostics', None))
        logger.warning('web_search_completion retry model=%s attempt=%s failure_class=%s delay=%s', model, attempt, type(last_error).__name__, retry_delay)
        sleep(retry_delay)
    output_text = _value_from_object(resp, 'output_text', '') or ''
    if not return_meta:
        return output_text
    sources = []
    annotations = []
    try:
        out_items = _value_from_object(resp, 'output') or []
        for item in out_items:
            item_type = _value_from_object(item, 'type')
            if item_type == 'web_search_call':
                action = _value_from_object(item, 'action')
                sources.extend(_value_from_object(action, 'sources') or [])
            elif item_type == 'message':
                for content_item in _value_from_object(item, 'content') or []:
                    if _value_from_object(content_item, 'type') == 'output_text':
                        annotations.extend(_value_from_object(content_item, 'annotations') or [])
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        pass
    return (output_text, {'sources': sources if sources else _value_from_object(resp, 'sources'), 'annotations': annotations})

def num_tokens_from_string(string: str, encoding_name='cl100k_base') -> int:
    """Returns the number of tokens in a text string."""
    encoding = tiktoken.get_encoding(encoding_name)
    num_tokens = len(encoding.encode(string))
    return num_tokens

def truncate_text_to_tokens(text: str, max_tokens: int, encoding_name='cl100k_base') -> str:
    """Truncate text to at most max_tokens using tiktoken."""
    if not text or max_tokens <= 0:
        return ''
    encoding = tiktoken.get_encoding(encoding_name)
    tokens = encoding.encode(text)
    if len(tokens) <= max_tokens:
        return text
    return encoding.decode(tokens[:max_tokens]) + '...'
