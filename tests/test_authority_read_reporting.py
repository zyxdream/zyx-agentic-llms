"""Reader reporting distinguishes cached acquisition, returned text and matching."""
import copy
import pytest

from backend.domains.legal import authority_research as research
from backend.domains.legal import authority_sources as sources
from tests.test_authority_research import add_web_source, ops, read_args, record
from tests.test_agent_controller import agent
from tests.test_document_preparation import app


def test_phrase_miss_caches_text_for_direct_read_and_deliberate_rereading(ops, monkeypatch):
    rid, sid = add_web_source(ops, monkeypatch)
    body = 'Readable opinion. ' * 2000
    calls = []

    def fetch(*args, **kwargs):
        calls.append(1)
        return {'status': 'read', 'text': body}

    monkeypatch.setattr(sources, 'fetch_source', fetch)
    miss = research.read(ops, read_args(rid, sid, query='Absent quotation'))
    assert miss['read_status'] == 'no_phrase_match' and miss['match_found'] is False
    assert miss['text_origin'] == 'retrieved'
    assert miss['reading_progress'] == {
        'status': 'not_started', 'total_characters': len(body),
        'unique_returned_characters': 0, 'remaining_characters': len(body),
        'overlap_with_previous_characters': 0, 'first_unreturned_start': 0}
    before = record(miss['research_id'])
    first = research.read(ops, read_args(miss['research_id'], sid))
    assert first['read_status'] == 'passage_returned' and first['match_found'] is None
    assert first['text_origin'] == 'saved_text'
    assert first['reading_progress']['unique_returned_characters'] == research.PAGE_CHARACTERS
    assert first['reading_progress']['first_unreturned_start'] == first['next_start']
    again = research.read(ops, read_args(first['research_id'], sid))
    assert again['text'] == first['text']
    assert again['reading_progress']['overlap_with_previous_characters'] == research.PAGE_CHARACTERS
    assert again['reading_progress']['unique_returned_characters'] == research.PAGE_CHARACTERS
    assert calls == [1] and record(miss['research_id']) == before
    saved = record(again['passage_artifact_id'])
    for key in ('read_status', 'text_origin', 'reading_progress', 'match_found'):
        assert saved[key] == again[key]


def test_out_of_order_overlapping_reads_and_end_do_not_inflate_progress(ops, monkeypatch):
    rid, sid = add_web_source(ops, monkeypatch)
    body = 'x' * 25000
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: {
        'status': 'read', 'text': body, 'extraction_complete': False, 'unreadable_pages': [8]})
    late = research.read(ops, read_args(rid, sid, start=13000))
    assert late['reading_progress']['first_unreturned_start'] == 0
    first = research.read(ops, read_args(late['research_id'], sid))
    assert first['reading_progress']['unique_returned_characters'] == 24000
    assert first['reading_progress']['first_unreturned_start'] == 12000
    bridge = research.read(ops, read_args(first['research_id'], sid, start=11000))
    assert bridge['reading_progress'] == {
        'status': 'complete', 'total_characters': 25000, 'unique_returned_characters': 25000,
        'remaining_characters': 0, 'overlap_with_previous_characters': 11000,
        'first_unreturned_start': None}
    assert record(bridge['research_id'])['sources'][0]['extraction_complete'] is False
    end = research.read(ops, read_args(bridge['research_id'], sid, query='x', start=len(body)))
    assert end['read_status'] == 'end_of_source' and end['match_found'] is None
    assert end['reading_progress']['unique_returned_characters'] == 25000
    assert end['reading_progress']['overlap_with_previous_characters'] == 0
    assert 'passage_artifact_id' not in end


@pytest.mark.parametrize('status,expected', [
    ('metadata', 'selection_required'), ('invalid_selection', 'selection_required'),
    ('unavailable', 'source_unavailable')])
def test_nonreading_results_are_explicit(ops, monkeypatch, status, expected):
    rid, sid = add_web_source(ops, monkeypatch)
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: {
        'status': status, 'opinions': [], 'error': 'Choose another source or opinion.'})
    result = research.read(ops, read_args(rid, sid, query='a phrase'))
    assert result['read_status'] == expected
    assert result['text_origin'] == 'unavailable' and result['match_found'] is None
    assert result['reading_progress']['status'] == 'unknown'
    assert 'passage_artifact_id' not in result


def test_historical_progress_resolves_cache_and_preserves_artifacts(ops, monkeypatch):
    rid, sid = add_web_source(ops, monkeypatch)
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: {'status': 'read', 'text': 'a' * 20000})
    first = research.read(ops, read_args(rid, sid))
    legacy = record(first['passage_artifact_id'])
    for key in ('text_sha256', 'reading_progress', 'read_status', 'text_origin'):
        legacy.pop(key)
    legacy['match_found'] = True
    legacy_id = ops.save(research.SOURCE_KIND, legacy)
    previous = record(first['research_id'])
    previous['sources'][0]['reads'] = [{'artifact_id': legacy_id}]
    previous['sources'][0]['passage_artifact_ids'] = [legacy_id]
    historical_id = research._persist(ops, previous, first['research_id'])
    before = copy.deepcopy(record(legacy_id))
    result = research.read(ops, read_args(historical_id, sid, start=12000))
    assert result['reading_progress']['status'] == 'complete'
    assert record(legacy_id) == before and result['match_found'] is None


@pytest.mark.parametrize('change', ['missing', 'version', 'opinion'])
def test_progress_does_not_combine_unavailable_or_different_source_text(ops, monkeypatch, change):
    rid, sid = add_web_source(ops, monkeypatch)
    body = 'A' * 20000
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: {'status': 'read', 'text': body})
    first = research.read(ops, read_args(rid, sid))
    source = record(first['research_id'])['sources'][0]
    fetched = record(first['source_artifact_id'])
    if change == 'missing':
        source['reads'].append({'artifact_id': 'missing-passage'})
    elif change == 'version':
        # Provider response hashes need not identify the canonical extracted text.
        fetched['text'] = 'B' * len(body)
    else:
        fetched['opinion_id'] = 99
    progress = research._reading_progress(ops, source, fetched)
    assert progress['status'] == ('unknown' if change == 'missing' else 'not_started')
    assert progress['unique_returned_characters'] == (None if change == 'missing' else 0)
