"""Streamed provider transport: idle-timeout retry, parsing and heartbeats."""
from types import SimpleNamespace

import httpx2
import pytest
from pydantic import BaseModel

from backend.ai import base
from backend.ai.token_budget import IncompleteStructuredOutput
from backend.util import workspace_service as service
from backend.util.workspace_service import WorkflowStopped
from tests.util import sse


class Verdict(BaseModel):
    verdict: str


@pytest.fixture(autouse=True)
def fast_transport(monkeypatch):
    monkeypatch.setattr(base, 'sleep', lambda seconds: None)
    monkeypatch.setattr(base, 'OPENAI_STREAMING', True)
    monkeypatch.setattr(base, 'STREAM_HEARTBEAT_SECONDS', 3600.0)
    monkeypatch.setattr(base, 'STREAM_NO_PROGRESS_SECONDS', 180.0)


def install(monkeypatch, handler):
    monkeypatch.setattr(base, 'client', sse.client(handler))


def request():
    return {'model': 'gpt-6-luna', 'input': 'Offline test'}


def created_event():
    return {'type': 'response.created',
            'response': {**sse.payload([]), 'status': 'in_progress', 'output': [], 'usage': None}}


def stalled_handler(calls):
    def handler(_request):
        calls.append(1)
        return httpx2.Response(200, content=sse.stalled([created_event()])(),
                               headers={'content-type': 'text/event-stream'})
    return handler


def test_controller_stream_returns_function_call_and_usage(monkeypatch):
    install(monkeypatch, lambda _request: sse.response(
        sse.completed([sse.reasoning_item(), sse.function_call_item()])))
    counter = {}
    result = base.responses_completion(request(), token_counter=counter)
    assert result is not None
    assert result.output[0].encrypted_content == 'encrypted-state'
    assert result.output[-1].name == 'list_documents'
    assert counter == {'total': 5}


def test_structured_stream_parses_output(monkeypatch):
    install(monkeypatch, lambda _request: sse.response(
        sse.completed([sse.message_item('{"verdict": "ok"}')])))
    result = base.chat_completion_parse('Check this.', Verdict, model='gpt-6-luna', reasoning_effort=None)
    assert result == Verdict(verdict='ok')


def test_structured_stream_raises_when_incomplete_output_is_required(monkeypatch):
    install(monkeypatch, lambda _request: sse.response(
        sse.completed([sse.message_item('{"verdict": "ok"}')], status='incomplete')))
    with pytest.raises(IncompleteStructuredOutput):
        base.chat_completion_parse('Check this.', Verdict, model='gpt-6-luna',
                                   reasoning_effort=None, raise_on_incomplete=True)


def test_incomplete_structured_output_is_a_terminal_none_without_the_flag(monkeypatch):
    calls = []
    install(monkeypatch, lambda _request: calls.append(1) or sse.response(
        sse.completed([sse.message_item('{"verdict": "ok"}')], status='incomplete')))
    assert base.chat_completion_parse('Check this.', Verdict, model='gpt-6-luna',
                                      reasoning_effort=None) is None
    assert len(calls) == 1


def test_idle_stream_retries_inside_the_same_step(monkeypatch):
    calls = []

    def handler(_request):
        calls.append(1)
        if len(calls) == 1:
            return httpx2.Response(200, content=sse.stalled([created_event()])(),
                                   headers={'content-type': 'text/event-stream'})
        return sse.response(sse.completed([sse.function_call_item()]))

    install(monkeypatch, handler)
    counter = {}
    result = base.responses_completion(request(), token_counter=counter)
    assert [item.name for item in result.output] == ['list_documents']
    assert len(calls) == 2
    assert counter == {'total': 5}


def test_idle_stream_returns_none_after_bounded_attempts(monkeypatch):
    calls = []
    install(monkeypatch, stalled_handler(calls))
    assert base.responses_completion(request()) is None
    assert len(calls) == base.CHAT_COMPLETION_MAX_ATTEMPTS


