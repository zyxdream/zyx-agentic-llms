"""Scoped retrieval uses canonical coordinates and no model/provider calls."""
import copy
import json

import pytest
from flask import current_app
from pydantic import ValidationError

from backend.ai import agent_tools, base
from backend.ai.token_budget import estimate_text_tokens
from backend.util import scoped_retrieval as search
from backend.util import workspace_service as service
from backend.util.attachment_parser import manifest_from_blocks
from tests.test_agent_controller import agent, operation, last_result, tick, call
from tests.test_document_preparation import app


def document(uid='a', items=None, format=None):
    manifest = manifest_from_blocks(items or [{'text': 'Notice requires payment unless an exception applies.'}])
    if format:
        manifest['source_format'] = format
    return {'file_id': uid, 'artifact_id': 'version-' + uid, 'filename': uid + '.txt', 'manifest': manifest}


def request(rid='r', *, queries=None, phrase=None, locations=None, use=None):
    return {'request_id': rid, 'question': 'Find the requested evidence.',
            'query_candidates': ['notice'] if queries is None else queries,
            'exact_phrase': phrase, 'locations': locations or [],
            'location_use': use or ('restrict' if locations else 'none')}


def location(kind, value, uid='a', part=None):
    return {'file_id': uid, 'kind': kind, 'value': value, 'part': part}


def arguments(*requests, files=None):
    return {'action': 'new', 'file_ids': files or [], 'requests': list(requests), 'continuation_id': None}


def pages(documents, args, allowance=8000):
    state = search.build_state(documents, args, allowance)
    seen = []
    for n in range(200):
        response, state = search.pack_page(state, documents, f'next-{n}')
        assert estimate_text_tokens(service.encode(response)) <= allowance
        assert response['budget']['estimated_tokens_used'] == estimate_text_tokens(service.encode(response))
        seen.append(response)
        if not response['has_more']:
            return seen
    pytest.fail('Pagination did not make progress')


@pytest.mark.parametrize('mutate', [
    lambda a: a.update(action='continue', continuation_id='saved'),
    lambda a: a.update(continuation_id='saved'),
    lambda a: a['requests'].append(copy.deepcopy(a['requests'][0])),
    lambda a: a['requests'][0].update(query_candidates=['   ']),
    lambda a: a['requests'][0].update(query_candidates=[]),
    lambda a: a['requests'][0].update(locations=[location('block', 'b000001')]),
    lambda a: a['requests'][0].update(location_use='restrict'),
])
def test_invalid_structured_requests_are_rejected(mutate):
    args = arguments(request())
    mutate(args)
    with pytest.raises((ValueError, ValidationError)):
        agent_tools.arguments('search_sources', args)


def test_legacy_calls_adapt_but_new_schema_only_advertises_structured_arguments():
    args = agent_tools.arguments('search_sources', {'file_ids': [], 'queries': ['notice', 'payment']})
    assert args.action == 'new' and args.requests[0].query_candidates == ['notice', 'payment']
    schema = next(t for t in agent_tools.definitions() if t['name'] == 'search_sources')['parameters']
    assert set(schema['properties']) == {'action', 'file_ids', 'requests', 'continuation_id'}
    def strict(node):
        if isinstance(node, dict):
            if node.get('type') == 'object':
                assert node['additionalProperties'] is False
                assert set(node['properties']) == set(node['required'])
            for v in node.values():
                strict(v)
        elif isinstance(node, list):
            for v in node:
                strict(v)
    strict(schema)
    agent_tools.arguments('search_sources', {'action': 'continue', 'file_ids': [], 'requests': [], 'continuation_id': 'saved'})


def test_multiple_files_and_locations_have_independent_outcomes():
    docs = {uid: document(uid, [{'text': f'{uid} Notice terms.', 'page': 1},
                               {'text': f'{uid} Payment terms.', 'page': 2}]) for uid in ('a', 'b')}
    args = arguments(request(locations=[location('pdf_page', '1'), location('pdf_page', '2', 'b')]))
    page = pages(docs, args)[0]
    outcomes = page['requests'][0]['location_outcomes']
    assert [o['status'] for o in outcomes] == ['resolved', 'resolved']
    assert [o['match_count'] for o in outcomes] == [1, 0]
    assert all(r['file_id'] == 'a' for r in page['results'])
    assert 'Payment' not in ''.join(r['excerpt'] for r in page['results'])


