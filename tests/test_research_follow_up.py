"""Exercise follow-up outcomes through the saved controller and tool loop."""

import json

import pytest
from flask import current_app
from markdown_it import MarkdownIt

from backend.ai import agent_tools, base
from backend.database import db
from backend.models import AgentArtifact, AgentStep
from backend.domains.legal import authority_research, authority_sources
from backend.util.attachment_parser import manifest_from_blocks
from tests.test_agent_controller import agent, last_result, operation, state
from tests.test_agent_spreadsheets import add_input
from tests.test_document_preparation import app
from tests.test_saved_draft_review import REPORT, SOURCE, complete, review, source_draft
from tests.test_scoped_retrieval import arguments, location, request as search_request


AUDIT = {'targets': [{'file_id': None, 'draft_id': None,
                      'text': 'Does the authority support the stated appellate disposition?',
                      'start': None, 'end': None}],
         'mode': 'audit', 'purpose': 'Check the cited appellate history.', 'research_id': None}
JULY_URL = ('https://www.govinfo.gov/content/pkg/USCOURTS-ded-1_24-cv-00358/pdf/'
            'USCOURTS-ded-1_24-cv-00358-2.pdf')
CASE_MIRROR = 'https://law.justia.com/cases/federal/district-courts/delaware/dedce/'
JULY_COPY = CASE_MIRROR + '1%3A2024cv00358/85264/26/'
LATER_ORDER = CASE_MIRROR + '1%3A2024cv00358/85264/59/'
UNRELATED = CASE_MIRROR + '1%3A2024cv00359/85265/90/'
JULY_TEXT = ('Case 1:24-cv-00358-MN Document 26 Filed 07/18/24 Page 1 of 9\n'
             'UNITED STATES DISTRICT COURT FOR THE DISTRICT OF DELAWARE\n'
             'The Motion for Stay Pending Appeal is denied.')
LATER_TEXT = ('Case 1:24-cv-00358-MN Document 59 Filed 03/28/25 Page 1 of 32\n'
              'UNITED STATES DISTRICT COURT FOR THE DISTRICT OF DELAWARE\n'
              'The Court dismisses Camshaft’s contempt appeal.')
CORRECTED_DISPOSITION = 'The July stay denial must be distinguished from the March disposition dismissing the contempt appeal.'
INITIAL_TIMELINE = 'The initial incident timeline lists recovery at 09:42 and does not identify the confirmation record.'
CORRECTED_TIMELINE = 'The incident commander corrected the timeline. Recovery was confirmed at 09:58.'
CORRECTED_FINDING = 'Update the report to say recovery was confirmed at 09:58.'


@pytest.fixture(autouse=True)
def follow_up_enabled(app):
    app.config['WORKSPACE_RESEARCH_FOLLOW_UP'] = True


def publish(row, monkeypatch, text='This concludes the review.'):
    return operation(row, monkeypatch, 'complete_task', {'candidate_id': None, 'response': text})


def save_question(row, monkeypatch, **values):
    assert operation(row, monkeypatch, 'save_research_follow_up', {'action': 'open', **values}) == {'continued': True}
    result = last_result(row)
    assert not result.get('error'), result
    return result['question_id']


def answer(row, monkeypatch, question_id, artifact_id, quote, finding):
    assert operation(row, monkeypatch, 'save_research_follow_up', {
        'action': 'resolve', 'question_id': question_id, 'outcome': 'answered', 'finding': finding,
        'evidence_artifact_id': artifact_id, 'quote': quote,
    }) == {'continued': True}
    return last_result(row)


def pending_question(row, monkeypatch):
    assert publish(row, monkeypatch) == {'continued': True}
    result = last_result(row)
    assert result['code'] == 'research_follow_up_pending', result
    assert not state(row)['chat_history']
    question, = result['pending_research_questions']
    return question


def read_document(row, monkeypatch, name, content):
    file_id = add_input(row, monkeypatch, name, content.encode())
    assert operation(row, monkeypatch, 'read_sources', {'artifact_id': None, 'start': 0, 'end': None,
        'ranges': [{'file_id': file_id, 'start': 0, 'end': len(content)}]}) == {'continued': True}
    return last_result(row)['artifact_id']


def test_multiple_original_selections_survive_saved_finding_and_writer_context(agent, monkeypatch):
    from backend.util import research_follow_up, document_drafts
    a = read_document(agent, monkeypatch, 'requirements.txt',
        'Release requires approval.\n\nUnrelated administration.\n\nApproval requires a completed assessment.')
    b = read_document(agent, monkeypatch, 'exception.txt', 'An existing approval can satisfy this requirement.')
    def ids(uid):
        value = json.loads(db.session.get(AgentArtifact, uid).content_json)
        return [p['passage_id'] for c in value['passage_catalogues'] for p in c['catalogue']['passages']]
    question = save_question(agent, monkeypatch, question='May release proceed?',
        consequence='Qualify the recommendation.', source_artifact_id=a)
    assert operation(agent, monkeypatch, 'save_research_follow_up', {
        'action': 'resolve', 'question_id': question, 'outcome': 'answered',
        'finding': 'Release requires approval supported by assessment, unless an existing approval applies.',
        'evidence_selections': [{'artifact_id': a, 'passage_ids': [ids(a)[0], ids(a)[-1]]},
                                {'artifact_id': b, 'passage_ids': ids(b)}]}) == {'continued': True}
    result = last_result(agent)
    assert not result.get('error'), result
    selected = result['question']['evidence_items']
    assert len(selected) == 3 and result['question']['evidence'] is None
    assert all('Unrelated' not in e['quote'] for e in selected)
    assert [e['artifact_id'] for e in selected] == [a, a, b]
    assert research_follow_up.evidence_items({'evidence': selected[0]}) == [selected[0]]
    captured = []
    monkeypatch.setattr(document_drafts, 'write_document', lambda **kw: (
        captured.append(kw) or document_drafts.MarkdownDraftResult(title='Release',
            markdown='Release after assessment-backed approval, unless an existing approval applies.', update_court_format=False)))
    assert operation(agent, monkeypatch, 'create_draft', {'instructions': 'Apply the conditions.',
        'material_ids': [a, b], 'domain': 'general'}) == {'continued': True}
    assert not last_result(agent).get('error'), last_result(agent)
    assert all(uid in captured[0]['instructions'] for uid in (a, b))
    assert 'existing approval' in json.dumps(captured[0]['materials'])


