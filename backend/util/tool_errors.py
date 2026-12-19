"""Small error receipts kept in existing SQL steps, separate from model context."""
import copy
import json
import uuid
from datetime import datetime, timezone


class ToolExecutionError(ValueError):
    def __init__(self, code, message, *, issues=(), retryable=True, next_action=None, diagnostics=None):
        super().__init__(message)
        self.details = {'code': code, 'issues': list(issues), 'retryable': retryable}
        if next_action:
            self.details['next_action'] = next_action
        if diagnostics:
            self.details['diagnostics'] = diagnostics


def provider_deadline_result(error):
    """Describe an exhausted provider operation, without changing its retry budget."""
    safe_keys = {'operation', 'model', 'attempt', 'started_at', 'finished_at', 'elapsed_seconds',
                 'attempt_seconds', 'request_id', 'response_id', 'response_status',
                 'response_incomplete_details', 'response_refusal', 'provider_error_code',
                 'http_status', 'exception_type', 'failure_class', 'issues', 'usage',
                 'output_text', 'output_availability'}

    def safe_provider(value):
        if not isinstance(value, dict):
            return {}
        result = {key: copy.deepcopy(item) for key, item in value.items() if key in safe_keys}
        if isinstance(value.get('provider_attempts'), list):
            result['provider_attempts'] = [safe_provider(item) for item in value['provider_attempts']]
        return result

    operation = error.operation or 'Provider operation'
    code = 'provider_deadline_exceeded'
    return {'error': True, 'code': code, 'issues': [], 'retryable': True,
            'message': f'{operation} exhausted its provider time budget; no result was accepted.',
            'next_action': 'Preserve completed work. Choose whether to retry this operation, reduce the requested '
                           'scope if permitted, or finish with an honest limitation. Valid input does not need '
                           'correction merely because the provider timed out; retry is not automatic.',
            'diagnostics': {'attempts': [{
                'attempt_id': str(uuid.uuid4()), 'stage': 'provider_execution', 'code': code,
                'exception_type': type(error).__name__, 'message': str(error),
                'operation': error.operation, 'elapsed_seconds': error.elapsed,
                'provider_attempt_count': error.attempts, 'provider': safe_provider(error.diagnostics),
                'finished_at': datetime.now(timezone.utc).isoformat()}]}}


def controller_result(value):
    """Do not copy retained rejected output into controller or summarizer prompts."""
    if not isinstance(value, dict) or 'diagnostics' not in value:
        return value
    return {key: item for key, item in value.items() if key != 'diagnostics'}


def controller_output(raw):
    """Preserve legacy replay bytes when no private diagnostic body is present."""
    value = json.loads(raw)
    return json.dumps(controller_result(value), ensure_ascii=False, sort_keys=True) if isinstance(value, dict) and 'diagnostics' in value else raw


def merge_diagnostics(previous, result):
    """Retry may reuse one step. Retain all observable attempts without duplication."""
    previous = json.loads(previous or '{}') if isinstance(previous, (str, type(None))) else previous
    old = (previous or {}).get('diagnostics', {}).get('attempts', [])
    new = result.get('diagnostics', {}).get('attempts', [])
    if not old and not new:
        return result
    result = copy.deepcopy(result)
    attempts, seen = [], set()
    for item in [*old, *new]:
        identity = item.get('attempt_id') or json.dumps(item, sort_keys=True, default=str)
        if identity not in seen:
            attempts.append(item)
            seen.add(identity)
    result['diagnostics'] = {'attempts': attempts}
    return result


def retry_result(raw):
    """Clear obsolete operational results while keeping private failure receipts."""
    value = json.loads(raw or '{}')
    return json.dumps({'diagnostics': value['diagnostics']}) if value.get('diagnostics') else None


def capture_output(collector, response):
    """Whitelist visible message output and response metadata; never reasoning."""
    if collector is None or response is None:
        return
    def get(value, key, default=None):
        return value.get(key, default) if isinstance(value, dict) else getattr(value, key, default)
    for key in ('id', 'status', 'incomplete_details'):
        value = get(response, key)
        if value is not None:
            collector['response_' + key] = value if isinstance(value, (str, dict)) else str(value)
    if get(response, '_request_id'):
        collector['request_id'] = get(response, '_request_id')
    if get(get(response, 'error'), 'code'):
        collector['provider_error_code'] = get(get(response, 'error'), 'code')
    usage = get(response, 'usage')
    if usage is not None:
        collector['usage'] = {key: get(usage, key) for key in ('input_tokens', 'output_tokens', 'total_tokens')
                              if isinstance(get(usage, key), int)}
    texts = []
    for item in get(response, 'output', []) or []:
        if get(item, 'type') != 'message':
            continue
        for part in get(item, 'content', []) or []:
            if get(part, 'type') == 'refusal':
                collector['response_refusal'] = True
            if get(part, 'type') == 'output_text':
                texts.append(get(part, 'text', ''))
    if texts:
        collector['output_text'] = ''.join(texts)
        collector['output_availability'] = 'complete' if get(response, 'status') == 'completed' else 'partial'