def test_non_semantic_events_exhaust_the_progress_budget(monkeypatch):
    monkeypatch.setattr(base, 'STREAM_NO_PROGRESS_SECONDS', -1.0)
    calls = []
    events = [created_event(), {'type': 'response.in_progress',
                                'response': {**sse.payload([]), 'status': 'in_progress', 'output': [], 'usage': None}}]
    install(monkeypatch, lambda _request: calls.append(1) or sse.response(events))
    assert base.responses_completion(request()) is None
    assert len(calls) == base.CHAT_COMPLETION_MAX_ATTEMPTS


def test_transient_failed_response_is_retried(monkeypatch):
    calls = []

    def handler(_request):
        calls.append(1)
        if len(calls) == 1:
            return sse.response(sse.completed([], status='failed',
                                              error={'code': 'server_error', 'message': 'busy'}))
        return sse.response(sse.completed([sse.message_item('Recovered')]))

    install(monkeypatch, handler)
    result = base.responses_completion(request())
    assert result.output_text == 'Recovered'
    assert len(calls) == 2


def test_terminal_failed_response_stops_after_one_attempt(monkeypatch):
    calls = []
    install(monkeypatch, lambda _request: calls.append(1) or sse.response(
        sse.completed([], status='failed', error={'code': 'invalid_request', 'message': 'bad'})))
    assert base.responses_completion(request()) is None
    assert len(calls) == 1


def test_refusal_response_is_terminal(monkeypatch):
    calls = []
    refusal = {'id': 'msg_1', 'type': 'message', 'role': 'assistant', 'status': 'completed',
               'content': [{'type': 'refusal', 'refusal': 'no'}]}
    install(monkeypatch, lambda _request: calls.append(1) or sse.response(sse.completed([refusal])))
    assert base.responses_completion(request()) is None
    assert len(calls) == 1


def test_streamed_response_records_usage_before_output_validation(monkeypatch):
    recorded = []
    monkeypatch.setattr(base, 'record_scoped_llm_response',
                        lambda response, model=None: recorded.append((response, model)))
    install(monkeypatch, lambda _request: sse.response(sse.completed([sse.message_item('not valid json')])))
    assert base.chat_completion_j('format this', model='gpt-6-luna') == 'not valid json'
    assert len(recorded) == 1
    assert recorded[0][1] == 'gpt-6-luna'


def test_heartbeat_runs_only_inside_an_owned_execution(monkeypatch):
    beats = []
    monkeypatch.setattr(base, 'STREAM_HEARTBEAT_SECONDS', 0.0)
    monkeypatch.setattr(service, 'heartbeat', lambda *args, **kwargs: beats.append(1))
    install(monkeypatch, lambda _request: sse.response(sse.message_deltas(['one', 'two'])))
    monkeypatch.setattr(base, 'get_openai_client', lambda: base.client)
    base.responses_completion(request())
    assert beats == []
    with service.execution('wf_stream', 'token'):
        base.responses_completion(request())
    assert beats


def test_lost_lease_aborts_the_stream_without_retrying(monkeypatch):
    calls = []
    monkeypatch.setattr(base, 'STREAM_HEARTBEAT_SECONDS', 0.0)

    def stop(*args, **kwargs):
        raise WorkflowStopped('This worker no longer owns the request.')

    monkeypatch.setattr(service, 'heartbeat', stop)
    install(monkeypatch, lambda _request: calls.append(1) or sse.response(
        sse.message_deltas(['one', 'two'])))
    monkeypatch.setattr(base, 'get_openai_client', lambda: base.client)
    with service.execution('wf_stream', 'token'), pytest.raises(WorkflowStopped):
        base.responses_completion(request())
    assert len(calls) == 1


class _FakeStream:
    def __init__(self, events, final=None):
        self.events = events
        self.final = final

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def __iter__(self):
        return iter(self.events)

    def get_final_response(self):
        return self.final


class _FakeClient:
    def __init__(self, events, final=None):
        self.responses = SimpleNamespace(stream=lambda **kwargs: _FakeStream(events, final))


def _event(kind, **values):
    return SimpleNamespace(type=kind, **values)


