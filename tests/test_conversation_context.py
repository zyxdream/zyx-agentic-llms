"""Conversation v2 structure: strict brief/recent separation and legacy rendering."""
import json

from backend.util import conversation_context as cc
from backend.workspace.state import brief_window


def record(index):
    return {'id': f'r{index}', 'turn': [f'q{index}', f'a{index}'], 'meta': {}}


def identity_compact(text, budget, **kwargs):
    return text


def test_brief_covers_only_turns_older_than_recent_two(monkeypatch):
    records = [record(0), record(1), record(2)]
    monkeypatch.setattr(cc, 'available_turns', lambda *args, **kwargs: records)
    monkeypatch.setattr(cc, 'compact', identity_compact)
    monkeypatch.setattr(cc, 'older_passages', lambda *args, **kwargs: 'unexpected')
    state = {'conversation_brief': 'summary of turn 0',
             'constraints': {'tone': 'neutral'},
             'conversation_brief_through': 'r0'}
    result = cc.build(state, 'query', doc_id=None, model='test')
    assert result['version'] == 2
    assert result['brief'] == 'summary of turn 0'
    assert result['recent'] == [{'user': 'q1', 'assistant': 'a1'},
                                {'user': 'q2', 'assistant': 'a2'}]
    assert result['older'] == ''
    assert 'text' not in result


def test_two_turns_produce_empty_brief_and_older(monkeypatch):
    records = [record(0), record(1)]
    monkeypatch.setattr(cc, 'available_turns', lambda *args, **kwargs: records)
    monkeypatch.setattr(cc, 'compact', identity_compact)
    monkeypatch.setattr(cc, 'older_passages', lambda *args, **kwargs: 'unexpected')
    result = cc.build({'conversation_brief': '', 'constraints': {},
                       'conversation_brief_through': None}, 'query', doc_id=None, model='test')
    assert result['brief'] == ''
    assert result['older'] == ''
    assert result['recent'] == [{'user': 'q0', 'assistant': 'a0'},
                                {'user': 'q1', 'assistant': 'a1'}]


def test_older_fallback_only_covers_uncovered_older_turns(monkeypatch):
    records = [record(0), record(1), record(2)]
    monkeypatch.setattr(cc, 'available_turns', lambda *args, **kwargs: records)
    monkeypatch.setattr(cc, 'compact', identity_compact)
    calls = []

    def older(query, history, **kwargs):
        calls.append(history)
        return 'older passage'

    monkeypatch.setattr(cc, 'older_passages', older)
    result = cc.build({'conversation_brief': 'summary of turn 0',
                       'constraints': {}, 'conversation_brief_through': 'r0'},
                      'query', doc_id=None, model='test')
    assert calls == []
    assert result['older'] == ''


def test_render_supports_v2_and_legacy_payloads():
    legacy = {'text': 'legacy conversation'}
    assert cc.render(legacy) == 'legacy conversation'
    conversation = {'brief': 'older summary', 'constraints': {'tone': 'neutral'},
                    'recent': [{'user': 'q1', 'assistant': 'a1'},
                               {'user': 'q2', 'assistant': 'a2'}],
                    'older': 'older passage'}
    rendered = cc.render(conversation)
    assert '[Conversation brief]\nolder summary' in rendered
    assert '[Saved constraints]' in rendered and 'neutral' in rendered
    assert '[Recent exchanges]' in rendered
    assert 'User: q1\nAssistant: a1' in rendered
    assert 'User: q2\nAssistant: a2' in rendered
    assert '[Older context]\nolder passage' in rendered


def test_brief_window_excludes_recent_two_turns():
    assert brief_window(1, 0) == (-2, False)
    assert brief_window(2, 0) == (-1, False)
    assert brief_window(3, 0) == (0, True)
    assert brief_window(4, 1) == (1, True)
    assert brief_window(4, 2) == (1, False)


def test_for_request_rebuilds_old_context_version(monkeypatch):
    calls = []
    def build(state, query, **kwargs):
        calls.append((state, query))
        return {'version': 2, 'brief': '', 'constraints': {}, 'recent': [],
                'older': '', 'previous_workflow_id': None, 'through': None}
    monkeypatch.setattr(cc, 'build', build)
    data = {'_conversation_context_version': 1,
            '_conversation_context': {'text': 'old shape'},
            '_conversation_basis': {'conversation_brief': '', 'constraints': {},
                                    'conversation_brief_through': None}}
    result = cc.for_request({}, data, 'query', doc_id=None, model='test')
    assert result['version'] == 2
    assert calls and calls[0][1] == 'query'


def test_for_request_reuses_current_context_version():
    cached = {'version': 2, 'brief': 'cached', 'constraints': {}, 'recent': [],
              'older': '', 'previous_workflow_id': None, 'through': None}
    data = {'_conversation_context_version': 2, '_conversation_context': cached}
    assert cc.for_request({}, data, 'query', doc_id=None, model='test') is cached


def test_older_fallback_receives_only_uncovered_older_turns(monkeypatch):
    records = [record(0), record(1), record(2), record(3)]
    monkeypatch.setattr(cc, 'available_turns', lambda *args, **kwargs: records)
    monkeypatch.setattr(cc, 'compact', identity_compact)
    calls = []

    def older(query, history, **kwargs):
        calls.append(history)
        return 'older passage'

    monkeypatch.setattr(cc, 'older_passages', older)
    result = cc.build({'conversation_brief': 'summary of turn 0',
                       'constraints': {}, 'conversation_brief_through': 'r0'},
                      'query', doc_id=None, model='test')
    assert calls == [[('q1', 'a1')]]
    assert result['older'] == 'older passage'
    assert result['recent'] == [{'user': 'q2', 'assistant': 'a2'},
                                {'user': 'q3', 'assistant': 'a3'}]


def test_legacy_brief_covering_recent_turns_is_dropped(monkeypatch):
    records = [record(0), record(1), record(2)]
    monkeypatch.setattr(cc, 'available_turns', lambda *args, **kwargs: records)
    monkeypatch.setattr(cc, 'compact', identity_compact)
    monkeypatch.setattr(cc, 'older_passages', lambda *args, **kwargs: '')
    result = cc.build({'conversation_brief': 'legacy cumulative brief',
                       'constraints': {}, 'conversation_brief_through': 'r2'},
                      'query', doc_id=None, model='test')
    assert result['brief'] == ''