def test_selected_repeated_words_keep_the_chosen_original_location(agent, monkeypatch):
    source = read_document(agent, monkeypatch, 'repeated.txt', 'Approval required.\n\nDifferent context.\n\nApproval required.')
    value = json.loads(db.session.get(AgentArtifact, source).content_json)
    selected = value['passage_catalogues'][0]['catalogue']['passages'][-1]
    question = save_question(agent, monkeypatch, question='What does the final passage say?', consequence='Use the right location.')
    operation(agent, monkeypatch, 'save_research_follow_up', {'action': 'resolve', 'question_id': question,
        'outcome': 'answered', 'finding': 'The final passage requires approval.',
        'evidence_selections': [{'artifact_id': source, 'passage_ids': [selected['passage_id']]}]})
    result = last_result(agent)
    assert not result.get('error'), result
    assert result['question']['evidence_items'][0]['quote_start'] == selected['start']


def test_invalid_selections_report_all_groups_without_saving_partial_finding(agent, monkeypatch):
    from backend.util import research_follow_up
    source = read_document(agent, monkeypatch, 'policy.txt', 'Approval required.')
    question = save_question(agent, monkeypatch, question='What is required?', consequence='Use the supported condition.')
    before = research_follow_up.records(agent)
    operation(agent, monkeypatch, 'save_research_follow_up', {'action': 'resolve', 'question_id': question,
        'outcome': 'answered', 'finding': 'Approval required.', 'evidence_selections': [
            {'artifact_id': source, 'passage_ids': ['not-supplied']},
            {'artifact_id': 'unknown-artifact', 'passage_ids': ['another']}]})
    result = last_result(agent)
    assert result['code'] == 'research_invalid_selections' and len(result['issues']) == 2
    assert research_follow_up.records(agent) == before


def test_authority_read_selection_keeps_canonical_quote_and_original_offsets(agent, monkeypatch):
    sources = audit_with_results(agent, monkeypatch)
    read = read_authority(agent, monkeypatch, sources[JULY_URL])
    original = json.loads(db.session.get(AgentArtifact, read['passage_artifact_id']).content_json)
    index = original['passage_catalogues'][0]['catalogue']
    selected = index['passages'][0]
    question = save_question(agent, monkeypatch, question='What does this original say?', consequence='Use the original wording.')
    operation(agent, monkeypatch, 'save_research_follow_up', {'action': 'resolve', 'question_id': question,
        'outcome': 'answered', 'finding': 'The passage concerns denial of the stay.',
        'evidence_selections': [{'artifact_id': read['passage_artifact_id'], 'passage_ids': [selected['passage_id']]}]})
    result = last_result(agent)
    assert not result.get('error'), result
    evidence = result['question']['evidence_items'][0]
    assert evidence['quote'] == read['text'][selected['start']:selected['end']]
    assert evidence['quote_start'] == read['start'] + selected['start']


def audit_with_results(row, monkeypatch, *, missing=False):
    monkeypatch.setattr(authority_research, '_discover_mentions', lambda *args, **kwargs: [])
    monkeypatch.setattr(authority_sources, 'lookup_citations', lambda *args, **kwargs: ([], None))
    monkeypatch.setattr(base, 'web_search_completion', lambda *args, **kwargs: (
        'The July ruling concerns a stay pending appeal.',
        {'sources': [{'url': url} for url in (JULY_URL, JULY_COPY, LATER_ORDER, UNRELATED)],
         'annotations': [{'url': JULY_URL, 'title': 'July stay ruling'}]}))

    def fetch(source, **kwargs):
        url = source['url']
        assert url in (JULY_URL, LATER_ORDER), 'The worker fetched a source the controller did not select.'
        if url == LATER_ORDER and missing:
            return {'status': 'unavailable', 'http_status': 404, 'error': 'Document 59 is unavailable.'}
        return {'status': 'read', 'text': JULY_TEXT if url == JULY_URL else LATER_TEXT, 'url': url}

    monkeypatch.setattr(authority_sources, 'fetch_source', fetch)
    assert operation(row, monkeypatch, 'lookup_courtlistener_citations', AUDIT) == {'continued': True}
    research = last_result(row)
    assert operation(row, monkeypatch, 'search_legal_sources', {
        'research_id': research['research_id'], 'authority_ids': [], 'query': 'Check the appellate history.',
        'provider': 'web',
    }) == {'continued': True}
    return {source['url']: source for source in last_result(row)['sources']}


def read_authority(row, monkeypatch, lead, **overrides):
    assert operation(row, monkeypatch, 'read_authority', {
        'research_id': lead['research_id'], 'source_id': lead['source_id'], 'query': None,
        'opinion_id': None, 'start': 0, **overrides,
    }) == {'continued': True}
    return last_result(row)