def test_hint_prioritizes_location_then_reports_broader_matches():
    doc = document(items=[{'text': 'Notice here.', 'page': 1}, {'text': 'Notice elsewhere.', 'page': 2}])
    page = pages({'a': doc}, arguments(request(locations=[location('pdf_page', '1')], use='hint')))[0]
    attrs = [a for r in page['results'] for a in r['attributions']]
    assert attrs[0]['in_hinted_location'] is True
    assert any(a['in_hinted_location'] is False and a['location_index'] is None for a in attrs)


def test_unresolved_paragraph_does_not_use_extraction_index_or_broaden():
    doc = document(items=[{'text': '59. Notice requires payment.', 'paragraph': 59, 'extraction_index': 59}])
    page = pages({'a': doc}, arguments(request(locations=[location('document_paragraph', '59')])))[0]
    assert not page['results']
    assert page['requests'][0]['location_outcomes'][0]['status'] == 'unresolved'
    assert page['execution']['requested_scope_searched'] is False


def test_native_numbering_headings_page_labels_and_tables_resolve():
    doc = document(items=[{'text': 'Notice', 'heading': 'Notice', 'level': 1, 'part': 'body',
                           'numbering': {'status': 'resolved', 'label': '59.', 'template': '%1.'}},
                          {'text': 'Terms.', 'part': 'body', 'table_id': 'table-1'},
                          {'text': 'Other', 'heading': 'Other', 'level': 1, 'part': 'body'}], format='docx')
    m = doc['manifest']
    m['structure'] = {'tables': [{'id': 'table-1', 'parent_table_id': None}]}
    assert search.resolve_location(m, location('document_paragraph', '59'))['status'] == 'resolved'
    heading = search.resolve_location(m, location('heading', 'Notice'))['candidates'][0]
    assert heading['end'] == m['blocks'][1]['end']
    table = search.resolve_location(m, location('docx_table', 'table-1'))['candidates'][0]
    assert m['text'][table['start']:table['end']] == 'Terms.'
    pdf = document(items=[{'text': 'Page content.', 'page': 2}])['manifest']
    pdf['structure'] = {'pages': [{'page': 2, 'page_label': 'Exhibit-10'}]}
    assert search.resolve_location(pdf, location('page_label', 'Exhibit-10'))['status'] == 'resolved'


def test_ambiguous_headings_return_candidates_without_searching_them():
    doc = document(items=[{'text': 'Notice', 'heading': 'Notice', 'level': 1},
                          {'text': 'Notice', 'heading': 'Notice', 'level': 1}], format='docx')
    page = pages({'a': doc}, arguments(request(locations=[location('heading', 'Notice')])))[0]
    assert not page['results']
    assert page['requests'][0]['location_outcomes'][0]['status'] == 'ambiguous'
    assert len(page['requests'][0]['location_outcomes'][0]['candidates']) == 2


def test_historical_inferred_heading_is_not_reported_as_native_structure():
    doc = document(items=[{'text': 'NOTICE', 'heading': 'NOTICE', 'level': 1}])
    doc['manifest']['parser_version'] = 'attachment-blocks-v3'
    page = pages({'a': doc}, arguments(request(locations=[location('heading', 'NOTICE')])))[0]
    assert not page['results']
    assert page['requests'][0]['location_outcomes'][0]['status'] == 'unresolved'
    discovered = pages({'a': doc}, arguments(request()))[0]
    assert discovered['results']
    assert all('heading' not in loc for r in discovered['results'] for loc in r['native_locations'])


