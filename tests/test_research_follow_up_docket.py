"""Offline regressions for recognizing an unread filing from a supplied stay ruling."""

import json

import pytest

from backend.database import db
from backend.domains.legal import research_follow_up as docket
from backend.models import AgentArtifact, AgentStep
from backend.util import research_follow_up as registry, workspace_service as service
from tests.test_agent_controller import agent
from tests.test_document_preparation import app


STAY_URL = 'https://www.govinfo.gov/content/pkg/USCOURTS-ded-1_24-cv-00358/pdf/USCOURTS-ded-1_24-cv-00358-2.pdf'
JUSTIA = 'https://law.justia.com/cases/federal/district-courts/delaware/dedce/1%3A2024cv00358/85264/'


def _passage(url, entry, opening):
    return {
        'kind': 'authority_source', 'role': 'passage', 'read_status': 'passage_returned',
        'url': url, 'start': 0,
        'text': f'Case 1:24-cv-00358-MN Document {entry} Filed 07/18/24 Page 1 of 25\n{opening}',
    }


def test_docket_identity_requires_a_recognized_source_and_matching_original_header():
    candidate = docket.docket_identity_for_source({'url': JUSTIA + '59/#page=3'})
    assert candidate == ('ded', '1:2024cv00358', 59)
    assert docket.docket_identity_for_source({'url': STAY_URL}) is None
    assert docket.docket_identity_for_passage(_passage(STAY_URL, 26, 'Opinion')) == ('ded', '1:2024cv00358', 26)
    official = 'https://www.ded.uscourts.gov/sites/ded/files/opinions/24-358_0.pdf'
    assert docket.docket_identity_for_passage(_passage(official, 59, 'Opinion')) == candidate
    assert docket.docket_identity_for_passage(_passage(JUSTIA + '59/', 26, 'Opinion')) is None
    assert docket.docket_identity_for_passage(_passage(STAY_URL.replace('00358', '00359'), 26, 'Opinion')) is None
    assert docket.docket_identity_for_source({'url': 'https://example.test/' + JUSTIA}) is None
    headerless = {**_passage(JUSTIA + '59/', 59, 'Opinion'), 'text': 'Opinion text without a filing stamp'}
    assert docket.docket_identity_for_passage(headerless) is None
    assert docket.docket_identity_for_passage(headerless, allow_url_only=True) == candidate
    assert docket.docket_identity_for_passage({**headerless, 'url': official}, allow_url_only=True) is None
    assert docket.docket_identity_for_passage(_passage(JUSTIA + '59/', 26, 'Opinion'), allow_url_only=True) is None


def _ready(row, sequence, name, result):
    step = AgentStep(run_id=row.id, kind='tool', name=name, sequence=sequence, state='ready',
                     result_json=service.encode(result), created_at=service.now(), updated_at=service.now())
    db.session.add(step)
    db.session.flush()
    return step


def _artifact(row, step, value):
    saved = AgentArtifact(run_id=row.id, step_id=step.id, kind=value['kind'],
                          content_json=service.encode(value), created_at=service.now())
    db.session.add(saved)
    db.session.flush()
    return saved.id


def _observe(row, step, sources, observed):
    research_id = _artifact(row, step, {
        'kind': 'authority_research', 'sources': sources, 'queries': [{'source_ids': observed}],
        'review_scopes': {'audit': {'run_id': row.id, 'sequence': 1}},
    })
    step.result_json = service.encode({**json.loads(step.result_json), 'research_id': research_id})
    docket.observe(row, step)


@pytest.mark.parametrize('read_first', [False, True], ids=['search-then-read', 'read-then-search'])
def test_unrecorded_sullivan_lead_opens_once_in_either_order(agent, read_first):
    _ready(agent, 1, 'lookup_courtlistener_citations', {'review_scope_ids': ['audit']})
    first_step = _ready(agent, 2, 'read_authority' if read_first else 'search_legal_sources', {})
    last_step = _ready(agent, 3, 'search_legal_sources' if read_first else 'read_authority', {})
    read_step = first_step if read_first else last_step
    passage_id = _artifact(agent, read_step, _passage(
        STAY_URL, 26, 'Pending before the Court is the Motion for Stay Pending Appeal.'))
    read_step.result_json = service.encode({'read_status': 'passage_returned', 'passage_artifact_id': passage_id})
    anchor = {
        'id': 'stay', 'url': STAY_URL,
        'passage_artifact_ids': [passage_id],
    }
    candidates = [
        {'id': 'same-filing', 'url': JUSTIA + '26/'},
        {'id': 'later-filing', 'url': JUSTIA + '59/', 'title': JUSTIA + '59/'},
        {'id': 'duplicate', 'url': JUSTIA + '59/#page=4'},
        {'id': 'not-an-entry', 'url': STAY_URL.replace('-2.pdf', '-505.pdf')},
        {'id': 'different-office', 'url': JUSTIA.replace('/1%', '/2%') + '801/'},
        {'id': 'different-court', 'url': JUSTIA.replace('/delaware/dedce/', '/maryland/mddce/') + '802/'},
        {'id': 'never-returned', 'url': JUSTIA + '999/'},
    ]
    observed = ['stay', *(source['id'] for source in candidates if source['id'] != 'never-returned')]
    _observe(agent, first_step, [anchor] if read_first else candidates, [] if read_first else observed)
    assert registry.records(agent) == []
    _observe(agent, last_step, [anchor, *candidates], observed)
    question, = registry.records(agent)
    assert question['order'] == 59
    assert question['leads'][0]['source_id'] == 'later-filing'
    docket.observe(agent, last_step)
    assert registry.records(agent) == [question]
