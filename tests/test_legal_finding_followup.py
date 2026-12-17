"""Replay material follow-ups through the controller, tools, notes and saved draft.

The model and external source boundaries are scripted. The small fixtures replay
the relevant evidence only and require no live benchmark database or uploads.
"""
import json
from pathlib import Path
from uuid import uuid4

import pytest
from celery import current_app as celery_app

from backend import agent_tasks
from backend.ai import base
from backend.database import db
from backend.domains.legal import authority_research, authority_sources
from backend.util import document_drafts, workspace_service, workspace_store
from tests.test_agent_controller import agent, call, last_result, state, tick
from tests.test_agent_spreadsheets import add_input
from tests.test_authority_research import record
from tests.test_document_preparation import app


PROMPTS = Path(__file__).parent / 'live' / 'model-benchmark' / 'prompts'

# Excerpts of the supplied Delaware Superior Court Civil Rules (2015), PDF pp. 8–10, 42, 63.
UMI_RULES = """Rule 5(b) Service of pleadings and papers. Whenever under these Rules service is required or permitted to be made upon a party represented by an attorney the service shall be made upon the attorney unless service upon the party personally is ordered by the Court.

Rule 5(f) Proof of service of papers. Unless otherwise ordered, no pleading or other paper, required by these Rules to be served by the party filing the paper, shall be filed unless the original thereof shall have endorsed thereon a receipt of service of a copy thereof by all parties required to be served or it shall be accompanied by affidavit showing that service has been made and how made or it shall be accompanied by a certificate of an attorney of record showing service has been made and how.

Rule 6(a) Computation. When the period of time prescribed or allowed is less than 11 days, intermediate Saturdays, Sundays, and other legal holidays shall be excluded in the computation.

Rule 55(b)(2). If the party against whom judgment by default is sought has appeared in the action, the party (or, if appearing by representative, the party's representative) shall be served with written notice of the application for judgment at least 3 days prior to the hearing on such application.

Rule 90(b) Withdrawal. Except as permitted by order of the Court, no attorney may withdraw and all appearing attorneys are required to continue as such and to perform the duties of counsel imposed by law, by the Delaware Lawyer's Rules of Professional Conduct, and the Rules of this Court.
"""

# Unrelated damages and affected notice passages from the saved U2 Output.
UMI_NOTICE = 'Exigen or its representative must receive written notice of the application at least three days before the hearing.'
UMI_DAMAGES = ('UMI maintains its request for $22,440,900, but seeks that award only insofar as the contract, '
               'pleadings and competent proof establish entitlement and quantum.')
UMI_U2 = f'# Discretionary relief\n\n{UMI_NOTICE}\n\n## Monetary relief\n\n{UMI_DAMAGES}'
UMI_U3_NOTICE = (
    'The March 4 withdrawal motion does not establish effective withdrawal. Obtain the withdrawal order and '
    'confirm counsel of record. Serve appearing counsel while Exigen is represented unless the court orders '
    'personal service. If withdrawal is effective and no counsel remains, confirm service upon Exigen under '
    'the rules and any applicable order. Obtain the default application, written notice, Rule 5(f) service '
    'record showing recipient, method and date, and the hearing notice and date. '
    'Apply Rule 6(a), excluding intermediate Saturdays, Sundays and legal holidays, to the Rule 55(b)(2) '
    'three-day interval. Compliance remains unverified pending those records.'
)

JULY_RULING = 'https://www.ded.uscourts.gov/sites/ded/files/opinions/24-358.pdf#page=3'
DOCUMENT_59 = 'https://law.justia.com/cases/federal/district-courts/delaware/dedce/1%3A2024cv00358/85264/59/'
# Condensed dispositions from the July and March court rulings for offline retrieval.
STAY_TEXT = 'The request for a stay pending appeal is denied.'
MARCH_TEXT = (
    'March 28, 2025. The Court dismisses Camshaft’s contempt appeal, affirms the contempt order as to '
    'Morton, and treats the injunction appeal as waived.'
)


def step(row, monkeypatch, name, args, *, expected_context=()):
    def decide(request):
        model_input = json.dumps(request['input'], ensure_ascii=False)
        for expected in expected_context:
            assert expected in model_input
        return call(name, args, call_id=str(uuid4()))

    monkeypatch.setattr(base, 'responses_completion', decide)
    assert tick(row) == {'continued': True}
    outcome = tick(row)
    if name == 'complete_task':
        assert outcome == {'completed': True}
    else:
        assert outcome == {'continued': True}
    return last_result(row)


