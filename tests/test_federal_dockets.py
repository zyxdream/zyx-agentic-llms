"""Federal archive retrieval: real routing/extraction, offline HTTP boundaries."""
import copy
import hashlib
import json

import pytest
import requests

from backend.domains.legal import authority_sources as sources, federal_dockets as dockets
from backend.util.workspace_service import WorkflowStopped
from tests.test_agent_controller import agent, operation, last_result, tick, state
from tests.test_document_preparation import app


def target(**changes):
    return {'court_id': 'dcd', 'docket_number': '1:25-cv-00421', 'docket_id': None,
            'entry_number': 17, 'attachment_number': None, 'cursor': None, **changes}


def case(**changes):
    return {'id': 420, 'court': sources.API_BASE + 'courts/dcd/',
            'case_name': 'Example v. Agency', 'docket_number': '1:25-cv-00421',
            'absolute_url': '/docket/420/example-v-agency/', **changes}


def document(**changes):
    return {'id': 91, 'docket_entry': sources.API_BASE + 'docket-entries/81/',
            'document_number': '17', 'attachment_number': None, 'description': 'Order',
            'absolute_url': '/docket/420/17/example-v-agency/', 'is_available': True,
            'filepath_local': 'recap/example/order.pdf', **changes}


def entry(**changes):
    return {'id': 81, 'docket': sources.API_BASE + 'dockets/420/', 'entry_number': 17,
            'date_filed': '2025-02-03', 'description': 'Order granting limited relief.',
            'recap_documents': [document()], **changes}


def page(rows, next_url=None):
    return {'results': rows, 'next': next_url, 'count': len(rows)}


@pytest.fixture
def archive(monkeypatch):
    queued, calls = [], []

    def request(method, path, *, params=None, check_execution=None):
        assert method == 'GET'
        assert path.split('/')[0] in {'courts', 'dockets', 'docket-entries', 'recap-documents'}
        calls.append((path, copy.deepcopy(params)))
        if check_execution:
            check_execution()
        assert queued, f'Unexpected archive request: {path}'
        expected_path, response = queued.pop(0)
        assert path == expected_path
        if isinstance(response, Exception):
            raise response
        body = json.dumps(response, sort_keys=True).encode()
        return copy.deepcopy(response), hashlib.sha256(body).hexdigest()

    monkeypatch.setattr(sources, '_api_json', request)
    return queued, calls


def queue_lookup(archive, *, cases=None, entries=None, case_next=None, entry_next=None):
    queued, _ = archive
    queued.extend([
        ('courts/dcd/', {'id': 'dcd', 'jurisdiction': 'FD'}),
        ('dockets/', page([case()] if cases is None else cases, case_next)),
    ])
    if cases is None or cases == [case()]:
        queued.append(('docket-entries/', page([entry()] if entries is None else entries, entry_next)))


def test_exact_entry_preserves_all_attachments_without_reading_or_purchasing(archive):
    attachments = [document(), document(id=92, attachment_number=1, description='Exhibit')]
    queue_lookup(archive, entries=[entry(recap_documents=attachments)])
    result = dockets.lookup(target())
    assert result['outcome'] == 'entry_found' and result['error'] is None
    assert result['selected_docket']['case_name'] == 'Example v. Agency'
    assert [r['docket_document']['document_id'] for r in result['results']] == [91, 92]
    assert all('text' not in r for r in result['results'])
    assert result['entries'][0]['description'] == 'Order granting limited relief.'
    assert archive[1][-1][1]['entry_number'] == 17
    assert len(result['archive_responses']) == 3 and not archive[0]


@pytest.mark.parametrize('cases', [
    [case(court=sources.API_BASE + 'courts/cand/')],
    [case(docket_number='1:25-cv-00422')],
    [case(), case(id=421)],
])
def test_wrong_court_near_number_and_multiple_cases_require_selection(archive, cases):
    queue_lookup(archive, cases=cases)
    result = dockets.lookup(target())
    assert result['outcome'] == 'selection_required'
    assert result['docket_candidates'] and not result['results']
    assert len(archive[1]) == 2


