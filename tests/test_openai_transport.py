"""Exercise real SDK response decoding without external provider requests."""
import gzip
import json
from unittest.mock import Mock

import httpx2 as httpx
from openai import OpenAI

from backend.ai import base
from tests.util import sse


def test_shared_client_negotiates_supported_compression_and_reuses_client(monkeypatch):
    monkeypatch.setattr(base, 'client', None)
    constructor = Mock(return_value=object())
    monkeypatch.setattr(base, 'OpenAI', constructor)
    first = base.get_openai_client()
    assert base.get_openai_client() is first
    constructor.assert_called_once()
    assert constructor.call_args.kwargs['default_headers'] == {'Accept-Encoding': 'gzip, deflate'}
    assert constructor.call_args.kwargs['max_retries'] == 0


def test_unary_escape_hatch_decodes_negotiated_gzip_tool_response(monkeypatch):
    observed = []
    payload = {'id': 'resp_offline', 'object': 'response', 'created_at': 1,
               'model': 'gpt-6-luna', 'status': 'completed',
               'output': [{'id': 'fc_offline', 'type': 'function_call',
                           'call_id': 'call_offline', 'name': 'list_documents',
                           'arguments': '{}', 'status': 'completed'}],
               'usage': {'input_tokens': 8, 'output_tokens': 2, 'total_tokens': 10}}

    def provider(request):
        observed.append(request.headers['accept-encoding'])
        assert observed[-1] == 'gzip, deflate'
        return httpx.Response(200, content=gzip.compress(json.dumps(payload).encode()),
                              headers={'Content-Encoding': 'gzip', 'Content-Type': 'application/json'})

    transport = httpx.Client(transport=httpx.MockTransport(provider))
    monkeypatch.setattr(base, 'client', None)
    monkeypatch.setattr(base, 'OPENAI_STREAMING', False)
    monkeypatch.setattr(base, 'OpenAI', lambda **kwargs: OpenAI(
        **{**kwargs, 'api_key': 'offline-placeholder'}, http_client=transport))
    try:
        counter = {}
        result = base.responses_completion({'model': 'gpt-6-luna', 'input': 'Offline test'},
                                           token_counter=counter)
        assert result is not None
        assert result.output[0].name == 'list_documents'
        assert counter == {'total': 10}
        # Worker-scoped timeout copies must preserve compression negotiation.
        assert base.client.with_options(timeout=None).default_headers['Accept-Encoding'] == 'gzip, deflate'
        assert len(observed) == 1
    finally:
        transport.close()


def test_default_streaming_path_sends_the_same_compression_header(monkeypatch):
    observed = []

    def provider(request):
        observed.append(request.headers['accept-encoding'])
        return httpx.Response(200, content=sse.sse(sse.completed([sse.function_call_item()])),
                              headers={'Content-Type': 'text/event-stream'})

    transport = httpx.Client(transport=httpx.MockTransport(provider))
    monkeypatch.setattr(base, 'client', None)
    monkeypatch.setattr(base, 'OPENAI_STREAMING', True)
    monkeypatch.setattr(base, 'OpenAI', lambda **kwargs: OpenAI(
        **{**kwargs, 'api_key': 'offline-placeholder'}, http_client=transport))
    try:
        result = base.responses_completion({'model': 'gpt-6-luna', 'input': 'Offline test'})
        assert result is not None
        assert result.output[0].name == 'list_documents'
        assert observed == ['gzip, deflate']
    finally:
        transport.close()


def test_malformed_stream_chunk_is_retried(monkeypatch):
    """A truncated provider stream is a transport failure, not a final answer."""
    from types import SimpleNamespace

    monkeypatch.setattr(base, 'sleep', lambda *_: None)
    calls = []

    def request():
        calls.append(1)
        if len(calls) == 1:
            raise json.JSONDecodeError('unexpected end of stream', '', 0)
        return SimpleNamespace(id='resp_retry', status='completed', output=[],
                               output_text='ok', usage=None)

    result = base._responses_with_retries(
        model='deepseek-flash', operation='test', request=request,
        extract=lambda response: response.output_text)
    assert result == 'ok'
    assert len(calls) == 2


def test_schema_validation_failure_is_retried(monkeypatch):
    """A structured response that violates its schema gets one more attempt."""
    from types import SimpleNamespace
    from pydantic import BaseModel

    class Answer(BaseModel):
        colour: str

    monkeypatch.setattr(base, 'sleep', lambda *_: None)
    calls = []

    def request():
        calls.append(1)
        return SimpleNamespace(id='resp_schema', status='completed', output=[],
                               output_text='json text', usage=None)

    def extract(response):
        if len(calls) == 1:
            Answer.model_validate({'colour': 1})  # raises ValidationError
        return Answer(colour='teal')

    result = base._responses_with_retries(
        model='deepseek-flash', operation='test', request=request, extract=extract)
    assert result.colour == 'teal'
    assert len(calls) == 2


def test_unary_review_diagnostics_keep_visible_invalid_json_only(monkeypatch):
    from pydantic import BaseModel
    class Check(BaseModel):
        value: str
    calls = []
    def provider(request):
        calls.append(1)
        return httpx.Response(200, json=sse.payload([
            sse.reasoning_item('UNARY_PRIVATE'), sse.message_item('{"value":42}')]),
            headers={'x-request-id': 'req_offline'})
    monkeypatch.setattr(base, 'client', sse.client(provider))
    monkeypatch.setattr(base, 'OPENAI_STREAMING', False)
    diagnostics = {}
    assert base.chat_completion_parse('Check this.', Check, model='gpt-6-luna', reasoning_effort=None,
                                      diagnostics=diagnostics, retry_invalid_output=False) is None
    assert len(calls) == 1
    attempt, = diagnostics['provider_attempts']
    assert attempt['request_id'] == 'req_offline'
    assert attempt['output_text'] == '{"value":42}'
    assert attempt['exception_type'] == 'ValidationError'
    assert 'UNARY_PRIVATE' not in json.dumps(diagnostics)
