"""Conversation v3: brief plus verbatim recent turns, no older-passage injection."""
import json

from backend.util import conversation_context as cc
from backend.workspace.state import brief_window


def record(index, files=None):
    meta = {'prompt_attachments': files or []}
    return {'id': f'r{index}', 'turn': [f'q{index}', f'a{index}'], 'meta': meta}


def identity_compact(text, budget, **kwargs):
    return text


def test_brief_covers_only_turns_older_than_recent_two(monkeypatch):
    records = [record(0), record(1), record(2)]
    monkeypatch.setattr(cc, 'available_turns', lambda *args, **kwargs: records)
    monkeypatch.setattr(cc, 'compact', identity_compact)
    state = {'conversation_brief': 'summary of turn 0',
             'conversation_brief_through': 'r0'}
    result = cc.build(state, 'query', doc_id=None, model='test')
    assert result['version'] == 3
    assert result['brief'] == 'summary of turn 0'
    assert result['recent'] == [{'user': 'q1', 'assistant': 'a1', 'files': []},
                                {'user': 'q2', 'assistant': 'a2', 'files': []}]
    assert result['brief_through'] == 'r0'
    assert result['older_count'] == 1
    assert result['complete'] is True
    assert 'text' not in result and 'constraints' not in result and 'older' not in result


def test_two_turns_produce_empty_brief_and_no_older_context(monkeypatch):
    records = [record(0), record(1)]
    monkeypatch.setattr(cc, 'available_turns', lambda *args, **kwargs: records)
    monkeypatch.setattr(cc, 'compact', identity_compact)
    result = cc.build({'conversation_brief': '', 'conversation_brief_through': None},
                      'query', doc_id=None, model='test')
    assert result['brief'] == ''
    assert result['recent'] == [{'user': 'q0', 'assistant': 'a0', 'files': []},
                                {'user': 'q1', 'assistant': 'a1', 'files': []}]
    assert result['older_count'] == 0
    assert result['complete'] is True
    assert 'older' not in result


def test_recent_turns_keep_lightweight_file_refs(monkeypatch):
    records = [record(0, [{'file_id': 'f1', 'name': 'contract.pdf'}]),
               record(1, [{'file_id': 'f2', 'name': 'ledger.xlsx'}])]
    monkeypatch.setattr(cc, 'available_turns', lambda *args, **kwargs: records)
    monkeypatch.setattr(cc, 'compact', identity_compact)
    result = cc.build({'conversation_brief': '', 'conversation_brief_through': None},
                      'query', doc_id=None, model='test')
    assert result['recent'][0]['files'] == [{'id': 'f1', 'name': 'contract.pdf'}]
    assert result['recent'][1]['files'] == [{'id': 'f2', 'name': 'ledger.xlsx'}]


def test_stale_brief_is_marked_incomplete(monkeypatch):
    records = [record(0), record(1), record(2)]
    monkeypatch.setattr(cc, 'available_turns', lambda *args, **kwargs: records)
    monkeypatch.setattr(cc, 'compact', identity_compact)
    result = cc.build({'conversation_brief': '', 'conversation_brief_through': None},
                      'query', doc_id=None, model='test')
    assert result['brief'] == ''
    assert result['brief_through'] is None
    assert result['older_count'] == 1
    assert result['complete'] is False


def test_render_supports_v3_and_legacy_payloads():
    legacy = {'text': 'legacy conversation'}
    assert cc.render(legacy) == 'legacy conversation'
    conversation = {'brief': 'older summary',
                    'recent': [{'user': 'q1', 'assistant': 'a1', 'files': [{'id': 'f1'}]},
                               {'user': 'q2', 'assistant': 'a2', 'files': []}]}
    rendered = cc.render(conversation)
    assert '[Conversation brief]\nolder summary' in rendered
    assert '[Recent exchanges]' in rendered
    assert 'User: q1\nAssistant: a1' in rendered
    assert 'User: q2\nAssistant: a2' in rendered
    assert 'Saved constraints' not in rendered


def test_for_request_rebuilds_old_context_version(monkeypatch):
    calls = []

    def build(state, query, **kwargs):
        calls.append((state, query))
        return {'version': 3, 'brief': '', 'recent': [], 'brief_through': None,
                'complete': True, 'older_count': 0,
                'previous_workflow_id': None, 'through': None}

    monkeypatch.setattr(cc, 'build', build)
    data = {'_conversation_context_version': 2,
            '_conversation_context': {'text': 'old shape'},
            '_conversation_basis': {'conversation_brief': '',
                                    'conversation_brief_through': None}}
    result = cc.for_request({}, data, 'query', doc_id=None, model='test')
    assert result['version'] == 3
    assert calls and calls[0][1] == 'query'


def test_for_request_reuses_current_context_version():
    cached = {'version': 3, 'brief': 'cached', 'recent': [], 'brief_through': None,
              'complete': True, 'older_count': 0,
              'previous_workflow_id': None, 'through': None}
    data = {'_conversation_context_version': 3, '_conversation_context': cached}
    assert cc.for_request({}, data, 'query', doc_id=None, model='test') is cached


def test_brief_window_excludes_recent_two_turns():
    assert brief_window(1, 0) == (-2, False)
    assert brief_window(2, 0) == (-1, False)
    assert brief_window(3, 0) == (0, True)
    assert brief_window(4, 1) == (1, True)
    assert brief_window(4, 2) == (1, False)