def test_selected_id_is_checked_against_court_and_case_number(archive):
    archive[0].extend([('courts/dcd/', {'id': 'dcd', 'jurisdiction': 'FD'}),
                       ('dockets/420/', case(docket_number='1:25-cv-00422'))])
    assert dockets.lookup(target(docket_id=420))['outcome'] == 'selection_required'
    assert len(archive[1]) == 2


def test_case_page_with_more_results_does_not_claim_a_unique_case(archive):
    queue_lookup(archive, cases=[case()], case_next=sources.API_BASE + 'dockets/?cursor=cases2')
    archive[0].pop()  # No entry request is permitted before selection/continuation.
    result = dockets.lookup(target())
    assert result['outcome'] == 'selection_required' and result['has_more']
    assert result['next_docket_target']['docket_id'] is None
    assert result['next_docket_target']['cursor'] == 'cases2'


def test_unknown_entry_and_continuation_are_bounded_and_preserve_target(archive):
    queue_lookup(archive, entry_next=sources.API_BASE + 'docket-entries/?cursor=entries2')
    first = dockets.lookup(target(entry_number=None))
    continuation = first['next_docket_target']
    assert continuation == target(entry_number=None, docket_id=420, cursor='entries2')
    assert archive[1][-1][1] == {'docket': 420, 'page_size': 20, 'order_by': '-date_filed,-entry_number',
                                'omit': 'recap_documents__plain_text'}
    assert not archive[0]  # No automatic second page.
    archive[0].extend([('courts/dcd/', {'id': 'dcd', 'jurisdiction': 'FD'}),
                       ('dockets/420/', case()), ('docket-entries/', page([entry(entry_number=16)]))])
    second = dockets.lookup(continuation)
    assert second['entries'][0]['entry_number'] == 16 and not second['has_more']
    assert archive[1][-1][1]['cursor'] == 'entries2'


def test_date_sorted_numbered_page_continuation_uses_the_same_target(archive):
    queue_lookup(archive, entry_next=sources.API_BASE + 'docket-entries/?page=2&docket=999')
    result = dockets.lookup(target(entry_number=None))
    assert result['next_docket_target'] == target(entry_number=None, docket_id=420, cursor='page:2')
    archive[0].extend([('courts/dcd/', {'id': 'dcd', 'jurisdiction': 'FD'}),
                       ('dockets/420/', case()), ('docket-entries/', page([entry(entry_number=16)]))])
    result = dockets.lookup(result['next_docket_target'])
    assert result['outcome'] == 'entry_found'
    assert archive[1][-1][1]['page'] == 2 and archive[1][-1][1]['docket'] == 420
    assert 'cursor' not in archive[1][-1][1]


@pytest.mark.parametrize('next_url', [
    'https://attacker.example/api/rest/v4/docket-entries/?cursor=x',
    sources.API_BASE + 'recap-fetch/?cursor=x',
    sources.API_BASE + 'docket-entries/?page=2&cursor=x',
])
def test_unsafe_or_unsupported_continuation_is_retained_as_failure(archive, next_url):
    queue_lookup(archive, entry_next=next_url)
    result = dockets.lookup(target())
    assert result['outcome'] == 'retrieval_failed' and result['error']
    assert result['archive_responses'][-1]['payload']['next'] == next_url
    assert not result['results']


@pytest.mark.parametrize('changes', [
    {'recap_documents': []},
    {'recap_documents': [document(is_available=False)]},
])
def test_metadata_only_is_a_successful_limited_outcome(archive, changes):
    queue_lookup(archive, entries=[entry(**changes)])
    result = dockets.lookup(target())
    assert result['outcome'] == 'metadata_only' and result['error'] is None
    assert result['entries'] and not any('text' in row for row in result['results'])


def test_attachment_filter_does_not_select_main_or_another_attachment(archive):
    queue_lookup(archive, entries=[entry(recap_documents=[document(), document(id=92, attachment_number=2)])])
    result = dockets.lookup(target(attachment_number=2))
    assert [r['docket_document']['document_id'] for r in result['results']] == [92]


