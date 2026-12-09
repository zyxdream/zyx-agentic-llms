"""Streamed provider transport: idle-timeout retry, parsing and heartbeats."""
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