def test_phrase_methods_preserve_original_offsets_and_occurrences():
    text = 'prior notice. PRIOR\n   NOTICE. prior notice.'
    doc = document(items=[{'text': text}])
    page = pages({'a': doc}, arguments(request(queries=[], phrase='prior notice')))[0]
    attrs = [a for r in page['results'] for a in r['attributions']]
    assert len(attrs) == 3
    assert {a['method'] for a in attrs} == {'literal_phrase', 'formatting_tolerant_phrase'}
    assert [text[a['match_range']['start']:a['match_range']['end']] for a in attrs].count('prior notice') == 2
    assert all(r['excerpt'] == text[r['offsets']['start']:r['offsets']['end']] for r in page['results'])


@pytest.mark.parametrize('text,query,found', [
    ('“PRIOR\n NOTICE”', '"prior notice"', True),
    ('Straße prior\u00ad notice', 'STRASSE prior notice', True),
    ('termi-\nnated', 'terminated', False),
    ('non-payment', 'nonpayment', False),
    ('notice prior', 'prior notice', False),
])
def test_existing_format_tolerance_without_word_substitution(text, query, found):
    doc = document(items=[{'text': text}])
    page = pages({'a': doc}, arguments(request(queries=[], phrase=query)))[0]
    assert bool(page['results']) is found


@pytest.mark.parametrize('format,same_cell,expected', [('docx', True, True), ('docx', False, False), (None, True, False)])
def test_phrase_crosses_only_known_structural_containers(format, same_cell, expected):
    doc = document(items=[{'text': 'prior', 'part': 'body', 'cell_id': 'a'},
                          {'text': 'notice', 'part': 'body', 'cell_id': 'a' if same_cell else 'b'}], format=format)
    page = pages({'a': doc}, arguments(request(queries=[], phrase='prior notice')))[0]
    assert bool(page['results']) is expected


@pytest.mark.parametrize('heading,wording', [
    ('Rule 5. Service and filing.', '(aa) Appearance and withdrawal require permission.'),
    ('5. Approval requirements', '(b) Approval requires a completed compatibility assessment.'),
])
def test_pdf_context_includes_heading_and_adjacent_pages_without_changing_match(heading, wording):
    doc = document(items=[{'text': 'Unrelated cover.', 'page': 1},
                          {'text': heading, 'page': 2},
                          {'text': 'See section 4 for a different requirement.', 'page': 2},
                          {'text': wording, 'page': 3},
                          {'text': 'Exception: an existing approval may remain effective.', 'page': 4},
                          {'text': 'Unrelated appendix.', 'page': 5}], format='pdf')
    word = 'withdrawal' if 'withdrawal' in wording else 'compatibility'
    result, = pages({'a': doc}, arguments(request(queries=[word])))[0]['results']
    assert heading in result['excerpt'] and 'Exception:' in result['excerpt']
    assert 'Unrelated' not in result['excerpt']
    assert result['attributions'][0]['match_range'] == {
        k: doc['manifest']['blocks'][3][k] for k in ('start', 'end')}
    assert result['read_more']['start'] == doc['manifest']['blocks'][1]['start']
    assert [p['page'] for p in result['native_locations']] == [2, 3, 4]
    restricted = pages({'a': doc}, arguments(request(queries=[word],
        locations=[location('pdf_page', '3')])))[0]['results'][0]
    assert heading not in restricted['excerpt'] and 'Exception:' not in restricted['excerpt']


def test_pdf_context_does_not_turn_adjacent_columns_into_a_phrase_match():
    doc = document(items=[{'text': 'prior', 'page': 1},
                          {'text': 'notice', 'page': 1}], format='pdf')
    assert not pages({'a': doc}, arguments(request(queries=[], phrase='prior notice')))[0]['results']
    result, = pages({'a': doc}, arguments(request(queries=['prior'])))[0]['results']
    assert 'prior' in result['excerpt'] and 'notice' in result['excerpt']
    assert result['attributions'][0]['match_range']['end'] == len('prior')