def test_stream_watch_byte_ticks_do_not_refresh_semantic_progress(monkeypatch):
    monkeypatch.setattr(base, 'STREAM_NO_PROGRESS_SECONDS', 50.0)
    times = iter([0.0, 60.0])
    monkeypatch.setattr(base.time, 'monotonic', lambda: next(times))
    watch = base._StreamWatch('test', attempt_seconds=1000)
    with pytest.raises(base.StreamNoProgress) as error:
        watch.received(len(sse.KEEPALIVE))
    assert error.value.diagnostics['bytes_received'] == len(sse.KEEPALIVE)
    assert error.value.diagnostics['byte_ticks'] == 1
    assert error.value.diagnostics['events'] == 0
    assert 'without semantic events' in str(error.value)


def test_stream_watch_semantic_events_refresh_the_byte_watchdog(monkeypatch):
    monkeypatch.setattr(base, 'STREAM_NO_PROGRESS_SECONDS', 50.0)
    times = iter([0.0, 100.0, 120.0, 160.0])
    monkeypatch.setattr(base.time, 'monotonic', lambda: next(times))
    watch = base._StreamWatch('test', attempt_seconds=1000)
    watch.record(_event('response.output_text.delta', delta='x'))
    watch.received(len(sse.KEEPALIVE))
    with pytest.raises(base.StreamNoProgress):
        watch.received(len(sse.KEEPALIVE))


def test_stream_watch_byte_ticks_enforce_the_attempt_budget(monkeypatch):
    monkeypatch.setattr(base, 'STREAM_NO_PROGRESS_SECONDS', 1000.0)
    times = iter([0.0, 100.0])
    monkeypatch.setattr(base.time, 'monotonic', lambda: next(times))
    watch = base._StreamWatch('test', attempt_seconds=50)
    with pytest.raises(base.StreamAttemptTimeout) as error:
        watch.received(len(sse.KEEPALIVE))
    assert error.value.diagnostics['attempt_seconds'] == 100.0


def test_stream_watch_heartbeats_on_byte_ticks(monkeypatch):
    beats = []
    monkeypatch.setattr(base, '_stream_heartbeat', lambda: beats.append(1))
    monkeypatch.setattr(base, 'STREAM_NO_PROGRESS_SECONDS', 1000.0)
    monkeypatch.setattr(base, 'STREAM_HEARTBEAT_SECONDS', 10.0)
    times = iter([0.0, 11.0, 15.0, 22.0])
    monkeypatch.setattr(base.time, 'monotonic', lambda: next(times))
    watch = base._StreamWatch('test', attempt_seconds=1000)
    watch.received(1)
    watch.received(1)
    watch.received(1)
    assert len(beats) == 2


def test_watch_stream_bytes_accepts_a_plain_stream_response():
    class ResponseDouble:
        def __init__(self):
            self.closed = False

        def iter_bytes(self):
            yield sse.KEEPALIVE

        def close(self):
            self.closed = True

    ticks = []
    stream = SimpleNamespace(response=ResponseDouble())
    watch = SimpleNamespace(operation='test', received=ticks.append)
    base._watch_stream_bytes(stream, watch)
    assert list(stream.response.iter_bytes()) == [sse.KEEPALIVE]
    assert ticks == [len(sse.KEEPALIVE)]
    assert stream.response.closed is False


def test_keepalive_only_stream_trips_the_no_progress_guard(monkeypatch):
    monkeypatch.setattr(base, 'STREAM_NO_PROGRESS_SECONDS', -1.0)
    bodies = []

    def handler(_request):
        body = sse.ChunkedBody([sse.KEEPALIVE] * 5)
        bodies.append(body)
        return sse.chunked([], body=body)

    install(monkeypatch, handler)
    with pytest.raises(base.StreamNoProgress) as error:
        base._stream_response(request(), client=base.client, operation='test',
                              attempt_seconds=100)
    assert error.value.diagnostics['byte_ticks'] == 1
    assert error.value.diagnostics['bytes_received'] == len(sse.KEEPALIVE)
    assert error.value.diagnostics['events'] == 0
    assert 'without semantic events' in str(error.value)
    assert bodies[0].closed


