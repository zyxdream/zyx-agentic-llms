"""Saved structure availability is separate from extraction and interpretation."""
import copy
import json

import pytest

from backend.util.attachment_parser import manifest_from_blocks
from backend.util.source_capabilities import location_capabilities
from backend.util import agent_catalogue, scoped_retrieval
from tests.test_agent_controller import agent, call, tick
from tests.test_document_preparation import app


def manifest(items, format='pdf', gaps=None):
    value = manifest_from_blocks(items, gaps=gaps)
    value.update(source_format=format, structure={})
    return value


def loc(kind, value, part=None):
    return dict(file_id='a', kind=kind, value=value, part=part)


def test_native_pages_labels_and_extraction_gaps_are_independent():
    value = manifest([{'text': 'OCR text', 'page': 1}, {'text': 'Native text', 'page': 2}])
    value['structure']['pages'] = [{'page': 1, 'page_label': 'i'}, {'page': 2, 'page_label': '1'}]
    cap = location_capabilities(value)
    assert cap['pdf_page'] == {'status': 'available', 'count': 2}
    assert cap['page_label'] == {'status': 'available', 'count': 2}
    assert cap['document_paragraph']['status'] == 'unavailable'
    value['extraction']['status'] = 'partial'
    value['extraction']['gaps'] = [{'code': 'unreadable_page', 'page': 3}]
    cap = location_capabilities(value)
    assert cap['pdf_page'] == {'status': 'partial', 'count': 2}
    assert cap['document_paragraph']['status'] == 'unavailable'


def test_docx_mixed_numbering_tables_and_duplicate_headings():
    value = manifest([{'text': 'A', 'heading': 'Terms', 'part': 'body',
                       'numbering': {'status': 'resolved', 'label': '1.'}},
                      {'text': 'B', 'heading': 'Terms', 'part': 'body',
                       'numbering': {'status': 'unresolved'}},
                      {'text': 'Cell', 'part': 'body', 'table_id': 't1', 'cell_id': 'c1'}], 'docx')
    value['structure']['tables'] = [{'id': 't1'}]
    cap = location_capabilities(value)
    assert cap['document_paragraph'] == {'status': 'partial', 'count': 1}
    assert cap['heading'] == {'status': 'available', 'count': 2}
    assert cap['docx_table'] == {'status': 'available', 'count': 1}
    assert scoped_retrieval.resolve_location(value, loc('heading', 'Terms'))['reason'] == 'multiple_location_candidates'
    assert scoped_retrieval.resolve_location(value, loc('heading', 'Terms', 'footnotes'))['reason'] == 'part_not_recorded'


@pytest.mark.parametrize('format', ['txt', 'doc'])
def test_text_and_legacy_doc_do_not_invent_indexes(format):
    value = manifest([{'text': '59. TERMS\nPayment terms.', 'paragraph': 59}], format)
    assert location_capabilities(value)['document_paragraph']['status'] == 'unavailable'
    assert location_capabilities(value)['block']['count'] == 1


def test_historical_inferred_structure_stays_unknown_and_unmodified():
    value = manifest_from_blocks([{'text': '59. TERMS', 'paragraph': 59, 'heading': 'TERMS'}])
    value['parser_version'] = 'attachment-blocks-v3'
    before = copy.deepcopy(value)
    assert location_capabilities(value)['heading']['status'] == 'unknown'
    assert location_capabilities(value)['document_paragraph']['status'] == 'unknown'
    assert scoped_retrieval.resolve_location(value, loc('heading', 'TERMS'))['reason'] == 'location_index_unknown'
    assert value == before


def test_partial_unresolved_numbering_does_not_claim_absence():
    value = manifest([{'text': 'A', 'numbering': {'status': 'unresolved'}}], 'docx')
    assert location_capabilities(value)['document_paragraph'] == {'status': 'partial', 'count': 0}
    outcome = scoped_retrieval.resolve_location(value, loc('document_paragraph', '1'))
    assert outcome['reason'] == 'location_value_unresolved'
    assert 'does not establish absence' in outcome['message']


def test_capabilities_survive_compact_project_and_earlier_cards(monkeypatch):
    from tests.test_agent_catalogue import card
    cards = [card('project', 'matter', False), card('prior', 'chat', False)]
    for c in cards:
        c['location_capabilities'] = location_capabilities(manifest([{'text': 'Text'}], 'txt'))
    monkeypatch.setattr(agent_catalogue, 'documents', lambda row: cards)
    sections = agent_catalogue.document_sections(object())
    assert sections['project_documents'][0]['location_capabilities'] == cards[0]['location_capabilities']
    assert sections['earlier_chat_documents'][0]['location_capabilities'] == cards[1]['location_capabilities']


def test_capabilities_in_actual_context_and_unresolved_recovery_handoff(agent, monkeypatch):
    """Prove plumbing, not model intelligence: a double chooses gap-specific recovery."""
    uid = json.loads(agent.data_json)['document_snapshot']['files'][0]['file_id']
    requests = []
    def model(payload):
        requests.append(payload)
        if len(requests) == 1:
            assert 'location_capabilities' in json.dumps(payload['input'])
            return call('search_sources', dict(action='new', file_ids=[uid], requests=[dict(
                request_id='part', question='Read paragraph 59.', query_candidates=['contract'], exact_phrase=None,
                locations=[dict(file_id=uid, kind='document_paragraph', value='59', part=None)],
                location_use='restrict')], continuation_id=None), call_id='first')
        observation = next(x for x in reversed(payload['input']) if x.get('type') == 'function_call_output')
        result = json.loads(observation['output'])
        assert result['results'] == [] and not result['execution']['requested_scope_searched']
        assert result['requests'][0]['location_outcomes'][0]['reason'] == 'location_index_unknown'
        return call('search_sources', dict(action='new', file_ids=[uid], requests=[dict(
            request_id='discover', question='Locate candidate text for inspection.', query_candidates=['middle event'],
            exact_phrase=None, locations=[], location_use='none')], continuation_id=None), call_id='second')
    monkeypatch.setattr('backend.ai.base.responses_completion', model)
    for _ in range(4):
        assert tick(agent) == {'continued': True}
    assert len(requests) == 2
    from tests.test_agent_controller import last_result
    assert last_result(agent)['results']
    cards = agent_catalogue.documents(agent)
    assert cards[0]['prepared_artifact_id'] == json.loads(agent.data_json)['document_snapshot']['files'][0]['artifact_id']
    assert cards[0]['location_capabilities']['document_paragraph']['status'] == 'unknown'


def test_empty_page_labels_are_not_advertised_as_addressable():
    value = manifest([{'text': 'Text', 'page': 1}])
    value['structure']['pages'] = [{'page': 1, 'page_label': ''}]
    assert location_capabilities(value)['page_label']['status'] == 'unavailable'


def test_historical_capabilities_derive_from_accepted_manifest_without_writing(agent):
    from backend.database import db
    from backend.models import DocumentPreparedArtifact
    snap = json.loads(agent.data_json)['document_snapshot']
    artifact = db.session.get(DocumentPreparedArtifact, snap['files'][0]['artifact_id'])
    value = json.loads(artifact.result_json)
    value.pop('location_capabilities', None)  # Simulate an existing immutable preparation.
    artifact.result_json = json.dumps(value)
    db.session.commit()
    before = (artifact.result_json, artifact.manifest_json)
    cards = agent_catalogue.documents(agent)
    assert cards[0]['location_capabilities']['document_paragraph']['status'] == 'unknown'
    db.session.refresh(artifact)
    assert (artifact.result_json, artifact.manifest_json) == before