def test_absent_case_and_entry_do_not_establish_filing_absence(archive):
    queue_lookup(archive, cases=[])
    missing = dockets.lookup(target())
    assert missing['outcome'] == 'not_found_in_archive' and missing['error'] is None
    assert 'does not establish absence' in missing['message']
    queue_lookup(archive, entries=[])
    assert dockets.lookup(target())['outcome'] == 'not_found_in_archive'


@pytest.mark.parametrize('status', [401, 403, 404, 429, 503])
def test_http_failure_preserves_status_and_retry_after(archive, status):
    archive[0].append(('courts/dcd/', sources.SourceUnavailable('Archive request failed.',
        http_status=status, retry_after='30' if status == 429 else None)))
    result = dockets.lookup(target())
    assert result['outcome'] == 'retrieval_failed' and result['http_status'] == status
    assert result['retryable'] is (status in {429, 503})
    assert result['retry_after'] == ('30' if status == 429 else None)


@pytest.mark.parametrize('failure', [requests.Timeout('deadline'), None, [], {'wrong': []}])
def test_timeout_and_malformed_pages_are_retrieval_failures(archive, failure):
    archive[0].extend([('courts/dcd/', {'id': 'dcd', 'jurisdiction': 'FD'}), ('dockets/', failure)])
    result = dockets.lookup(target())
    assert result['outcome'] == 'retrieval_failed' and not result['results']


def test_state_and_supreme_court_routes_stay_separate(archive):
    assert dockets.lookup(target(court_id='scotus'))['outcome'] == 'unsupported_source'
    assert not archive[1]
    archive[0].append(('courts/del/', {'id': 'del', 'jurisdiction': 'S'}))
    assert dockets.lookup(target(court_id='del'))['outcome'] == 'unsupported_source'
    assert len(archive[1]) == 1


@pytest.mark.parametrize('prefix', ['scotus', 'new_collection'])
def test_future_mixed_records_keep_full_ids_without_pacer_routing(archive, prefix):
    future = document(id=None, uid=f'{prefix}_91', docket_entry_id=None,
                      docket_entry_uid=f'{prefix}_81', pacer_doc_id=None, document_type=None)
    queue_lookup(archive, entries=[entry(recap_documents=[document(), future])])
    result = dockets.lookup(target())
    assert result['outcome'] == 'entry_found' and len(result['results']) == 1
    other = result['unsupported_sources'][0]
    assert other['docket_document']['uid'] == f'{prefix}_91'
    assert other['docket_document']['docket_entry_uid'] == f'{prefix}_81'
    assert not other['reader_supported']
    before = list(archive[1])
    unreadable = sources.fetch_source(other)
    assert unreadable['error_code'] == 'unsupported_source_type' and archive[1] == before


def test_cancelled_lookup_does_not_continue_network_work(archive):
    def stop():
        raise WorkflowStopped('Cancelled')
    with pytest.raises(WorkflowStopped):
        dockets.lookup(target(), check_execution=stop)
    assert not archive[1]


def saved_source():
    return dockets.normalize_document(dockets._case(case()), entry(), document())


def test_reader_uses_existing_downloader_and_real_pdf_page_locations(archive, monkeypatch):
    import fitz
    pdf = fitz.open()
    for text in ('The motion is granted in part.', 'The deadline is fourteen days.'):
        pdf.new_page().insert_text((72, 72), text)
    body = pdf.tobytes()
    pdf.close()
    archive[0].append(('recap-documents/91/', document()))
    downloads = []
    def download(url, check):
        downloads.append(url)
        return url, body, 'application/pdf'
    monkeypatch.setattr(sources, '_download', download)
    result = sources.fetch_source(saved_source())
    assert result['status'] == 'read' and 'fourteen days' in result['text']
    assert [b['page'] for b in result['blocks']] == [1, 2]
    assert downloads == ['https://storage.courtlistener.com/recap/example/order.pdf']
    assert result['opinion_id'] is None and result['sha256'] == hashlib.sha256(body).hexdigest()


def test_provider_text_has_no_invented_pdf_pages(archive):
    payload = document(is_available=False, plain_text='Original order text.')
    payload.pop('docket_entry')  # Actual RECAP document serializer omits its parent.
    archive[0].append(('recap-documents/91/', payload))
    result = sources.fetch_source(saved_source())
    assert result['status'] == 'read' and result['text'] == 'Original order text.'
    assert all('page' not in b for b in result['blocks']) and result['extraction_complete'] is None
    assert 'not verified' in sources.page_location_note(result, 'Original evidence.')