def test_recorded_section_and_parent_heading_context_excludes_next_section():
    from backend.util import source_context
    doc = document(items=[{'text': 'Policy', 'heading': 'Policy', 'level': 1},
                          {'text': 'Introduction.'},
                          {'text': 'Approval', 'heading': 'Approval', 'level': 2},
                          {'text': 'A compatibility assessment is required.'},
                          {'text': 'Exceptions', 'heading': 'Exceptions', 'level': 3},
                          {'text': 'An existing approval may satisfy the requirement.'},
                          {'text': 'Billing', 'heading': 'Billing', 'level': 2},
                          {'text': 'Unrelated billing details.'}], format='docx')
    result, = pages({'a': doc}, arguments(request(queries=['compatibility'])))[0]['results']
    assert result['excerpt'].startswith('Approval')
    assert 'existing approval' in result['excerpt'] and 'Billing' not in result['excerpt']
    rendered = source_context.format_document(doc, [result['offsets']], 'policy.docx')
    assert '[Recorded heading path: Policy > Approval]' in rendered


def test_unstructured_context_returns_neighboring_paragraphs_without_inventing_heading():
    doc = document(items=[{'text': 'Unrelated opening.'}, {'text': 'Requirement context.'},
                          {'text': 'The approval is conditional.'}, {'text': 'Exception context.'},
                          {'text': 'Unrelated ending.'}], format='txt')
    result, = pages({'a': doc}, arguments(request(queries=['conditional'])))[0]['results']
    assert result['excerpt'] == 'Requirement context.\n\nThe approval is conditional.\n\nException context.'


def test_shared_clipped_context_keeps_the_narrower_request_restriction():
    doc = document(items=[{'text': 'Notice conditions. ' * 1500, 'page': 1},
                          {'text': 'Outside the restricted block.', 'page': 1}], format='pdf')
    response = pages({'a': doc}, arguments(
        request('wide', locations=[location('pdf_page', '1')]),
        request('narrow', locations=[location('block', 'b000001')])), allowance=2300)[0]
    shared = [r for r in response['results'] if {a['request_id'] for a in r['attributions']} == {'wide', 'narrow'}]
    assert shared
    assert all(r['read_more']['end'] <= doc['manifest']['blocks'][0]['end'] for r in shared)


def test_no_per_document_quota_and_shared_excerpts_keep_every_match_range():
    doc = document(items=[{'text': f'Notice condition {i}.'} for i in range(25)])
    responses = pages({'a': doc}, arguments(request('a'), request('b', queries=['condition'])))
    attrs = [a for p in responses for r in p['results'] for a in r['attributions']]
    assert len([a for a in attrs if a['request_id'] == 'a']) == 25
    assert len([a for a in attrs if a['request_id'] == 'b']) == 25
    for page in responses:
        keys = [(r['file_id'], r['prepared_artifact_id'], tuple(r['offsets'].values())) for r in page['results']]
        assert len(keys) == len(set(keys))


def test_rounds_alternate_requests_then_locations():
    doc = document(items=[{'text': 'Notice payment.', 'page': i} for i in range(1, 5)])
    state = search.build_state({'a': doc}, arguments(
        request('A', locations=[location('pdf_page', '1'), location('pdf_page', '2')]),
        request('B', locations=[location('pdf_page', '3'), location('pdf_page', '4')])), 8000)
    hits = [e['value']['attribution'] for e in state['events'] if e['type'] == 'hit']
    assert [(a['request_id'], a['location_index']) for a in hits] == [('A', 0), ('B', 0), ('A', 1), ('B', 1)]


def test_large_location_is_delivered_in_full_across_bounded_pages():
    text = 'Condition and exception. ' * 1200
    doc = document(items=[{'text': text, 'page': 1}])
    responses = pages({'a': doc}, arguments(request(queries=[], locations=[location('pdf_page', '1')])), allowance=1600)
    assert len(responses) > 1
    excerpts = [r for p in responses for r in p['results']]
    assert ''.join(r['excerpt'] for r in excerpts) == text
    assert excerpts[0]['clipped']['after'] and not excerpts[0]['match_fully_displayed']


def test_metadata_is_paginated_without_dropping_unresolved_locations():
    locations = [location('document_paragraph', str(i)) for i in range(40)]
    responses = pages({'a': document()}, arguments(request(locations=locations)), allowance=1200)
    outcomes = [o for p in responses for r in p['requests'] for o in r['location_outcomes']]
    assert len(outcomes) == 40
    assert {o['location_index'] for o in outcomes} == set(range(40))


