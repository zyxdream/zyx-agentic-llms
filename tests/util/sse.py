"""Offline Responses streaming fixtures.

The SDK accumulates streamed events into a final response, so tests must send a
realistic event sequence: a delta without its output item or content part is
rejected by the accumulator before the final response is reached.
"""
import json

import httpx2
from openai import OpenAI

OFFLINE_API_KEY = 'offline-placeholder'


def client(handler):
    """Build an SDK client whose HTTP transport runs entirely offline."""
    return OpenAI(api_key=OFFLINE_API_KEY, max_retries=0,
                  http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))


def response(events, *, status=200, headers=None):
    return httpx2.Response(status, content=sse(events),
                           headers={'content-type': 'text/event-stream', **(headers or {})})


def sse(events):
    return ''.join('event: {0}\ndata: {1}\n\n'.format(event.get('type', 'message'), json.dumps(event))
                   for event in events).encode()


def payload(output, *, status='completed', usage=None, error=None,
            response_id='resp_offline', model='gpt-6-luna'):
    value = {'id': response_id, 'object': 'response', 'created_at': 1, 'model': model,
             'status': status, 'output': output,
             'usage': usage if usage is not None else {'input_tokens': 3, 'output_tokens': 2, 'total_tokens': 5}}
    if error is not None:
        value['error'] = error
    return value


def message_item(text):
    return {'id': 'msg_1', 'type': 'message', 'role': 'assistant', 'status': 'completed',
            'content': [{'type': 'output_text', 'text': text, 'annotations': []}]}


def function_call_item(name='list_documents', arguments='{}', call_id='call_1'):
    return {'id': 'fc_1', 'type': 'function_call', 'call_id': call_id, 'name': name,
            'arguments': arguments, 'status': 'completed'}


def reasoning_item(encrypted='encrypted-state'):
    return {'id': 'rs_1', 'type': 'reasoning', 'summary': [],
            'encrypted_content': encrypted}


def terminal(events, final, *, terminal_type='response.completed'):
    """Append the terminal event carrying the complete response snapshot."""
    events.append({'type': terminal_type, 'response': final})
    return events


def completed(output, *, status='completed', usage=None, error=None, deltas=()):
    """Created + optional reasoning deltas + terminal event."""
    final = payload(output, status=status, usage=usage, error=error)
    events = [{'type': 'response.created',
               'response': {**final, 'status': 'in_progress', 'output': [], 'usage': None}}]
    for delta in deltas:
        events.append({'type': 'response.reasoning_summary_text.delta', 'item_id': 'rs_1',
                       'output_index': 0, 'summary_index': 0, 'delta': delta})
    return terminal(events, final, terminal_type='response.' + status)


def message_deltas(parts):
    """A realistic message stream so the SDK's accumulator yields every delta."""
    text = ''.join(parts)
    opened = {'id': 'msg_1', 'type': 'message', 'role': 'assistant',
              'status': 'in_progress', 'content': []}
    empty_part = {'type': 'output_text', 'text': '', 'annotations': []}
    full_part = {'type': 'output_text', 'text': text, 'annotations': []}
    done = {'id': 'msg_1', 'type': 'message', 'role': 'assistant',
            'status': 'completed', 'content': [full_part]}
    final = payload([done])
    events = [{'type': 'response.created',
               'response': {**final, 'status': 'in_progress', 'output': [], 'usage': None}},
              {'type': 'response.output_item.added', 'output_index': 0, 'item': opened},
              {'type': 'response.content_part.added', 'item_id': 'msg_1', 'output_index': 0,
               'content_index': 0, 'part': empty_part}]
    for part in parts:
        events.append({'type': 'response.output_text.delta', 'item_id': 'msg_1',
                       'output_index': 0, 'content_index': 0, 'delta': part})
    events += [
        {'type': 'response.output_text.done', 'item_id': 'msg_1', 'output_index': 0,
         'content_index': 0, 'text': text},
        {'type': 'response.content_part.done', 'item_id': 'msg_1', 'output_index': 0,
         'content_index': 0, 'part': full_part},
        {'type': 'response.output_item.done', 'output_index': 0, 'item': done},
        {'type': 'response.completed', 'response': final},
    ]
    return events


def stalled(events=()):
    """An SSE body that ends with a transport read timeout after some events."""
    body = sse(list(events))
    def chunks():
        yield body
        raise httpx2.ReadTimeout('offline idle timeout')
    return chunks


def frame(event):
    """One SSE frame, so tests can interleave frames with transport bytes."""
    return sse([event])


KEEPALIVE = b': keepalive\n\n'


class ChunkedBody(httpx2.SyncByteStream):
    """A streamed body that yields explicit chunks, including SSE comments."""

    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.closed = False

    def __iter__(self):
        for chunk in self.chunks:
            yield chunk

    def close(self):
        self.closed = True


def chunked(chunks, body=None):
    """A streaming SSE response over explicit chunks."""
    body = body if body is not None else ChunkedBody(chunks)
    return httpx2.Response(200, stream=body,
                           headers={'content-type': 'text/event-stream'})