def notes(brief, questions, *, previous=None, source_ranges=(), material_ids=()):
    fields = ('file_id', 'prepared_artifact_id', 'start', 'end')
    return {'expected_revision': previous['revision'] if previous else 0, 'brief': brief,
            'open_questions': questions, 'entries': [{
                'note_id': previous['entry_ids'][0] if previous else None, 'reading_id': None,
                'text': brief, 'source_ranges': [{key: ref[key] for key in fields} for ref in source_ranges],
                'material_ids': list(material_ids),
            }]}


def read_ranges(row, monkeypatch, file_id, ranges):
    return step(row, monkeypatch, 'read_sources', {'artifact_id': None,
        'ranges': [{'file_id': file_id, **span} for span in ranges], 'start': 0, 'end': None})


def test_umi_u3_checks_the_supplied_notice_rules_before_revising(agent, monkeypatch):
    file_id = add_input(agent, monkeypatch, 'delaware-civil-rules-excerpts.txt', UMI_RULES.encode())
    snapshot = json.loads(agent.data_json)['document_snapshot']
    monkeypatch.setattr(celery_app.control, 'revoke', lambda *a, **kw: None)
    workspace_service.cancel(agent)
    workspace_store.update_draft(agent.chat_thread_id, {
        'title': 'UMI', 'markdown': UMI_U2, 'format_version': 2, 'source_format': 'markdown',
    }, state(agent)['draft_version'])
    row = workspace_service.submit(1, {'conversation_id': 'draft-1',
        'query': (PROMPTS / 'U3.txt').read_text().strip(), 'document_snapshot': snapshot})

    def outside_scope(*args, **kwargs):
        pytest.fail('UMI attempted external research')

    monkeypatch.setattr(base, 'web_search_completion', outside_scope)
    monkeypatch.setattr(authority_sources, 'lookup_citations', outside_scope)
    monkeypatch.setattr(authority_sources, 'search_sources', outside_scope)
    monkeypatch.setattr(authority_sources, 'fetch_source', outside_scope)
    step(row, monkeypatch, 'load_skill', {'skill_names': ['legal-core']})
    first = UMI_RULES.index('Rule 55(b)(2)')
    initial = read_ranges(row, monkeypatch, file_id, [{'start': first, 'end': len(UMI_RULES.rstrip())}])
    assert 'at least 3 days prior' in initial['text'] and 'Rule 90(b)' in initial['text']
    pending = ('Rule 55(b)(2) requires notice, but compliance is unverified. Before revising, '
               'read the supplied Rules 5(b), 5(f) and 6(a) for recipient, proof and timing.')
    before = step(row, monkeypatch, 'save_reading_notes', notes(pending, [], source_ranges=initial['references']),
                  expected_context=('identify the question that could change the recommendation',
                                    'Use search_sources to locate and read_sources to inspect supplied text',
                                    'keep searches, lookups and reads within those materials'))

    checks = {'Rule 5(b)': 'Who receives notice while counsel remains?',
              'Rule 5(f)': 'What establishes service?', 'Rule 6(a)': 'How is the notice interval counted?'}
    search = step(row, monkeypatch, 'search_sources', {'action': 'new', 'file_ids': [file_id],
        'continuation_id': None, 'requests': [{'request_id': rule, 'question': question,
            'query_candidates': [], 'exact_phrase': rule, 'locations': [], 'location_use': 'none'}
            for rule, question in checks.items()]}, expected_context=('<reading_working_notes>', pending))
    ranges = [span for match in search['matches'] for span in match['ranges']]
    passages = read_ranges(row, monkeypatch, file_id, ranges)
    assert all(source_text in passages['text'] for source_text in (
        'unless service upon the party personally is ordered', 'certificate of an attorney of record',
        'intermediate Saturdays, Sundays, and other legal holidays'))
    gaps = ['Obtain the withdrawal order, service record, and hearing date.']
    materials = [initial['artifact_id'], passages['artifact_id']]
    after = step(row, monkeypatch, 'save_reading_notes', notes(UMI_U3_NOTICE, gaps, previous=before,
                 source_ranges=[*initial['references'], *passages['references']], material_ids=materials))
    assert record(after['entry_ids'][0])['supersedes'] == before['entry_ids'][0]
    assert record(after['artifact_id'])['open_questions'] == gaps
    assert record(before['entry_ids'][0])['text'] == pending

    placeholder = 'Confirm service of the notice on the proper recipient at least three days before the hearing.'
    incomplete = UMI_U2.replace(UMI_NOTICE, placeholder)
    finding = ('Replace “proper recipient” with the Rule 5(b) recipient while counsel remains. '
               'Specify the Rule 5(f) proof and Rule 6(a) timing. Leave compliance conditional.')

    def write(**kwargs):
        assert 'Compliance remains unverified' in kwargs['instructions']
        target, supporting = kwargs['target'], kwargs['materials']
        assert [item['artifact_id'] for item in supporting[:2]] == materials
        assert 'attorney of record' in supporting[1]['text']
        if target['markdown'] == UMI_U2:
            old, new = UMI_NOTICE, placeholder
        else:
            assert target['markdown'] == incomplete
            assert supporting[2]['text'] == finding
            old, new = placeholder, UMI_U3_NOTICE
        return document_drafts.apply_revision(target, document_drafts.MarkdownRevisionResult(
            mode='patch', title=None, markdown=None, update_court_format=False,
            replacements=[{'old_text': old, 'new_text': new}]))

    monkeypatch.setattr(document_drafts, 'write_document', write)
    revise = {'target': 'working_draft',
        'revision_mode': 'general_revision', 'domain': 'legal', 'material_ids': materials,
        'instructions': 'Update the notice finding and preserve unrelated text.'}
    first_candidate = step(row, monkeypatch, 'revise_draft', revise)
    first_id = first_candidate['artifact_id']
    assert record(first_id)['draft']['markdown'] == incomplete
    def review(prompt, **kwargs):
        _, targets = prompt.split('\nTargets under review:\n', 1)
        saved_draft, supporting = targets.split('\nSupporting materials (source evidence and prior generated work are labeled):\n')
        target, = json.loads(saved_draft)
        assert target['artifact_id'] == first_id and target['draft']['markdown'] == incomplete
        sources = json.loads(supporting)
        assert [item['artifact_id'] for item in sources] == materials
        assert all(rule in sources[1]['text'] for rule in ('Rule 5(b)', 'Rule 5(f)', 'Rule 6(a)'))
        return finding

    monkeypatch.setattr(base, 'chat_completion', review)
    analysis = step(row, monkeypatch, 'analyze_material', {'target_ids': [first_id], 'domain': 'legal',
        'instructions': 'Check whether the saved notice language explains recipient, proof and timing.',
        'material_ids': materials})
    analysis_id = analysis['artifact_id']
    read = {'ranges': [], 'start': 0, 'end': None}
    assert finding in step(row, monkeypatch, 'read_sources', read | {'artifact_id': analysis_id})['text']
    candidate = step(row, monkeypatch, 'revise_draft', revise | {'material_ids': [*materials, analysis_id]})
    assert candidate['base_candidate_id'] == first_id and candidate['editing_method'] == 'patch'
    inspected = step(row, monkeypatch, 'read_sources', read | {'artifact_id': candidate['artifact_id']})
    assert json.loads(inspected['text'])['draft']['markdown'] == UMI_U2.replace(UMI_NOTICE, UMI_U3_NOTICE)
    step(row, monkeypatch, 'complete_task', {'response': UMI_U3_NOTICE, 'candidate_id': candidate['artifact_id']})
    draft = state(row)['draft']['markdown']
    assert UMI_U3_NOTICE in draft and draft.replace(UMI_U3_NOTICE, UMI_NOTICE) == UMI_U2
    assert not {'web_search', 'lookup_authorities', 'lookup_courtlistener_citations',
                'search_legal_sources', 'read_authority'}.intersection(
        item.name for item in agent_tasks.steps(row).filter_by(kind='tool'))