@pytest.mark.parametrize('kind', ['uploaded', 'authority'])
def test_correct_answer_using_the_same_original_without_rereading(agent, monkeypatch, kind):
    from backend.util import research_follow_up

    if kind == 'uploaded':
        quote = 'Backup transfer alone does not establish recovery.'
        source = read_document(agent, monkeypatch, 'requirements.txt', quote)
    else:
        sources = audit_with_results(agent, monkeypatch)
        source = read_authority(agent, monkeypatch, sources[JULY_URL])['passage_artifact_id']
        quote = 'The Motion for Stay Pending Appeal is denied.'
    question_id = save_question(agent, monkeypatch, question='What does the original passage establish?',
        consequence='Correct the recommendation if its interpretation is unsupported.', source_artifact_id=source)
    first = answer(agent, monkeypatch, question_id, source, quote, 'Earlier interpretation needing correction.')
    assert not first.get('error'), first
    before = first['question']
    original_revision = AgentArtifact.query.filter_by(id=first['artifact_id'], run_id=agent.id).one()
    original_text = original_revision.content_json
    reads_before = AgentStep.query.filter(AgentStep.run_id == agent.id,
        AgentStep.name.in_(['read_sources', 'read_authority'])).count()
    attach = {'action': 'attach', 'question_id': question_id, 'source_artifact_id': source}
    operation(agent, monkeypatch, 'save_research_follow_up', attach)
    assert last_result(agent)['question']['revision'] == before['revision']
    reason = 'The earlier interpretation overstated what this same original passage establishes.'
    operation(agent, monkeypatch, 'save_research_follow_up', {**attach, 'replacement_reason': reason})
    reopened = last_result(agent)
    assert not reopened.get('error'), reopened
    assert reopened['question']['status'] == 'open'
    assert reopened['question_id'] == question_id
    assert reopened['question']['revision'] == before['revision'] + 1
    assert reopened['question']['reopened_by']['source_artifact_id'] == source
    assert reopened['question']['reopened_by']['reason'] == reason
    operation(agent, monkeypatch, 'save_research_follow_up', {**attach, 'replacement_reason': reason})
    assert last_result(agent)['question']['revision'] == reopened['question']['revision']
    rejected = answer(agent, monkeypatch, question_id, source, 'A quotation absent from the original.', 'Changed finding.')
    assert rejected['error'] and research_follow_up.validate_question(agent, question_id)['status'] == 'open'
    corrected = answer(agent, monkeypatch, question_id, source, quote, 'Corrected interpretation and recommendation.')
    assert not corrected.get('error'), corrected
    assert corrected['question']['status'] == 'answered'
    assert corrected['question']['revision'] == before['revision'] + 2
    assert original_revision.content_json == original_text
    assert AgentStep.query.filter(AgentStep.run_id == agent.id,
        AgentStep.name.in_(['read_sources', 'read_authority'])).count() == reads_before


@pytest.mark.parametrize('kind', ['uploaded', 'authority'])
def test_whitespace_quote_saves_original_text_and_original_offsets(agent, monkeypatch, kind):
    original = 'Notice\nwithin\t30\u00a0days is required.'
    prefix = 'Unrelated introductory text.\n'
    text = prefix + original + '\nUnrelated closing text.'
    if kind == 'uploaded':
        source = read_document(agent, monkeypatch, 'notice.txt', text)
    else:
        monkeypatch.setitem(audit_with_results.__globals__, 'JULY_TEXT', text)
        leads = audit_with_results(agent, monkeypatch)
        source = read_authority(agent, monkeypatch, leads[JULY_URL], start=len(prefix))['passage_artifact_id']
    saved_source = db.session.get(AgentArtifact, source).content_json
    question_id = save_question(agent, monkeypatch, question='What notice is required?',
        consequence='Qualify the proposed filing.', source_artifact_id=source)
    submitted = 'Notice within 30 days is required.'
    result = answer(agent, monkeypatch, question_id, source, submitted, 'Notice within 30 days is required.')
    assert not result.get('error'), result
    evidence = result['question']['evidence']
    assert evidence['quote'] == original
    assert (evidence['quote_start'], evidence['quote_end']) == (len(prefix), len(prefix) + len(original))
    assert text[evidence['quote_start']:evidence['quote_end']] == evidence['quote']
    assert evidence['location'] == f'characters {len(prefix)}–{len(prefix) + len(original)}'
    assert db.session.get(AgentArtifact, source).content_json == saved_source
    step = AgentStep.query.filter_by(run_id=agent.id, name='save_research_follow_up').order_by(
        AgentStep.sequence.desc()).first()
    assert json.loads(json.loads(step.arguments_json)['raw'])['quote'] == submitted


@pytest.mark.parametrize('kind', ['uploaded', 'authority'])
@pytest.mark.parametrize('original,document_quote', [
    ('the court denied relief.', '[T]he court denied relief.'),
    ('The court, after reviewing the record, denied relief.', 'The court … denied relief.'),
], ids=['bracket', 'ellipsis'])
def test_edited_quotation_mismatch_explains_evidence_recovery_without_another_read(
        agent, monkeypatch, kind, original, document_quote):
    from backend.util import research_follow_up

    if kind == 'uploaded':
        source = read_document(agent, monkeypatch, 'quotation.txt', original)
    else:
        monkeypatch.setitem(audit_with_results.__globals__, 'JULY_TEXT', original)
        leads = audit_with_results(agent, monkeypatch)
        source = read_authority(agent, monkeypatch, leads[JULY_URL])['passage_artifact_id']
    saved_source = db.session.get(AgentArtifact, source).content_json
    question_id = save_question(agent, monkeypatch, question='What does the source establish?',
        consequence='Assess the quotation using its original context.', source_artifact_id=source)
    before = research_follow_up.validate_question(agent, question_id)
    reads_before = AgentStep.query.filter(AgentStep.run_id == agent.id,
        AgentStep.name.in_(['read_sources', 'read_documents', 'read_authority'])).count()

    rejected = answer(agent, monkeypatch, question_id, source, document_quote,
        'The source records denial of relief; assess the edited quotation against its context.')

    assert rejected['code'] == 'research_quote_mismatch'
    assert rejected['issues'] == [{'path': ['quote'], 'code': 'not_in_original', 'received': document_quote}]
    assert 'supporting excerpt could not be matched' in rejected['message']
    assert "does not determine whether the document's quotation is accurate or supported" in rejected['message']
    assert 'available original evidence' in rejected['next_action']
    assert 'Read again only if the available evidence is insufficient' in rejected['next_action']
    pending = research_follow_up.validate_question(agent, question_id)
    assert pending['status'] == 'open' and pending['revision'] == before['revision']

    corrected = answer(agent, monkeypatch, question_id, source, original,
        'The source records denial of relief; the original context supports the assessment.')

    assert not corrected.get('error'), corrected
    assert corrected['question']['status'] == 'answered'
    assert corrected['question']['evidence']['quote'] == original
    assert db.session.get(AgentArtifact, source).content_json == saved_source
    assert AgentStep.query.filter(AgentStep.run_id == agent.id,
        AgentStep.name.in_(['read_sources', 'read_documents', 'read_authority'])).count() == reads_before