def test_restrict_windows_are_not_merged_outside_either_boundary():
    doc = document(items=[{'text': 'Notice one.', 'page': 1}, {'text': 'Notice two.', 'page': 2}], format='txt')
    page = pages({'a': doc}, arguments(request('a', locations=[location('pdf_page', '1')]),
                                    request('b', locations=[location('pdf_page', '2')])))[0]
    assert len(page['results']) == 2
    assert all(len(r['attributions']) == 1 for r in page['results'])


def test_continuation_is_durable_repeatable_and_checks_source_versions(agent, monkeypatch):
    monkeypatch.setitem(current_app.config, 'SOURCE_SEARCH_RESPONSE_TOKENS', 1400)
    uid = json.loads(agent.data_json)['document_snapshot']['files'][0]['file_id']
    original_document = agent_tools.Operations.document
    def large_document(ops, file_id):
        doc = original_document(ops, file_id)
        doc['manifest'] = manifest_from_blocks([{'text': 'Notice and conditions. ' * 1200, 'page': 1}])
        return doc
    monkeypatch.setattr(agent_tools.Operations, 'document', large_document)
    operation(agent, monkeypatch, 'search_sources', arguments(request(queries=[], locations=[location('pdf_page', '1', uid)]), files=[uid]))
    first = last_result(agent)
    assert first['has_more'] and not first.get('error')
    cont = {'action': 'continue', 'file_ids': [], 'requests': [], 'continuation_id': first['continuation_id']}
    operation(agent, monkeypatch, 'search_sources', cont)
    second = last_result(agent)
    assert not second.get('error')
    operation(agent, monkeypatch, 'search_sources', cont)
    assert last_result(agent) == second
    # A token from a different run must not become a general artifact reader.
    from backend.database import db
    from backend.models import AgentArtifact
    saved = db.session.get(AgentArtifact, cont['continuation_id'])
    value = json.loads(saved.content_json)
    value['versions'][uid] = 'wrong-version'
    saved.content_json = json.dumps(value)
    db.session.commit()
    operation(agent, monkeypatch, 'search_sources', cont)
    assert last_result(agent)['error'] is True


def test_locations_outside_selected_files_are_rejected(agent, monkeypatch):
    operation(agent, monkeypatch, 'search_sources', arguments(request(locations=[location('block', 'b000001', 'outside')])))
    assert last_result(agent)['error'] is True


def test_ambiguity_details_are_paginated_when_one_location_has_many_candidates():
    doc = document(items=[{'text': 'Repeated', 'heading': 'Repeated', 'level': 1} for _ in range(180)], format='docx')
    responses = pages({'a': doc}, arguments(request(locations=[location('heading', 'Repeated')])), allowance=1200)
    outcomes = [o for p in responses for r in p['requests'] for o in r['location_outcomes']]
    assert outcomes[0]['status'] == 'ambiguous' and outcomes[0]['candidate_count'] == 180
    candidates = [c for o in outcomes for c in o['candidates']]
    assert len(candidates) == 180


def test_extraction_gaps_are_visible_and_their_details_continue():
    doc = document()
    doc['manifest']['extraction'] = {'status': 'partial', 'gaps': [
        {'code': 'unreadable', 'page': i, 'message': 'Page could not be extracted.'} for i in range(30)]}
    responses = pages({'a': doc}, arguments(request()), allowance=1400)
    assert responses[0]['execution']['documents_with_extraction_gaps'] == 1
    details = [s['gap'] for p in responses for s in p['scope_details'] if 'gap' in s]
    assert len(details) == 30


def test_large_first_request_does_not_starve_second_request():
    doc = document(items=[{'text': 'Notice ' * 2000, 'page': 1}, {'text': 'Payment.', 'page': 2}])
    response = pages({'a': doc}, arguments(
        request('A', locations=[location('pdf_page', '1')]),
        request('B', queries=['payment'], locations=[location('pdf_page', '2')])), allowance=2600)[0]
    assert {a['request_id'] for r in response['results'] for a in r['attributions']} == {'A', 'B'}