@pytest.mark.parametrize('readable', [True, False], ids=['ruling-read', 'ruling-unavailable'])
def test_sullivan_s1_checks_document_59_before_correcting_later_history(agent, monkeypatch, readable):
    data = json.loads(agent.data_json)
    agent.data_json = json.dumps({**data, 'query': (PROMPTS / 'S1.txt').read_text().strip()})
    db.session.commit()
    step(agent, monkeypatch, 'load_skill', {'skill_names': ['legal-core']})
    monkeypatch.setattr(authority_research, '_discover_mentions', lambda *args, **kw: [])
    monkeypatch.setattr(authority_sources, 'lookup_citations', lambda *args, **kw: ([], None))
    initial = step(agent, monkeypatch, 'lookup_authorities', {
        'targets': [{'file_id': None, 'draft_id': None, 'text': '¶33: BYJU’s, 2024 WL 1455586, aff’d, 2024 WL 3474561.',
                     'start': None, 'end': None}],
        'mode': 'overview', 'purpose': 'Check the appellate history for ¶33.', 'research_id': None})
    search_calls, fetched_urls = [], []

    def search(query, **kwargs):
        search_calls.append(query)
        return 'The July ruling concerns a stay pending appeal.', {'sources': [
            {'url': JULY_RULING}, {'url': DOCUMENT_59},
        ], 'annotations': [{'url': JULY_RULING, 'title': 'July 2024 stay ruling'}]}

    def fetch(source, **kwargs):
        url = source['url']
        fetched_urls.append(url)
        if url == JULY_RULING:
            return {'status': 'read', 'text': STAY_TEXT, 'url': url}
        assert url == DOCUMENT_59
        if readable:
            return {'status': 'read', 'text': MARCH_TEXT, 'url': url}
        return {'status': 'unavailable', 'http_status': 404, 'error': 'Document 59 is unavailable.'}

    monkeypatch.setattr(base, 'web_search_completion', search)
    monkeypatch.setattr(authority_sources, 'fetch_source', fetch)
    found = step(agent, monkeypatch, 'search_legal_sources', {'research_id': initial['research_id'],
        'authority_ids': [], 'query': '"BYJU" "1455586" "3474561" opinion April July 2024', 'provider': 'web'},
        expected_context=('including a later ruling that could change the correction',))
    july, march = found['sources']
    assert july['title'] == 'July 2024 stay ruling' and 'docket_document' not in july
    assert found['summary_is_source_text'] is False and 'March' not in found['generated_summary']
    assert march['url'] == march['title'] == DOCUMENT_59 and not march.get('date')
    assert march['docket_document'] == {'docket_number': '1:2024cv00358', 'document_number': '59',
                                       'identifiers_from': 'url'}
    assert march['research_id'] == found['research_id']
    assert not fetched_urls

    read = {'query': None, 'alternative_queries': [], 'opinion_id': None, 'start': 0,
            'resolve_page_metadata': False, 'search_remaining_opinions': False}
    stay = step(agent, monkeypatch, 'read_authority', read | {
        'research_id': july['research_id'], 'source_id': july['source_id']})
    assert stay['text'] == STAY_TEXT
    materials = [stay['passage_artifact_id']]
    pending = 'The July order denied a stay. Read Document 59 to determine the later disposition for paragraph 33.'
    before = step(agent, monkeypatch, 'save_reading_notes', notes(pending, [], material_ids=materials))
    later = step(agent, monkeypatch, 'read_authority', read | {
        'research_id': march['research_id'], 'source_id': march['source_id']},
        expected_context=('<reading_working_notes>', pending, DOCUMENT_59))
    correction = 'Delete “aff’d” for the July 2024 stay ruling. '
    if readable:
        assert record(later['passage_artifact_id'])['text'] == MARCH_TEXT
        assert later['source_id'] == march['source_id']
        materials.append(later['passage_artifact_id'])
        correction += MARCH_TEXT
        gaps = []
    else:
        assert later['error'] and 'passage_artifact_id' not in later
        correction += 'Later appellate history remains unverified. Obtain a readable copy of Document 59.'
        gaps = ['Obtain a readable copy of Document 59.']
    after = step(agent, monkeypatch, 'save_reading_notes', notes(correction, gaps, previous=before,
                                                               material_ids=materials))
    assert record(after['entry_ids'][0])['supersedes'] == before['entry_ids'][0]
    assert record(after['artifact_id'])['open_questions'] == gaps
    assert record(after['entry_ids'][0])['material_ids'] == materials

    def write(**kwargs):
        assert [item['artifact_id'] for item in kwargs['materials']] == materials
        assert correction in kwargs['instructions']
        return document_drafts.MarkdownDraftResult(title='¶33 Risk register', markdown=correction,
                                                    update_court_format=False)

    monkeypatch.setattr(document_drafts, 'write_document', write)
    candidate = step(agent, monkeypatch, 'create_draft', {'instructions': 'Correct the paragraph 33 appellate history.',
        'domain': 'legal', 'material_ids': materials})
    step(agent, monkeypatch, 'complete_task', {'response': correction, 'candidate_id': candidate['artifact_id']})
    assert state(agent)['draft']['markdown'] == correction
    assert len(search_calls) == 1 and fetched_urls == [JULY_RULING, DOCUMENT_59]