@pytest.mark.parametrize('kind', ['uploaded', 'authority'])
def test_brackets_and_ellipses_present_in_original_supporting_excerpt_are_accepted(agent, monkeypatch, kind):
    original = 'The source records [sic] … and ... as printed.'
    if kind == 'uploaded':
        source = read_document(agent, monkeypatch, 'original-marks.txt', original)
    else:
        monkeypatch.setitem(audit_with_results.__globals__, 'JULY_TEXT', original)
        leads = audit_with_results(agent, monkeypatch)
        source = read_authority(agent, monkeypatch, leads[JULY_URL])['passage_artifact_id']
    question_id = save_question(agent, monkeypatch, question='What wording appears in the original?',
        consequence='Keep the original punctuation in the supporting record.', source_artifact_id=source)

    result = answer(agent, monkeypatch, question_id, source, original, 'Preserve the original wording as printed.')

    assert not result.get('error'), result
    assert result['question']['evidence']['quote'] == original


def test_quote_cannot_bridge_separate_returned_ranges(agent, monkeypatch):
    content = 'Notice\nrequired.'
    file_id = add_input(agent, monkeypatch, 'split-notice.txt', content.encode())
    operation(agent, monkeypatch, 'read_sources', {'artifact_id': None, 'start': 0, 'end': None,
        'ranges': [{'file_id': file_id, 'start': 0, 'end': 6},
                   {'file_id': file_id, 'start': 7, 'end': len(content)}]})
    source = last_result(agent)['artifact_id']
    question_id = save_question(agent, monkeypatch, question='Is notice required?',
        consequence='Qualify the recommendation.', source_artifact_id=source)
    result = answer(agent, monkeypatch, question_id, source, 'Notice required.', 'Notice is required.')
    assert result['code'] == 'research_quote_mismatch'


@pytest.mark.parametrize('crosses_page', [False, True])
def test_whitespace_authority_quote_uses_original_page_extent(agent, monkeypatch, crosses_page):
    prefix, original = 'Heading.\n', 'Notice\nwithin 30 days is required.'
    text = prefix + original
    leads = audit_with_results(agent, monkeypatch)
    split = text.index('30')
    blocks = ([{'start': 0, 'end': split, 'page': 1}, {'start': split, 'end': len(text), 'page': 2}]
              if crosses_page else [{'start': 0, 'end': len(text), 'page': 7}])
    monkeypatch.setattr(authority_sources, 'fetch_source', lambda source, **kwargs: {
        'status': 'read', 'text': text, 'blocks': blocks, 'url': source['url']})
    source = read_authority(agent, monkeypatch, leads[JULY_URL], start=len(prefix))['passage_artifact_id']
    question_id = save_question(agent, monkeypatch, question='What notice is required?',
        consequence='Preserve the source qualification.', source_artifact_id=source)
    result = answer(agent, monkeypatch, question_id, source, 'Notice within 30 days is required.',
                    'Notice within 30 days is required.')
    assert not result.get('error'), result
    evidence = result['question']['evidence']
    assert evidence['quote'] == original
    assert evidence['location'] == (f'characters {len(prefix)}–{len(text)}' if crosses_page else 'page 7')


def test_exact_quote_in_later_range_precedes_whitespace_match(agent, monkeypatch):
    first, second = 'Notice\nrequired.', 'Notice required.'
    content = first + '\nOther text.\n' + second
    last_start = content.rindex('Notice')
    file_id = add_input(agent, monkeypatch, 'repeated-notice.txt', content.encode())
    operation(agent, monkeypatch, 'read_sources', {'artifact_id': None, 'start': 0, 'end': None,
        'ranges': [{'file_id': file_id, 'start': 0, 'end': len(first)},
                   {'file_id': file_id, 'start': last_start, 'end': len(content)}]})
    source = last_result(agent)['artifact_id']
    question_id = save_question(agent, monkeypatch, question='What is required?',
        consequence='State the requirement.', source_artifact_id=source)
    result = answer(agent, monkeypatch, question_id, source, second, 'Notice is required.')
    assert not result.get('error'), result
    assert result['question']['evidence']['quote_start'] == last_start


def test_open_question_accepts_new_original_evidence_without_replacement_flow(agent, monkeypatch):
    from backend.util import research_follow_up

    first = read_document(agent, monkeypatch, 'initial.txt', 'The test was scheduled.')
    replacement = read_document(agent, monkeypatch, 'completed.txt', 'The test was completed.')
    question_id = save_question(agent, monkeypatch, question='What is the test status?',
        consequence='Decide whether readiness is established.', source_artifact_id=first)
    before = research_follow_up.validate_question(agent, question_id)
    result = answer(agent, monkeypatch, question_id, replacement, 'The test was completed.', 'The test completed.')
    assert not result.get('error'), result
    assert result['question']['status'] == 'answered'
    assert result['question']['revision'] == before['revision'] + 1
    assert result['question']['evidence']['artifact_id'] == replacement
    assert result['question']['evidence']['quote'] == 'The test was completed.'
    assert len(AgentArtifact.query.filter_by(run_id=agent.id, kind=research_follow_up.KIND).all()) == 2