def test_phrase_search_does_not_turn_section_summary_into_original_evidence():
    doc = document(items=[{'text': 'The source says something different.'}])
    doc['navigation_sections'] = [{'id': 'section', 'content': 'prior notice', 'start': 0, 'end': len(doc['manifest']['text'])}]
    assert not pages({'a': doc}, arguments(request(queries=[], phrase='prior notice')))[0]['results']


def test_clipped_shared_block_reuses_text_but_preserves_separate_query_attribution():
    doc = document(items=[{'text': 'Notice payment ' * 1500}])
    response = pages({'a': doc}, arguments(request('A'), request('B', queries=['payment'])), allowance=2300)[0]
    attrs = [a for r in response['results'] for a in r['attributions']]
    assert {a['request_id'] for a in attrs} == {'A', 'B'}
    assert len(response['results']) == 1
    assert not response['results'][0]['match_fully_displayed']


def test_continuation_cannot_read_an_unrelated_run_artifact(agent, monkeypatch):
    from backend.database import db
    from backend.models import AgentArtifact, AgentStep, WorkspaceRun
    from backend.util import workspace_service as service
    clone = WorkspaceRun(id='unrelated-run', user_id=1, chat_thread_id=2, status='completed',
        data_json='{}', payload_json='{}', draft_hash='unused', last_progress_at=service.now(),
        created_at=service.now(), updated_at=service.now(), deadline=service.now())
    db.session.add(clone)
    db.session.flush()
    # Use an existing step identity; the token is still scoped by its run.
    operation(agent, monkeypatch, 'list_documents', {})
    step = AgentStep.query.filter_by(run_id=agent.id).first()
    token = AgentArtifact(id='unrelated-search', run_id=clone.id, step_id=step.id,
        kind=search.STATE_KIND, content_json='{}', created_at=service.now())
    db.session.add(token)
    db.session.commit()
    operation(agent, monkeypatch, 'search_sources', {'action': 'continue', 'file_ids': [], 'requests': [], 'continuation_id': token.id})
    assert last_result(agent)['error'] is True


def test_search_navigation_cannot_be_supplied_as_source_material(agent, monkeypatch):
    monkeypatch.setitem(current_app.config, 'SOURCE_SEARCH_RESPONSE_TOKENS', 1400)
    uid = json.loads(agent.data_json)['document_snapshot']['files'][0]['file_id']
    original_document = agent_tools.Operations.document
    def source(ops, file_id):
        doc = original_document(ops, file_id)
        doc['manifest'] = manifest_from_blocks([{'text': 'Notice conditions. ' * 1200, 'page': 1}])
        return doc
    monkeypatch.setattr(agent_tools.Operations, 'document', source)
    operation(agent, monkeypatch, 'search_sources', arguments(request(queries=[], locations=[location('pdf_page', '1', uid)])))
    search_result = last_result(agent)
    assert 'search_result_artifact_id' not in search_result
    token = search_result['continuation_id']
    operation(agent, monkeypatch, 'analyze_material', {'instructions': 'Assess evidence.', 'material_ids': [token]})
    result = last_result(agent)
    assert result['error'] is True and result['code'] == 'navigation_artifact_not_material'
    assert 'navigation' in result['message']
    assert result['issues'][0]['path'] == ['material_ids', 0]
    assert result['issues'][0]['kind'] in (search.STATE_KIND, search.PAGE_KIND)
    assert any(item['file_id'] == uid for item in result['available_choices']['uploaded_sources'])
    assert result['available_choices']['valid_selected_ids'] == {'target_ids': [], 'material_ids': []}


def test_two_large_location_requests_share_displayed_text_without_losing_their_tails():
    text = 'Notice and exceptions. ' * 1200
    doc = document(items=[{'text': text, 'page': 1}])
    responses = pages({'a': doc}, arguments(
        request('A', queries=[], locations=[location('pdf_page', '1')]),
        request('B', queries=[], locations=[location('pdf_page', '1')])), allowance=2200)
    assert len(responses[0]['results']) == 1
    for rid in ('A', 'B'):
        spans = [r['offsets'] for p in responses for r in p['results']
                 if any(a['request_id'] == rid for a in r['attributions'])]
        cursor = 0
        for span in sorted(spans, key=lambda s: s['start']):
            assert span['start'] <= cursor
            cursor = max(cursor, span['end'])
        assert cursor == len(text)