def test_keepalives_between_deltas_still_complete(monkeypatch):
    chunks = [sse.frame(event) for event in sse.message_deltas(['a', 'b'])]
    chunks.insert(2, sse.KEEPALIVE)
    bodies = []

    def handler(_request):
        body = sse.ChunkedBody(chunks)
        bodies.append(body)
        return sse.chunked([], body=body)

    install(monkeypatch, handler)
    result = base._stream_response(request(), client=base.client, operation='test',
                                   attempt_seconds=100)
    assert result.output_text == 'ab'
    assert bodies[0].closed


def test_stream_without_a_patchable_response_keeps_the_event_guard(monkeypatch, caplog):
    events = [_event('response.created'),
              _event('response.output_text.delta', delta='x'),
              _event('response.completed')]
    with caplog.at_level('WARNING', logger=base.logger.name):
        assert base._stream_response(request(), client=_FakeClient(events, final='done'),
                                     operation='test', attempt_seconds=100) == 'done'
    assert 'stream_watchdog_unavailable' in caplog.text


def test_empty_text_deltas_do_not_reset_the_no_progress_watchdog(monkeypatch):
    monkeypatch.setattr(base, 'STREAM_NO_PROGRESS_SECONDS', 10.0)
    events = [_event('response.created'),
              _event('response.output_text.delta', delta=''),
              _event('response.output_text.delta', delta=''),
              _event('response.output_text.delta', delta='')]
    times = iter([0.0, 0.0, 1.0, 20.0])
    monkeypatch.setattr(base.time, 'monotonic', lambda: next(times))
    with pytest.raises(base.StreamNoProgress) as error:
        base._stream_response({'model': 'gpt-6-luna'}, client=_FakeClient(events),
                              operation='test', attempt_seconds=100)
    assert error.value.diagnostics['empty_delta_events'] == 2
    assert error.value.diagnostics['events'] == 3


def test_non_empty_output_delta_counts_as_progress(monkeypatch):
    events = [_event('response.created'),
              _event('response.output_text.delta', delta='x'),
              _event('response.completed')]
    times = iter([0.0, 0.0, 5.0, 6.0])
    monkeypatch.setattr(base.time, 'monotonic', lambda: next(times))
    client = _FakeClient(events, final='finished')
    assert base._stream_response({'model': 'gpt-6-luna'}, client=client,
                                 operation='test', attempt_seconds=100) == 'finished'


def test_absolute_attempt_deadline_raises(monkeypatch):
    events = [_event('response.created'),
              _event('response.output_text.delta', delta='x'),
              _event('response.output_text.delta', delta='y')]
    times = iter([0.0, 0.0, 10.0, 20.0])
    monkeypatch.setattr(base.time, 'monotonic', lambda: next(times))
    with pytest.raises(base.StreamAttemptTimeout) as error:
        base._stream_response({'model': 'gpt-6-luna'}, client=_FakeClient(events),
                              operation='test', attempt_seconds=15)
    assert error.value.diagnostics['attempt_seconds'] == 20.0


def test_operation_deadline_stops_retries(monkeypatch):
    monkeypatch.setattr(base, 'sleep', lambda seconds: None)
    times = iter([0.0, 0.0, 6.0])
    monkeypatch.setattr(base.time, 'monotonic', lambda: next(times))
    calls = []

    def request():
        calls.append(1)
        raise base.StreamNoProgress('stalled')

    with pytest.raises(base.ProviderDeadlineExceeded) as error:
        base._responses_with_retries(model='gpt-6-luna', operation='test',
                                     request=request, extract=lambda response: response,
                                     attempt_seconds=1, operation_seconds=5)
    assert len(calls) == 1
    assert error.value.operation == 'test' and error.value.attempts == 1


def test_structured_output_deltas_publish_counters(monkeypatch):
    from backend.util import live_progress
    captured = []
    monkeypatch.setattr(live_progress, 'activity',
                        lambda kind, amount, label=None: captured.append((kind, amount, label)))
    base._stream_progress(_event('response.output_text.delta', delta='{"verdict": 1}'), Verdict)
    base._stream_progress(_event('response.function_call_arguments.delta', delta='{}'), Verdict)
    assert captured == [('output', 14, 'Writing document'),
                        ('arguments', 2, 'Preparing tool call')]