def test_open_question_accepts_new_original_evidence_for_insufficient_evidence(agent, monkeypatch):
    from backend.util import research_follow_up

    first = read_document(agent, monkeypatch, 'initial.txt', 'The test was scheduled.')
    support = read_document(agent, monkeypatch, 'completed.txt', 'The test was completed.')
    question_id = save_question(agent, monkeypatch, question='What is the test status?',
        consequence='Decide whether readiness is established.', source_artifact_id=first)
    result = operation(agent, monkeypatch, 'save_research_follow_up', {
        'action': 'resolve', 'question_id': question_id, 'outcome': 'unresolved',
        'reason': 'insufficient_evidence', 'finding': 'The available record does not establish readiness.',
        'evidence_artifact_id': support, 'quote': 'The test was completed.'})
    assert result == {'continued': True}
    saved = last_result(agent)
    assert not saved.get('error'), saved
    assert saved['question']['status'] == 'unresolved'
    assert saved['question']['reason'] == 'insufficient_evidence'
    assert saved['question']['evidence']['artifact_id'] == support
    assert saved['question']['evidence']['quote'] == 'The test was completed.'
    assert research_follow_up.validate_question(agent, question_id)['status'] == 'unresolved'


def test_answered_correction_still_requires_attachment_and_explanation(agent, monkeypatch):
    from backend.util import research_follow_up

    first = read_document(agent, monkeypatch, 'initial.txt', 'The test was scheduled.')
    question_id = save_question(agent, monkeypatch, question='What is the test status?',
        consequence='Decide whether readiness is established.', source_artifact_id=first)
    assert not answer(agent, monkeypatch, question_id, first, 'The test was scheduled.',
                      'The test was scheduled.').get('error')
    replacement = read_document(agent, monkeypatch, 'completed.txt', 'The test was completed.')
    other = read_document(agent, monkeypatch, 'other.txt', 'Other text.')
    before = research_follow_up.validate_question(agent, question_id)
    operation(agent, monkeypatch, 'save_research_follow_up', {
        'action': 'attach', 'question_id': question_id, 'source_artifact_id': replacement})
    rejected = last_result(agent)
    assert rejected['error'] and 'explain how it changes or corrects' in rejected['message']
    assert research_follow_up.validate_question(agent, question_id) == before
    operation(agent, monkeypatch, 'save_research_follow_up', {
        'action': 'attach', 'question_id': question_id, 'source_artifact_id': replacement,
        'replacement_reason': 'The completed record supersedes the schedule.'})
    reopened = last_result(agent)
    assert not reopened.get('error'), reopened
    assert reopened['question']['status'] == 'open'
    assert reopened['question']['reopened_by']['source_artifact_id'] == replacement
    operation(agent, monkeypatch, 'save_research_follow_up', {
        'action': 'resolve', 'question_id': question_id, 'outcome': 'answered',
        'finding': 'The test completed with the new record.', 'evidence_artifact_id': other,
        'quote': 'Other text.'})
    unassociated = last_result(agent)
    assert unassociated['code'] == 'research_replacement_reason_required'
    assert {(tuple(issue['path']), issue['code']) for issue in unassociated['issues']} == {
        (('replacement_reason',), 'required_for_replacement'),
        (('evidence_artifact_id',), 'replacement_not_attached')}
    assert 'action=attach' in unassociated['next_action'] and 'replacement_reason' in unassociated['next_action']
    assert other in [item['evidence_artifact_id'] for item in unassociated['available_choices']['original_reads']]
    assert research_follow_up.validate_question(agent, question_id)['status'] == 'open'
    operation(agent, monkeypatch, 'save_research_follow_up', {
        'action': 'resolve', 'question_id': question_id, 'outcome': 'answered',
        'finding': 'The test completed.', 'evidence_artifact_id': replacement,
        'quote': 'The test was completed.', 'replacement_reason': 'The completed record supersedes the schedule.'})
    assert not last_result(agent).get('error'), last_result(agent)
    assert research_follow_up.validate_question(agent, question_id)['status'] == 'answered'


@pytest.fixture
def incident_draft_with_review(app, request):
    app.config['WORKSPACE_SAVED_DRAFT_REVIEW'] = True
    return request.getfixturevalue('source_draft')


def test_follow_up_outcome_invalidates_prior_draft_review_even_without_another_read(incident_draft_with_review, monkeypatch):
    row = incident_draft_with_review
    original = AgentArtifact.query.filter_by(run_id=row.id, kind='source').one()
    draft_before = state(row)['draft']
    question_id = save_question(row, monkeypatch, question='What happened at 09:42?',
                                consequence='Ensure the report distinguishes initiating rollback from confirming recovery.',
                                origin_artifact_id=original.id, source_artifact_id=original.id)
    first = review(row, monkeypatch)
    finding = 'The event at 09:42 was the start of rollback.'
    assert not answer(row, monkeypatch, question_id, original.id, SOURCE, finding).get('error')
    assert complete(row, monkeypatch, first['artifact_id']) == {'continued': True}
    assert last_result(row)['code'] == 'stale_draft_review'
    assert state(row)['draft'] == draft_before
    assert not state(row)['chat_history']
    final = review(row, monkeypatch)
    assert complete(row, monkeypatch, final['artifact_id']) == {'completed': True}
    assert state(row)['draft']['markdown'] == REPORT
    assert finding in MarkdownIt().render(state(row)['chat_history'][0][1])