def test_structured_observation_reaches_next_controller_unchanged(agent, monkeypatch):
    uid = json.loads(agent.data_json)['document_snapshot']['files'][0]['file_id']
    operation(agent, monkeypatch, 'search_sources', arguments(
        request('scoped', queries=['middle event'], locations=[location('block', 'b000001', uid)]), files=[uid]))
    expected = last_result(agent)
    assert expected['results'][0]['attributions'][0]['request_id'] == 'scoped'
    def next_decision(payload):
        observations = [json.loads(i['output']) for i in payload['input'] if i.get('type') == 'function_call_output']
        assert observations[-1] == expected
        span = expected['matches'][0]['ranges'][0]
        return call('read_sources', {'artifact_id': None, 'ranges': [{'file_id': uid, **span}], 'start': 0, 'end': None})
    monkeypatch.setattr(base, 'responses_completion', next_decision)
    assert tick(agent) == {'continued': True}
    assert tick(agent) == {'continued': True}
    assert 'middle event' in last_result(agent)['text']


def test_outcomes_distinguish_missing_index_value_and_evidence():
    doc = document(items=[{'text': '59. Notice.', 'page': 1}], format='pdf')
    assert search.resolve_location(doc['manifest'], location('document_paragraph', '59'))['reason'] == 'location_index_unavailable'
    assert search.resolve_location(doc['manifest'], location('pdf_page', '9'))['reason'] == 'location_value_unresolved'
    page = pages({'a': doc}, arguments(request(queries=['absent'], locations=[location('pdf_page', '1')])))[0]
    outcome = page['requests'][0]['location_outcomes'][0]
    assert outcome['status'] == 'resolved' and outcome['reason'] == 'no_matching_evidence'
    broad = pages({'a': doc}, arguments(request(queries=['absent'])))[0]
    assert broad['requests'][0]['location_outcomes'][0]['reason'] == 'no_matching_evidence'
    assert not broad['results']


@pytest.mark.parametrize('topic,rule,exception', [
    ('notice period', 'The ordinary notice period is thirty days.',
     'The notice period for temporary permits is sixty days, overriding Section 1.'),
    ('maintenance window', 'The ordinary maintenance window permits two hours.',
     'The maintenance window for a shared cluster is thirty minutes, overriding Section 1.'),
])
def test_original_search_and_read_recover_distant_exception_missing_from_navigation(agent, monkeypatch, topic, rule, exception):
    from backend.database import db
    from backend.models import DocumentSummarySegment
    from tests.test_agent_spreadsheets import add_input
    source = '\n\n'.join([f'Section 1. {rule}', *[
        f'Section {n}. ' + 'Unrelated administrative background. ' * 50 for n in range(2, 8)],
        f'Section 8. {exception}'])
    uid = add_input(agent, monkeypatch, 'operating-requirements.txt', source.encode())
    assert all(topic not in row.search_text for row in DocumentSummarySegment.query.filter_by(document_id=uid, kind='section'))
    operation(agent, monkeypatch, 'search_sources', arguments(request('rule-and-exceptions', queries=[topic]), files=[uid]))
    found = last_result(agent)
    assert not found.get('error'), found
    evidence = '\n'.join(result['excerpt'] for result in found['results'])
    assert rule in evidence and exception in evidence
    ranges = [span for match in found['matches'] for span in match['ranges']]
    operation(agent, monkeypatch, 'read_sources', {'artifact_id': None,
        'ranges': [{'file_id': uid, **span} for span in ranges], 'start': 0, 'end': None})
    read = last_result(agent)
    assert not read.get('error'), read
    assert rule in read['text'] and exception in read['text']
    assert all(ref['file_id'] == uid for ref in read['references'])