@pytest.mark.parametrize('changes', [
    {'id': 92}, {'docket_entry': sources.API_BASE + 'docket-entries/82/'},
    {'docket_entry': 'https://attacker.example/api/rest/v4/docket-entries/81/'},
])
def test_wrong_document_or_parent_is_rejected_before_downloading(archive, monkeypatch, changes):
    archive[0].append(('recap-documents/91/', document(**changes)))
    monkeypatch.setattr(sources, '_download', lambda *a: pytest.fail('Wrong document downloaded'))
    assert sources.fetch_source(saved_source())['status'] == 'unavailable'


def test_metadata_cannot_become_a_document_passage(archive):
    archive[0].append(('recap-documents/91/', document(is_available=False, plain_text='')))
    result = sources.fetch_source(saved_source())
    assert result['status'] == 'unavailable' and result['error_code'] == 'archive_metadata_only'
    assert result['text'] == ''


def test_existing_controller_question_drafting_and_publication_path(agent, archive, monkeypatch):
    from backend.database import db
    from backend.models import AgentArtifact
    from backend.util import document_drafts, research_follow_up
    data = json.loads(agent.data_json)
    data['_research_follow_up'] = {'version': 1}
    agent.data_json = json.dumps(data)
    db.session.commit()
    operation(agent, monkeypatch, 'save_research_follow_up', {
        'action': 'open', 'question': 'What relief and response deadline does the order establish?',
        'consequence': 'Use the original order to qualify the assessment.'})
    question_id = last_result(agent)['question_id']
    queue_lookup(archive)
    operation(agent, monkeypatch, 'search_legal_sources', {
        'provider': 'recap', 'query': 'Retrieve the specified order.', 'docket_target': target(),
        'research_id': None, 'authority_ids': [], 'follow_up_id': question_id})
    found = last_result(agent)
    assert found['outcome'] == 'entry_found' and not found['error']
    assert research_follow_up.records(agent)[0]['choices'][0]['source_id'] == found['sources'][0]['id']
    original = 'The motion is granted in part. A response is due within fourteen days.'
    archive[0].append(('recap-documents/91/', document(is_available=False, plain_text=original)))
    operation(agent, monkeypatch, 'read_authority', {
        'research_id': found['research_id'], 'source_id': found['sources'][0]['id'],
        'opinion_id': None, 'query': None, 'start': 0})
    read = last_result(agent)
    assert read['read_status'] == 'passage_returned' and read['text'] == original
    operation(agent, monkeypatch, 'save_research_follow_up', {
        'action': 'resolve', 'question_id': question_id, 'outcome': 'answered',
        'finding': original, 'evidence_artifact_id': read['passage_artifact_id'], 'quote': original})
    assert not last_result(agent).get('error')
    captured = []
    def write(**kwargs):
        captured.extend(kwargs['materials'])
        return document_drafts.MarkdownDraftResult(title='Order assessment', markdown='# Assessment\n\n' + original,
                                                   update_court_format=False)
    monkeypatch.setattr(document_drafts, 'write_document', write)
    operation(agent, monkeypatch, 'create_draft', {'instructions': 'Prepare an assessment from the retrieved order.',
        'material_ids': [read['passage_artifact_id']], 'domain': 'legal'})
    assert any(item.get('text') == original for item in captured)
    revision = research_follow_up.records(agent)[0]['revision']
    assert operation(agent, monkeypatch, 'complete_task', {
        'response': 'Saved the assessment. ' + original, 'candidate_id': 'working_draft', 'draft_review_id': None,
        'research_application': [{'question_id': question_id, 'question_revision': revision,
                                  'target': 'draft', 'excerpt': original}],
    }) == {'completed': True}
    assert original in state(agent)['draft']['markdown']
    assert not AgentArtifact.query.filter_by(run_id=agent.id, kind='draft_review').count()
    assert len(state(agent)['chat_history']) == 1 and tick(agent) == {'stale': True}
    assert len(state(agent)['chat_history']) == 1 and not archive[0]