def test_completion_detects_unregistered_later_docket_document(agent, monkeypatch):
    sources = audit_with_results(agent, monkeypatch)
    assert not sources[LATER_ORDER].get('date')
    july = read_authority(agent, monkeypatch, sources[JULY_URL])
    assert july['text'] == JULY_TEXT
    question = pending_question(agent, monkeypatch)
    question_id = question['question_id']
    assert LATER_ORDER in json.dumps(question)
    assert UNRELATED not in json.dumps(question)
    wrong = answer(agent, monkeypatch, question_id, july['passage_artifact_id'],
                   'The Motion for Stay Pending Appeal is denied.', CORRECTED_DISPOSITION)
    assert wrong['error'], wrong
    later = read_authority(agent, monkeypatch, sources[LATER_ORDER])
    assert later['text'] == LATER_TEXT
    assert not answer(agent, monkeypatch, question_id, later['passage_artifact_id'],
                      'The Court dismisses Camshaft’s contempt appeal.', CORRECTED_DISPOSITION).get('error')
    assert publish(agent, monkeypatch) == {'completed': True}
    assert len(state(agent)['chat_history']) == 1
    reply = state(agent)['chat_history'][0][1]
    assert CORRECTED_DISPOSITION in reply
    assert LATER_ORDER in reply


def test_multiple_selections_cannot_waive_docket_identity_proof(agent, monkeypatch):
    sources = audit_with_results(agent, monkeypatch)
    july = read_authority(agent, monkeypatch, sources[JULY_URL])
    question = pending_question(agent, monkeypatch)
    def selection(read):
        return {'artifact_id': read['passage_artifact_id'], 'passage_ids': [
            p['passage_id'] for c in read['passage_catalogues'] for p in c['catalogue']['passages']]}
    resolution = {'action': 'resolve', 'question_id': question['question_id'], 'outcome': 'answered',
                  'finding': CORRECTED_DISPOSITION}
    operation(agent, monkeypatch, 'save_research_follow_up', {**resolution, 'evidence_selections': [selection(july)]})
    assert last_result(agent).get('error')
    later = read_authority(agent, monkeypatch, sources[LATER_ORDER])
    operation(agent, monkeypatch, 'save_research_follow_up', {**resolution,
        'evidence_selections': [selection(july), selection(later)]})
    result = last_result(agent)
    assert not result.get('error'), result
    assert {p['artifact_id'] for p in result['question']['evidence_items']} == {
        july['passage_artifact_id'], later['passage_artifact_id']}


def test_unrelated_source_is_not_reported_as_a_docket_follow_up(agent, monkeypatch):
    sources = audit_with_results(agent, monkeypatch)
    read_authority(agent, monkeypatch, sources[LATER_ORDER])
    assert publish(agent, monkeypatch) == {'completed': True}


def test_a_real_terminal_read_failure_supports_an_unresolved_outcome(agent, monkeypatch):
    sources = audit_with_results(agent, monkeypatch, missing=True)
    read_authority(agent, monkeypatch, sources[JULY_URL])
    unrelated_step = AgentStep.query.filter_by(run_id=agent.id, name='read_authority').one().id
    question_id = pending_question(agent, monkeypatch)['question_id']
    resolution = {'action': 'resolve', 'question_id': question_id, 'outcome': 'unresolved',
                  'reason': 'read_failed', 'finding': 'Document 59 is unavailable, so the later disposition remains unverified.'}

    assert operation(agent, monkeypatch, 'save_research_follow_up', {
        **resolution, 'attempt_step_id': unrelated_step,
    }) == {'continued': True}
    assert last_result(agent)['error']
    failed = read_authority(agent, monkeypatch, sources[LATER_ORDER])
    assert failed['read_status'] == 'source_unavailable'
    failed_step = AgentStep.query.filter_by(run_id=agent.id, name='read_authority').order_by(
        AgentStep.sequence.desc()).first().id
    assert operation(agent, monkeypatch, 'save_research_follow_up', {
        **resolution, 'attempt_step_id': failed_step,
    }) == {'continued': True}
    assert not last_result(agent).get('error')
    assert publish(agent, monkeypatch) == {'completed': True}
    assert resolution['finding'] in state(agent)['chat_history'][0][1]


def test_general_web_lead_without_original_reader_can_be_closed_with_a_gap(agent, monkeypatch):
    lead = 'https://example.test/incident-report'
    monkeypatch.setattr(base, 'web_search_completion', lambda *args, **kwargs: (
        'The search found a possible incident report.', {'sources': [{'url': lead}]}))
    assert operation(agent, monkeypatch, 'web_search', {'query': 'Find the original incident report.'}) == {'continued': True}
    search = last_result(agent)['artifact_id']
    question_id = save_question(agent, monkeypatch, question='Did the incident report confirm recovery?',
                                consequence='Determine whether recovery was confirmed.', origin_artifact_id=search,
                                source_artifact_id=search, source_id=lead)
    assert pending_question(agent, monkeypatch)['question_id'] == question_id
    limitation = 'The original incident report was unavailable through the current reader, so recovery remains unverified.'
    assert operation(agent, monkeypatch, 'save_research_follow_up', {
        'action': 'resolve', 'question_id': question_id, 'outcome': 'unresolved',
        'reason': 'unsupported_source', 'finding': limitation,
    }) == {'continued': True}
    assert not last_result(agent).get('error')
    assert publish(agent, monkeypatch) == {'completed': True}
    assert limitation in state(agent)['chat_history'][0][1]