def test_writer_response_models_use_the_writer_budget():
    from backend.util.document_drafts import MarkdownDraftResult, MarkdownRevisionResult
    writer = (base.PROVIDER_WRITER_ATTEMPT_SECONDS, base.PROVIDER_WRITER_OPERATION_SECONDS)
    assert base._provider_budget(MarkdownDraftResult) == writer
    assert base._provider_budget(MarkdownRevisionResult) == writer
    assert base._provider_budget(Verdict) == (base.PROVIDER_ATTEMPT_SECONDS,
                                               base.PROVIDER_OPERATION_SECONDS)


def test_review_diagnostics_capture_invalid_stream_output_without_hidden_reasoning(monkeypatch):
    calls = []
    install(monkeypatch, lambda request: calls.append(1) or sse.response(sse.message_deltas(['{"verdict":', '42}'])))
    diagnostics = {}
    assert base.chat_completion_parse('Check this.', Verdict, model='gpt-6-luna', reasoning_effort=None,
                                     diagnostics=diagnostics, retry_invalid_output=False) is None
    assert len(calls) == 1
    attempt, = diagnostics['provider_attempts']
    assert attempt['output_text'] == '{"verdict":42}'
    assert attempt['exception_type'] == 'ValidationError'
    assert attempt['issues'][0]['loc'] == ('verdict',)
    assert 'encrypted_content' not in str(diagnostics)


def test_review_diagnostics_exclude_reasoning_from_completed_responses(monkeypatch):
    install(monkeypatch, lambda request: sse.response(sse.completed([
        sse.reasoning_item('DO_NOT_RETAIN'), sse.message_item('{"verdict":"ok"}')])))
    diagnostics = {}
    assert base.chat_completion_parse('Check this.', Verdict, model='gpt-6-luna', reasoning_effort=None,
                                      diagnostics=diagnostics, retry_invalid_output=False).verdict == 'ok'
    assert 'DO_NOT_RETAIN' not in str(diagnostics)
    assert diagnostics['provider_attempts'][0]['response_id'] == 'resp_offline'


@pytest.mark.parametrize(('materials', 'basis'), [
    ([{'artifact_id': 'upload-source-a'}, {'artifact_id': 'passage-source-b'}], 'original_source'),
    ([], 'draft_structure'),
    ([{'artifact_id': 'x' * 16000}], 'assignment'),
])
def test_dynamic_review_schema_runs_through_actual_sdk_decoding(monkeypatch, materials, basis):
    import json
    from backend.util.draft_review import _response_model
    schema, constrained = _response_model(materials)
    value = {'delivery': 'draft', 'summary': 'Checked.', 'findings': [{
        'previous_finding_id': None, 'issue': 'Timing', 'draft_excerpt': 'Started at 09:42.',
        'basis': basis, 'assignment_excerpt': 'Check the saved work.' if basis == 'assignment' else None,
        'evidence_ids': ['upload-source-a'] if basis == 'original_source' else [], 'outcome': 'supported',
        'explanation': 'The original record confirms this.', 'missing_evidence': None}], 'plan_dispositions': []}
    seen = []
    def handler(request):
        seen.append(json.loads(request.content))
        return sse.response(sse.completed([sse.message_item(json.dumps(value))]))
    install(monkeypatch, handler)
    result = base.chat_completion_parse('Check the saved work.', schema, model='gpt-6-luna', reasoning_effort=None,
                                       diagnostics={}, retry_invalid_output=False)
    assert result.findings[0].basis == basis
    properties = seen[0]['text']['format']['schema']['$defs']['ReviewFinding']['properties']
    if basis == 'original_source':
        assert constrained and result.findings[0].evidence_ids == ['upload-source-a']
        assert properties['evidence_ids']['items']['enum'] == ['passage-source-b', 'upload-source-a']
    elif basis == 'draft_structure':
        assert constrained and properties['evidence_ids']['maxItems'] == 0
    else:
        assert not constrained and 'enum' not in properties['evidence_ids']['items']