def test_no_results_disposition_requires_linked_successful_web_search(agent, monkeypatch):
    monkeypatch.setattr(base, 'web_search_completion', lambda *args, **kwargs: (
        'The search did not locate the incident report.', {'sources': []}))
    question_id = save_question(agent, monkeypatch, question='Did the incident report confirm recovery?',
                                consequence='Determine whether recovery was confirmed.')
    search = {'query': 'Find the original incident report.'}
    resolution = {'action': 'resolve', 'question_id': question_id, 'outcome': 'unresolved',
                  'reason': 'no_search_results', 'finding': 'The web search did not locate the original incident report.'}
    assert operation(agent, monkeypatch, 'web_search', search) == {'continued': True}
    assert operation(agent, monkeypatch, 'save_research_follow_up', {
        **resolution, 'attempt_step_id': last_result(agent)['research_observation_id'],
    }) == {'continued': True}
    error = last_result(agent)
    assert error['error'] and error['code'] == 'research_no_search_results_invalid'
    assert error['issues'][0]['path'] == ['attempt_step_id']
    assert 'not linked' in error['message']
    assert error['available_choices']['linked_searches'] == []

    assert operation(agent, monkeypatch, 'web_search', {**search, 'follow_up_id': question_id}) == {'continued': True}
    observation = last_result(agent)
    assert not observation['error'] and not observation['results']
    assert operation(agent, monkeypatch, 'save_research_follow_up', {
        **resolution, 'attempt_step_id': observation['research_observation_id'],
    }) == {'continued': True}
    assert not last_result(agent).get('error')

    assert publish(agent, monkeypatch) == {'completed': True}
    assert resolution['finding'] in state(agent)['chat_history'][0][1]


def test_no_results_rejects_linked_search_with_results_and_accepts_supported_gap(agent, monkeypatch):
    monkeypatch.setattr(base, 'web_search_completion', lambda *args, **kwargs: (
        'The search found a possible incident report.',
        {'sources': [{'url': 'https://example.test/incident-report'}]}))
    question_id = save_question(agent, monkeypatch, question='Did the incident report confirm recovery?',
                                consequence='Determine whether recovery was confirmed.')
    assert operation(agent, monkeypatch, 'web_search', {
        'query': 'Find the original incident report.', 'follow_up_id': question_id}) == {'continued': True}
    search = last_result(agent)
    assert search['error'] is False and search['results']
    operation(agent, monkeypatch, 'save_research_follow_up', {
        'action': 'resolve', 'question_id': question_id, 'outcome': 'unresolved',
        'reason': 'no_search_results', 'finding': 'The search did not locate the incident report.',
        'attempt_step_id': search['research_observation_id']})
    error = last_result(agent)
    assert error['error'] and error['code'] == 'research_no_search_results_invalid'
    assert error['issues'][0]['code'] == 'no_search_results_not_established'
    assert 'returned results or leads' in error['message']
    linked = error['available_choices']['linked_searches']
    assert linked == [{'attempt_step_id': search['research_observation_id'], 'tool': 'web_search',
                       'has_results': True, 'has_more': False, 'failed': False,
                       'eligible_for_no_search_results': False}]
    evidence = read_document(agent, monkeypatch, 'report-notes.txt', 'The report says recovery is unconfirmed.')
    assert operation(agent, monkeypatch, 'save_research_follow_up', {
        'action': 'resolve', 'question_id': question_id, 'outcome': 'unresolved',
        'reason': 'insufficient_evidence', 'finding': 'The original report does not confirm recovery.',
        'evidence_artifact_id': evidence, 'quote': 'The report says recovery is unconfirmed.'}) == {'continued': True}
    saved = last_result(agent)
    assert not saved.get('error'), saved
    assert saved['question']['status'] == 'unresolved'
    assert saved['question']['reason'] == 'insufficient_evidence'
    assert saved['question']['evidence']['artifact_id'] == evidence


def test_linked_upload_search_cannot_report_no_results_until_continuation_finishes(agent, monkeypatch):
    text = 'Rollback was initiated. ' * 300
    file_id = add_input(agent, monkeypatch, 'activity-log.txt', text.encode())
    monkeypatch.setitem(current_app.config, 'SOURCE_SEARCH_RESPONSE_TOKENS', 1400)
    load_document = agent_tools.Operations.document

    def page_document(ops, file_id):
        value = load_document(ops, file_id)
        value['manifest'] = manifest_from_blocks([{'text': text, 'page': 1}])
        return value

    monkeypatch.setattr(agent_tools.Operations, 'document', page_document)
    question_id = save_question(agent, monkeypatch, question='Does the activity log establish the service recovery time?',
                                consequence='Check whether the incident summary can state a recovery time.')
    linked = search_request('recovery', queries=['recovery confirmed'], phrase='service recovery was confirmed')
    other = search_request('rollback', queries=[], locations=[location('pdf_page', '1', file_id)])
    args = arguments({**linked, 'follow_up_id': question_id}, other, files=[file_id])
    assert operation(agent, monkeypatch, 'search_sources', args) == {'continued': True}
    page = last_result(agent)
    assert page['has_more'] and page['results']
    assert all(all(attr['request_id'] == 'rollback' for attr in result['attributions']) for result in page['results'])
    resolution = {'action': 'resolve', 'question_id': question_id, 'outcome': 'unresolved', 'reason': 'no_search_results',
                  'finding': 'The activity log does not establish the service recovery time.'}
    assert operation(agent, monkeypatch, 'save_research_follow_up', {
        **resolution, 'attempt_step_id': page['research_observation_id'],
    }) == {'continued': True}
    error = last_result(agent)
    assert error['error'] and error['code'] == 'research_no_search_results_invalid'
    assert 'more results' in error['message']
    assert error['available_choices']['linked_searches'][0]['has_more'] is True
    assert error['available_choices']['linked_searches'][0]['eligible_for_no_search_results'] is False

    for _ in range(16):
        if not page['has_more']:
            break
        assert operation(agent, monkeypatch, 'search_sources', {'action': 'continue', 'file_ids': [], 'requests': [],
            'continuation_id': page['continuation_id']}) == {'continued': True}
        page = last_result(agent)
        assert not page.get('error'), page
    assert not page['has_more']
    assert operation(agent, monkeypatch, 'save_research_follow_up', {
        **resolution, 'attempt_step_id': page['research_observation_id'],
    }) == {'continued': True}
    assert not last_result(agent).get('error'), last_result(agent)
    assert publish(agent, monkeypatch) == {'completed': True}
    assert resolution['finding'] in state(agent)['chat_history'][0][1]


def test_read_emergent_incident_question_requires_exact_quote_and_appears_in_reply(agent, monkeypatch):
    first_read = read_document(agent, monkeypatch, 'early-timeline.txt', INITIAL_TIMELINE)
    open_args = {'question': 'When was incident recovery confirmed?', 'consequence': 'Correct the report’s recovery time.',
                 'origin_artifact_id': first_read}
    question_id = save_question(agent, monkeypatch, **open_args)
    assert save_question(agent, monkeypatch, **open_args) == question_id
    assert pending_question(agent, monkeypatch)['question_id'] == question_id
    corrected = read_document(agent, monkeypatch, 'confirmed-timeline.txt', CORRECTED_TIMELINE)
    assert operation(agent, monkeypatch, 'save_research_follow_up', {
        'action': 'attach', 'question_id': question_id, 'source_artifact_id': corrected,
    }) == {'continued': True}
    assert not last_result(agent).get('error')
    invented = answer(agent, monkeypatch, question_id, corrected, 'Recovery was confirmed at 09:59.', CORRECTED_FINDING)
    assert invented['error'], invented
    assert not answer(agent, monkeypatch, question_id, corrected,
                      'Recovery was confirmed at 09:58.', CORRECTED_FINDING).get('error')
    assert publish(agent, monkeypatch, 'Review complete.') == {'completed': True}
    reply = MarkdownIt().render(state(agent)['chat_history'][0][1])
    assert CORRECTED_FINDING in reply
    assert 'confirmed-timeline.txt' in reply


def test_not_needed_must_cite_a_later_user_clarification(agent, app, monkeypatch):
    original = read_document(agent, monkeypatch, 'timeline.txt', INITIAL_TIMELINE)
    question_id = save_question(agent, monkeypatch, question='When was recovery confirmed?',
                                consequence='Correct the incident timeline.', origin_artifact_id=original)
    resolution = {'action': 'resolve', 'question_id': question_id, 'outcome': 'not_needed', 'reason': 'scope_changed',
                  'finding': 'The requested summary now covers the start of rollback only.'}
    assert operation(agent, monkeypatch, 'save_research_follow_up', resolution) == {'continued': True}
    assert last_result(agent)['error']
    assert operation(agent, monkeypatch, 'request_user_input', {
        'question': 'Should the report include recovery or cover the start of rollback only?', 'options': [],
    }) == {'awaiting_confirmation': True}
    clarification = AgentStep.query.filter_by(run_id=agent.id, name='request_user_input').one()
    response = app.test_client().post(f'/api/workspace/runs/{agent.id}/confirm',
                                     json={'decision': {'answer': 'Cover the start of rollback only.'}})
    assert response.status_code == 200
    assert operation(agent, monkeypatch, 'save_research_follow_up', {
        **resolution, 'clarification_step_id': clarification.id, 'quote': 'Cover the start of rollback only.',
    }) == {'continued': True}
    assert not last_result(agent).get('error')
    operation(agent, monkeypatch, 'save_research_follow_up', {
        'action': 'attach', 'question_id': question_id, 'source_artifact_id': original,
        'replacement_reason': 'Reinterpret the same passage and restore the excluded recovery issue.'})
    from backend.util import research_follow_up
    assert research_follow_up.validate_question(agent, question_id)['status'] == 'not_needed'
    assert publish(agent, monkeypatch, 'The incident summary covers the start of rollback.') == {'completed': True}


def test_retry_retains_follow_up_and_does_not_execute_old_completion(agent, app, monkeypatch):
    first_read = read_document(agent, monkeypatch, 'early-timeline.txt', INITIAL_TIMELINE)
    question_id = save_question(agent, monkeypatch, question='When was recovery confirmed?',
                                consequence='Correct the incident timeline.', origin_artifact_id=first_read)
    assert pending_question(agent, monkeypatch)['question_id'] == question_id
    assert publish(agent, monkeypatch) == {'stopped': True}
    rejected = AgentStep.query.filter_by(run_id=agent.id, name='complete_task').order_by(AgentStep.sequence.desc()).first()
    assert rejected.state == 'ready'
    assert app.test_client().post(f'/api/workspace/runs/{agent.id}/retry').status_code == 200
    assert pending_question(agent, monkeypatch)['question_id'] == question_id


def test_compaction_pins_open_question_even_when_summary_omits_it(agent, monkeypatch):
    from backend.ai import token_budget
    from tests.test_agent_context import add_group, checkpoint, prepare, small_context_window, summary_provider

    first_read = read_document(agent, monkeypatch, 'early-timeline.txt', INITIAL_TIMELINE)
    question = 'When was recovery confirmed?'
    question_id = save_question(agent, monkeypatch, question=question,
                                consequence='Correct the incident timeline.', origin_artifact_id=first_read)
    registration = AgentStep.query.filter_by(run_id=agent.id, name='save_research_follow_up').one()
    add_group(agent, [{'text': 'retained unrelated background ' * 9000}], names=['list_documents'])
    window = small_context_window(agent) - token_budget.DEFAULT_OUTPUT_RESERVE + 256
    monkeypatch.setitem(token_budget.CONTEXT_LIMITS, 'context-test', window)
    summaries = summary_provider(monkeypatch, 'The mock summary omitted the research question.')
    messages = prepare(agent)
    assert summaries and checkpoint(agent)['through_sequence'] >= registration.sequence
    system_context = '\n'.join(item['content'] for item in messages if isinstance(item.get('content'), str))
    assert question_id in system_context
    assert question in system_context
