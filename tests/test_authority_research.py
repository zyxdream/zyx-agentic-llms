"""Authority research uses real SQL artifacts with offline provider boundaries."""
import copy
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
import uuid

import pytest

from backend.database import db
from backend.models import AgentArtifact, AgentStep, Drafts
from backend.domains.legal import authority_sources as sources
from backend.domains.legal import authority_research as research
from backend.util import workspace_service as workflow, source_context
from tests.test_agent_controller import agent
from tests.test_document_preparation import app


CITATION = '123 U.S. 456'
REAL_DISCOVER_MENTIONS = research._discover_mentions
REAL_FETCH_SOURCE = sources.fetch_source


def target(text=None, **kwargs):
    return SimpleNamespace(**{'file_id': None, 'draft_id': None, 'text': text,
                              'start': None, 'end': None, **kwargs})


def lookup_args(text, research_id=None, mode='overview'):
    return SimpleNamespace(targets=[target(text)], purpose='Research the authorities as used in this text.',
                           research_id=research_id, mode=mode)


def step_ops(row):
    count = AgentStep.query.filter_by(run_id=row.id).count()
    step = AgentStep(id=str(uuid.uuid4()), run_id=row.id, sequence=count + 1,
        kind='tool', name='lookup_authorities', arguments_json='{}', state='running',
        created_at=workflow.now(), updated_at=workflow.now())
    db.session.add(step)
    db.session.commit()
    ops = SimpleNamespace(row=row, step=step, task=db.session.get(Drafts, row.draft_id),
        snapshot=json.loads(row.data_json)['document_snapshot'], model='gpt-6-luna', effort='medium')
    ops.model_setting = lambda name: {'model': 'gpt-6-luna', 'effort': 'medium'}
    def save(kind, value, artifact_id=None):
        uid = artifact_id or str(uuid.uuid4())
        db.session.add(AgentArtifact(id=uid, run_id=row.id, step_id=step.id,
            kind=kind, content_json=json.dumps(value), created_at=workflow.now()))
        return uid
    ops.save = save
    ops.document = lambda uid: source_context.document(ops.snapshot, uid)
    ops.target = lambda uid: {'title': 'Current', 'format_version': 2, 'source_format': 'markdown',
        'revision_id': 'original-revision', 'markdown': 'Current source text.'}
    return ops


@pytest.fixture
def ops(agent, monkeypatch):
    monkeypatch.setattr(research, '_discover_mentions', lambda *a, **kw: [])
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([], None))
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: {'results': [], 'error': None})
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: pytest.fail('Unexpected source fetch'))
    return step_ops(agent)


def record(uid):
    return json.loads(db.session.get(AgentArtifact, uid).content_json)


def case_result(status=200, name='Smith v. Jones', cluster_id=51, citation=CITATION):
    return {'citation': citation, 'normalized_citations': [citation], 'status': status,
        'start_index': 999_999, 'end_index': 1_000_001, 'error_message': '',
        'clusters': [] if cluster_id is None else [{'id': cluster_id, 'case_name': name,
            'absolute_url': f'/opinion/{cluster_id}/smith/', 'citations': [citation],
            'date_filed': '2020-01-02', 'court': 'Test court',
            'sub_opinions': [f'https://www.courtlistener.com/api/rest/v4/opinions/{cluster_id + 1}/']}]}


def web_result(url='https://court.example/opinion.pdf'):
    return {'type': 'web', 'provider': 'web', 'title': 'Official opinion', 'url': url,
            'snippet': 'A search preview is not opinion text.'}


def add_web_source(ops, monkeypatch, text='A cited case ' + CITATION):
    initial = research.lookup(ops, lookup_args(text))
    authority_ids = [item['id'] for item in initial['authorities']]
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: {'results': [web_result()], 'error': None})
    found = research.search(ops, SimpleNamespace(research_id=initial['research_id'], authority_ids=authority_ids,
        query='Smith Jones official opinion', provider='web'))
    return found['research_id'], found['sources'][0]['id']


def read_args(research_id, source_id, *, opinion_id=None, query=None, start=0):
    return SimpleNamespace(research_id=research_id, source_id=source_id, opinion_id=opinion_id, query=query, start=start)


def controller_headroom(ops, tokens):
    """A saved owning decision with a controlled amount of remaining context."""
    from backend.ai import token_budget, agent_tools
    from backend.util.agent_context import COMPACTION_RATIO
    ops.step.call_id = 'authority-reading-call'
    output = [{'type': 'function_call', 'call_id': ops.step.call_id, 'name': 'read_authority', 'arguments': '{}'}]
    model = ops.model_setting('controller')['model']
    allowance = token_budget.usable_input_budget({'model': model})
    sizing = {'model': model, 'usable_input_tokens': allowance,
        'estimated_input_tokens': int(allowance * COMPACTION_RATIO) - token_budget.estimate_text_tokens(output)
                                  - token_budget.SAFETY_MARGIN - tokens,
        'tool_schema_tokens': token_budget.estimate_text_tokens(agent_tools.definitions(ops.row))}
    model_step = AgentStep.query.filter_by(run_id=ops.row.id, kind='model').first()
    if model_step is None:
        model_step = AgentStep(id=str(uuid.uuid4()), run_id=ops.row.id, sequence=ops.step.sequence - 1,
            kind='model', name='choose_next_action', state='ready', created_at=workflow.now(), updated_at=workflow.now())
        db.session.add(model_step)
    model_step.result_json = json.dumps({'output': output, 'decision_diagnostics': {'context_budget': sizing}})
    db.session.commit()


def test_sequential_read_returns_whole_remaining_source_when_it_fits(ops, monkeypatch):
    rid, sid = add_web_source(ops, monkeypatch)
    body = 'Original source with relevant context. ' * 1200
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: {'status': 'read', 'text': body, 'sha256': 'original'})
    controller_headroom(ops, 30_000)
    result = research.read(ops, read_args(rid, sid, start=100))
    assert result['text'] == body[100:] and len(result['text']) > 12_000
    assert result['reading_context_complete'] and result['next_start'] is None
    assert result['reading_budget']['basis'] == 'controller_context'
    assert result['reading_budget']['estimated_reply_tokens'] <= 30_000
    assert result['reading_progress']['unique_returned_characters'] == len(body) - 100


def test_measured_query_keeps_heading_match_and_following_exception_together(ops, monkeypatch):
    from backend.util.attachment_parser import manifest_from_blocks
    rid, sid = add_web_source(ops, monkeypatch)
    manifest = manifest_from_blocks([
        {'page': 1, 'text': 'Unrelated cover.'},
        {'page': 2, 'text': '5. Approval requirements\n' + 'Background context. ' * 800},
        {'page': 3, 'text': 'A completed compatibility assessment is required.'},
        {'page': 4, 'text': 'An existing approval is an exception.'},
        {'page': 5, 'text': 'Unrelated appendix.'}])
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: {
        'status': 'read', 'text': manifest['text'], 'blocks': manifest['blocks'], 'sha256': 'original'})
    controller_headroom(ops, 20_000)
    result = research.read(ops, read_args(rid, sid, query='compatibility assessment'))
    assert len(result['text']) > 12_000 and '5. Approval' in result['text']
    assert 'An existing approval' in result['text'] and 'Unrelated' not in result['text']
    assert result['match_fully_displayed'] and result['reading_context_complete']
    assert result['continuation']['next_context_chunk'] is None
    assert result['next_start'] is not None  # Context complete is not source exhaustion.


def test_oversized_preceding_context_discloses_unseen_match_and_continues_without_gaps(ops, monkeypatch):
    from backend.ai import agent_tools
    from backend.util.attachment_parser import manifest_from_blocks
    rid, sid = add_web_source(ops, monkeypatch)
    manifest = manifest_from_blocks([
        {'page': 1, 'text': '5. Approval requirements\n' + 'Original explanation. ' * 1200},
        {'page': 2, 'text': 'A compatibility assessment is required.'},
        {'page': 3, 'text': 'An existing approval is an exception.'}])
    calls = []
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: (calls.append(1) or {
        'status': 'read', 'text': manifest['text'], 'blocks': manifest['blocks']}))
    controller_headroom(ops, 2000)
    page = research.read(ops, read_args(rid, sid, query='compatibility assessment'))
    assert not page['match_fully_displayed'] and not page['reading_context_complete']
    assert page['continuation']['next_occurrence']['start'] == page['match_end']
    pages = [page]
    while page['continuation']['next_context_chunk']:
        page = research.read(ops, agent_tools.arguments('read_authority', page['continuation']['next_context_chunk']))
        pages.append(page)
        assert len(pages) < 50
    assert all(a['end'] == b['start'] for a, b in zip(pages, pages[1:]))
    assert ''.join(p['text'] for p in pages) == manifest['text']
    assert pages[-1]['reading_context_complete'] and calls == [1]


@pytest.mark.parametrize('character,complete', [('a', True), ('证', False)])
def test_same_character_count_uses_actual_token_capacity(ops, monkeypatch, character, complete):
    rid, sid = add_web_source(ops, monkeypatch)
    body = character * 20_000
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: {'status': 'read', 'text': body, 'sha256': 'original'})
    controller_headroom(ops, 6000)
    result = research.read(ops, read_args(rid, sid))
    assert result['reading_context_complete'] is complete
    assert result['reading_budget']['estimated_reply_tokens'] <= 6000
    assert result['text'] == body[result['start']:result['end']]


def test_context_continuations_are_executable_bounded_and_reuse_cache(ops, monkeypatch):
    from backend.ai import agent_tools
    from backend.ai.token_budget import estimate_text_tokens
    rid, sid = add_web_source(ops, monkeypatch)
    body = '\n\n'.join(f'Paragraph {n}: ' + 'Context and qualification. ' * 25 for n in range(45))
    calls = []
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: (calls.append(1) or {
        'status': 'read', 'text': body, 'sha256': 'original'}))
    controller_headroom(ops, 2200)
    args = read_args(rid, sid)
    args.end = body.index('Paragraph 40')
    pages = []
    while True:
        page = research.read(ops, args)
        pages.append(page)
        assert page['reading_budget']['estimated_reply_tokens'] <= 2200
        assert estimate_text_tokens({'type': 'function_call_output', 'call_id': ops.step.call_id,
                                     'output': workflow.encode(page)}) <= 2200
        assert page['text'] == body[page['start']:page['end']]
        continuation = page['continuation']['next_context_chunk']
        if continuation is None:
            break
        assert continuation['end'] == body.index('Paragraph 40')
        args = agent_tools.arguments('read_authority', continuation)
        assert len(pages) < 45
    assert len(pages) > 1 and calls == [1]
    assert all(a['end'] == b['start'] for a, b in zip(pages, pages[1:]))
    assert pages[-1]['end'] == body.index('Paragraph 40')
    assert pages[-1]['next_start'] is not None and pages[-1]['continuation']['next_chunk'] is None
    assert pages[-1]['reading_progress']['unique_returned_characters'] == pages[-1]['end']


@pytest.mark.parametrize('available', [0, 100])
def test_capacity_error_retains_cache_without_marking_a_passage_read(ops, monkeypatch, available):
    from backend.util.tool_errors import ToolExecutionError
    rid, sid = add_web_source(ops, monkeypatch)
    calls = []
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: (calls.append(1) or {
        'status': 'read', 'text': 'Original approval requirements.', 'sha256': 'original'}))
    controller_headroom(ops, available)
    with pytest.raises(ToolExecutionError) as exc:
        research.read(ops, read_args(rid, sid))
    assert exc.value.details['code'] == 'authority_read_context_capacity'
    values = [json.loads(row.content_json) for row in AgentArtifact.query.filter_by(run_id=ops.row.id, kind=research.SOURCE_KIND)]
    assert any(value['role'] == 'source_cache' for value in values)
    assert not any(value['role'] == 'passage' for value in values)
    cached = record(exc.value.details['research_id'])
    source = next(value for value in cached['sources'] if value['id'] == sid)
    assert not source.get('reads') and not source['passage_artifact_ids']
    assert not any(authority['checking'].get('source_read') for authority in cached['authorities'])
    controller_headroom(ops, 10_000)
    result = research.read(ops, read_args(rid, sid))
    assert result['text'] == 'Original approval requirements.' and calls == [1]


@pytest.mark.parametrize('end,query', [(0, None), (2, 'approval'), (1000, None)])
def test_invalid_read_end_cannot_publish_a_passage(ops, monkeypatch, end, query):
    rid, sid = add_web_source(ops, monkeypatch)
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: {'status': 'read', 'text': 'Approval required.'})
    args = read_args(rid, sid, query=query)
    args.end = end
    with pytest.raises(ValueError):
        research.read(ops, args)
    assert not any(json.loads(a.content_json).get('role') == 'passage'
                   for a in AgentArtifact.query.filter_by(run_id=ops.row.id, kind=research.SOURCE_KIND))


@pytest.mark.parametrize('damage', ['missing', 'model_mismatch', 'malformed'])
def test_missing_or_wrong_model_sizing_uses_disclosed_legacy_fallback(ops, monkeypatch, damage):
    rid, sid = add_web_source(ops, monkeypatch)
    body = 'Original cached text. ' * 1800
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: {'status': 'read', 'text': body})
    controller_headroom(ops, 40_000)
    step = AgentStep.query.filter_by(run_id=ops.row.id, kind='model').one()
    value = json.loads(step.result_json)
    if damage == 'missing':
        value['decision_diagnostics'].pop('context_budget')
    elif damage == 'model_mismatch':
        value['decision_diagnostics']['context_budget']['model'] = 'another-model'
    else:
        value['decision_diagnostics']['context_budget'] = ['obsolete-format']
    step.result_json = json.dumps(value)
    db.session.commit()
    result = research.read(ops, read_args(rid, sid))
    assert len(result['text']) == research.PAGE_CHARACTERS
    assert result['reading_budget']['basis'] == result['reading_budget']['split_reason'] == 'legacy_unmeasured'
    assert result['reading_budget']['available_tokens'] is None


def test_ready_sibling_tool_results_consume_the_owning_decisions_headroom(ops):
    from backend.ai.token_budget import estimate_text_tokens
    from backend.util.tool_errors import controller_output
    controller_headroom(ops, 10_000)
    ops.step.sequence = 3
    result = json.dumps({'text': 'Earlier tool result. ' * 200, 'diagnostics': {'private': 'not in controller input'}})
    sibling = AgentStep(id=str(uuid.uuid4()), run_id=ops.row.id, sequence=1,
        kind='tool', name='list_documents', call_id='sibling', state='ready', result_json=result,
        created_at=workflow.now(), updated_at=workflow.now())
    db.session.add(sibling)
    model = AgentStep.query.filter_by(run_id=ops.row.id, kind='model').one()
    value = json.loads(model.result_json)
    old = estimate_text_tokens(value['output'])
    value['output'].append({'type': 'function_call', 'call_id': 'sibling', 'name': 'list_documents', 'arguments': '{}'})
    value['decision_diagnostics']['context_budget']['estimated_input_tokens'] -= estimate_text_tokens(value['output']) - old
    model.result_json = json.dumps(value)
    db.session.commit()
    consumed = estimate_text_tokens({'type': 'function_call_output', 'call_id': 'sibling', 'output': controller_output(result)})
    assert research._authority_read_budget(ops)['available_tokens'] == 10_000 - consumed


@pytest.mark.parametrize('case', ['paragraphs', 'unbroken_cjk'])
def test_frozen_reading_execution_metrics(ops, monkeypatch, case):
    import math
    import os
    import time
    from pathlib import Path
    from backend.ai import agent_tools
    body = ('\n\n'.join(f'Paragraph {n}. ' + 'Assessment conditions and exceptions. ' * 35 for n in range(30))
            if case == 'paragraphs' else '证' * 16_000)
    available = 30_000 if case == 'paragraphs' else 6000
    rid, sid = add_web_source(ops, monkeypatch)
    calls, metrics = [], []
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: (calls.append(1) or {
        'status': 'read', 'text': body, 'sha256': 'frozen-synthetic-original'}))
    for mode in ('legacy', 'measured'):
        if mode == 'measured':
            controller_headroom(ops, available)
        args = read_args(rid, sid)
        pages = []
        started = time.perf_counter()
        while True:
            page = research.read(ops, args)
            pages.append(page)
            continuation = page['continuation']['next_context_chunk']
            if continuation is None:
                break
            args = agent_tools.arguments('read_authority', continuation)
            assert len(pages) < 80
        elapsed = time.perf_counter() - started
        assert ''.join(p['text'] for p in pages) == body
        metrics.append({'mode': mode, 'source_characters': len(body), 'comparison_headroom_tokens': available,
            'returned_batches': len(pages), 'estimated_reply_tokens': sum(p['reading_budget']['estimated_reply_tokens'] for p in pages),
            'replies_over_comparison_headroom': sum(p['reading_budget']['estimated_reply_tokens'] > available for p in pages),
            'elapsed_seconds': round(elapsed, 4)})
        rid = pages[-1]['research_id']
    assert metrics[0]['returned_batches'] == math.ceil(len(body) / research.PAGE_CHARACTERS)
    assert metrics[1]['replies_over_comparison_headroom'] == 0 and calls == [1]
    if case == 'paragraphs':
        assert metrics[1]['returned_batches'] == 1 < metrics[0]['returned_batches']
    else:
        assert metrics[0]['replies_over_comparison_headroom'] > 0
    if os.getenv('ZYX_AUTHORITY_READING_METRICS') == '1':
        folder = Path(__file__).resolve().parents[1] / 'artifacts' / 'authority-reading-fix-20261221'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f'{case}.json').write_text(json.dumps(metrics, indent=2) + '\n')


def test_recap_lookup_read_cache_and_history_use_existing_artifacts(ops, monkeypatch):
    from backend.domains.legal import federal_dockets
    from tests.test_federal_dockets import case, entry, document, target
    docket = federal_dockets._case(case())
    source = federal_dockets.normalize_document(docket, entry(), document())
    raw = {'results': [source], 'outcome': 'entry_found', 'selected_docket': docket,
           'docket_target': target(), 'entries': [entry()],
           'archive_responses': [{'path': 'docket-entries/', 'payload': {'results': [entry()]}}]}
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: raw)
    args = SimpleNamespace(research_id=None, authority_ids=[], query='Retrieve the order.',
                           provider='recap', docket_target=target())
    found = research.search(ops, args)
    ref = found['sources'][0]
    original = copy.deepcopy(record(found['research_id']))
    assert ref['docket_document']['document_id'] == 91
    assert 'archive_responses' not in found
    assert original['queries'][0]['archive_responses'] == raw['archive_responses']
    assert 'text' not in original['sources'][0] and not original['sources'][0]['passage_artifact_ids']
    fetches = []
    def fetch(selected, **kwargs):
        fetches.append(selected['id'])
        return {'status': 'read', 'text': 'Original order text.', 'url': selected['url'],
                'content_type': 'application/pdf', 'opinion_id': None,
                'blocks': [{'start': 0, 'end': 20, 'page': 2, 'location': 'PDF page 2'}]}
    monkeypatch.setattr(sources, 'fetch_source', fetch)
    first = research.read(ops, read_args(ref['research_id'], ref['source_id']))
    again = research.read(ops, read_args(first['research_id'], ref['source_id']))
    assert first['text'] == again['text'] == 'Original order text.'
    assert again['text_origin'] == 'saved_text' and len(fetches) == 1
    assert record(first['passage_artifact_id'])['docket_document'] == ref['docket_document']
    pointer = {'artifact_id': first['source_artifact_id'], 'opinion_id': None}
    assert research._cached_body(ops, pointer, original['sources'][0], None)['text'] == 'Original order text.'
    for field, wrong in [('collection', 'scotus'), ('document_id', 92), ('docket_id', 421), ('docket_entry_id', 82)]:
        changed = copy.deepcopy(original['sources'][0])
        changed['docket_document'][field] = wrong
        assert research._cached_body(ops, pointer, changed, None) is None
    assert record(found['research_id']) == original
    with pytest.raises(ValueError, match='opinion_id=null'):
        research.read(ops, read_args(again['research_id'], ref['source_id'], opinion_id=91))
    assert len(fetches) == 1


def test_recap_metadata_only_read_is_saved_and_not_retried_as_original_text(ops, monkeypatch):
    from backend.domains.legal import federal_dockets
    from tests.test_federal_dockets import case, entry, document, target
    value = federal_dockets.normalize_document(federal_dockets._case(case()), entry(), document(is_available=False))
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: {
        'results': [value], 'outcome': 'metadata_only'})
    found = research.search(ops, SimpleNamespace(research_id=None, authority_ids=[], query='Retrieve the order.',
                                               provider='recap', docket_target=target()))
    calls = []
    def request(*args, **kwargs):
        calls.append(args)
        return document(is_available=False, plain_text=''), 'metadata-digest'
    monkeypatch.setattr(sources, '_api_json', request)
    monkeypatch.setattr(sources, 'fetch_source', REAL_FETCH_SOURCE)
    first = research.read(ops, read_args(found['research_id'], found['sources'][0]['id']))
    again = research.read(ops, read_args(first['research_id'], found['sources'][0]['id']))
    assert first['read_status'] == again['read_status'] == 'source_unavailable'
    assert first['error_code'] == 'archive_metadata_only' and again['retry_suppressed']
    assert not again['retryable'] and len(calls) == 1
    assert not AgentArtifact.query.filter_by(run_id=ops.row.id, kind=research.SOURCE_KIND).count()


def test_recap_source_identity_survives_uid_enrichment_without_id_collision(ops):
    from backend.domains.legal import federal_dockets
    from tests.test_federal_dockets import case, entry, document
    value = federal_dockets.normalize_document(federal_dockets._case(case()), entry(), document())
    saved = research._new_record('Retrieve the order.')
    first = copy.deepcopy(research._source(ops, saved, value, []))
    newer = copy.deepcopy(value)
    newer['docket_document']['uid'] = 'pacer_91'
    merged = research._source(ops, saved, newer, [])
    assert first['id'] == merged['id'] and len(saved['sources']) == 1
    assert merged['docket_document']['uid'] == 'pacer_91'
    assert first['docket_document']['uid'] is None
    assert research._docket_cache_matches({'docket_document': first['docket_document']}, merged)
    other = copy.deepcopy(value)
    other['docket_document']['collection'] = 'scotus'
    assert research._source_identity(other) != research._source_identity(value)
    assert research._source_identity(value) != research._source_identity({'cluster_id': 91})


def test_search_citation_and_link_references_carry_their_own_snapshot(ops, monkeypatch):
    initial = research.lookup(ops, lookup_args('Research a public rule.'))
    url = 'https://official.example/rule'
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: {
        'results': [web_result(url)], 'generated_summary': 'A relevant research finding.',
        'citations': [{'url': url, 'title': 'Rule'}], 'error': None})
    found = research.search(ops, SimpleNamespace(research_id=initial['research_id'],
        authority_ids=[], query='Find the rule', provider='web'))
    ref = found['sources'][0]
    assert ref['research_id'] == found['citations'][0]['research_id'] == found['research_id']
    assert ref['source_id'] == ref['id'] == found['citations'][0]['source_id']
    with pytest.raises(ValueError, match='Source ID must come from'):
        research.read(ops, read_args(initial['research_id'], ref['source_id']))
    monkeypatch.setattr(sources, 'fetch_source', lambda source, **kw: {
        'status': 'read', 'text': 'Readable rule.', 'content_type': 'text/html',
        'title': 'Rule', 'links': [{'url': 'https://official.example/related', 'title': 'Related rule'}]})
    passage = research.read(ops, read_args(ref['research_id'], ref['source_id']))
    linked = passage['links'][0]
    assert linked['research_id'] == passage['research_id']
    assert linked['source_id'] == linked['id']
    related = research.read(ops, read_args(linked['research_id'], linked['source_id']))
    assert related['text'] == 'Readable rule.'


def test_search_fills_in_later_provider_details_with_the_same_source_id(ops, monkeypatch):
    initial = research.lookup(ops, lookup_args('Check the history of the case.'))
    url = 'https://official.example/opinion'
    raw = {'url': url, 'type': 'web', 'provider': 'web', 'title': url, 'snippet': ''}
    enriched = {'title': 'Opinion and order', 'snippet': 'A search preview.',
                'court': 'District Court', 'date': '2025-03-28', 'docket_number': '1:24-cv-00358'}
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: {'results': [raw]})
    args = SimpleNamespace(research_id=initial['research_id'], authority_ids=[], query='Find an opinion', provider='web')
    first = research.search(ops, args)
    first_ref = first['sources'][0]
    args.research_id = first['research_id']
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: {'results': [raw | enriched]})
    second = research.search(ops, args)
    second_ref = second['sources'][0]
    assert second_ref['source_id'] == first_ref['source_id']
    assert {key: second_ref[key] for key in enriched} == enriched
    assert second_ref['snippet_is_source_text'] is False
    assert record(first['research_id'])['sources'][0]['title'] == url


@pytest.mark.parametrize('cached', [False, True], ids=['new-fetch', 'historical-cache'])
def test_blocked_source_never_creates_a_passage_or_marks_a_read(ops, monkeypatch, cached):
    uid, source_id = add_web_source(ops, monkeypatch)
    challenge = {'status': 'read', 'content_type': 'text/html',
        'title': 'Archive :: Request Access', 'text': 'Your request has been flagged. Please complete the CAPTCHA.',
        'requested_url': 'https://official.example/rule', 'url': 'https://gate.example/challenge',
        'retrieved_at': '2026-11-15T12:00:00Z', 'extraction_complete': True}
    original_cache = None
    if cached:
        cache_id = ops.save(research.SOURCE_KIND, {**challenge, 'kind': research.SOURCE_KIND, 'role': 'source_cache'})
        original_cache = db.session.get(AgentArtifact, cache_id).content_json
        previous = record(uid)
        previous['sources'][0]['cached_sources'] = [{'requested_opinion_id': None, 'artifact_id': cache_id}]
        uid = research._persist(ops, previous, uid)
    else:
        monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: challenge)
    before = AgentArtifact.query.filter_by(kind=research.SOURCE_KIND).count()
    result = research.read(ops, read_args(uid, source_id, query='important rule'))
    assert result['error'] and result['error_code'] == 'source_blocked'
    assert result['match_start'] is None and result['match_end'] is None and result['next_start'] is None
    assert 'passage_artifact_id' not in result and result['match_found'] is None
    assert result['url'] == challenge['url'] and result['requested_url'] == challenge['requested_url']
    saved = record(result['research_id'])
    assert not saved['sources'][0].get('reads') and not saved['sources'][0]['passage_artifact_ids']
    assert AgentArtifact.query.filter_by(kind=research.SOURCE_KIND).count() == before
    if cached:
        assert db.session.get(AgentArtifact, cache_id).content_json == original_cache


def anchored_mentions(mentions, window):
    """Supply explicit source anchors for mocked model responses."""
    result = []
    for incoming in mentions:
        item = dict(incoming)
        citation, context = item.get('citation_as_written', ''), item.get('context', '')
        local_context = window['text'].find(context) if context else -1
        offset = (window['start'] + local_context + context.find(citation)
                  if local_context >= 0 and citation in context else window['core_start'])
        unit = next((unit for unit in window['units'] if unit['start'] <= offset < unit['end']), window['units'][0])
        item.setdefault('unit_id', unit['id'])
        item.setdefault('occurrence_index', unit['text'][:max(0, offset - unit.get('visible_start', unit['start']))].count(citation) + 1)
        result.append(item)
    return result


def discovery_rows(mentions):
    return lambda *args, **kwargs: anchored_mentions(mentions, kwargs['window'])


def capture_discovery_model(monkeypatch, mentions):
    from backend.ai import base
    calls = []
    def parse(prompt, schema, **kwargs):
        payload = json.loads(prompt)
        calls.append({'input': payload, 'schema': schema, 'options': kwargs})
        supplied = ''.join(unit['text'] for unit in payload['source_units'])
        window = next(research._iter_lookup_windows(supplied))
        rows = anchored_mentions(mentions, window)
        for row in rows:
            row.pop('context', None)
            row.setdefault('quotations', [])
        return schema.model_validate({'mentions': rows, 'unattributed_quotations': [], 'limitations': []})
    monkeypatch.setattr(research, '_discover_mentions', REAL_DISCOVER_MENTIONS)
    monkeypatch.setattr(base, 'chat_completion_parse', parse)
    return calls






@pytest.mark.parametrize('cluster_id', [None, 0, ''])
def test_viewer_url_is_absent_without_a_cluster(ops, cluster_id):
    assert research._viewer_url(ops, {'cluster_id': cluster_id, 'citations': [CITATION]}) is None


def test_discovery_receives_exact_original_and_compact_all_candidate_findings(ops, monkeypatch):
    text = f'Smith v. Jones, {CITATION}; an unresolved citation is 99 F.4th 222.'
    found = case_result(name='Returned Caption')
    found['extra_provider_field'] = {'large_unrelated_payload': 'not needed'}
    found['clusters'][0]['opinion_body'] = 'This body must not enter discovery.'
    found['clusters'].append({'id': 52, 'case_name': 'Another Returned Caption',
        'date_filed': '2021-04-05', 'court': 'Second court',
        'citations': [{'volume': 99, 'reporter': 'F.4th', 'page': 222}],
        'sub_opinions': ['https://www.courtlistener.com/api/rest/v4/opinions/53/'],
        'absolute_url': '/opinion/52/another/', 'extra': 'not needed'})
    unresolved = case_result(status=404, cluster_id=None, citation='99 F.4th 222')
    unresolved['error_message'] = 'Parsed citation was not located.'
    raw = [found, unresolved]
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: (raw, None))
    calls = capture_discovery_model(monkeypatch, [])
    args = lookup_args(text)
    result = research.lookup(ops, args)
    assert len(calls) == 1 and calls[0]['schema'] is research.DiscoveredAuthorities
    payload = calls[0]['input']
    assert payload['original_assignment'] == json.loads(ops.row.data_json)['query']
    assert payload['purpose'] == args.purpose
    assert 'original_text' not in payload
    assert payload['mode'] == 'overview'
    assert payload['extraction_range'] == payload['context_range'] == {'start': 0, 'end': len(text)}
    assert ''.join(unit['text'] for unit in payload['source_units']) == text
    assert payload['courtlistener_findings'] == {'results': [
            {'citation': CITATION, 'normalized_citations': [CITATION], 'status': 200,
             'error_message': '', 'candidates': [
                 {'cluster_id': 51, 'case_name': 'Returned Caption', 'court': 'Test court',
                  'date': '2020-01-02', 'citations': [CITATION]},
                 {'cluster_id': 52, 'case_name': 'Another Returned Caption', 'court': 'Second court',
                  'date': '2021-04-05', 'citations': ['99 F.4th 222']},
             ]},
            {'citation': '99 F.4th 222', 'normalized_citations': ['99 F.4th 222'],
             'status': 404, 'error_message': 'Parsed citation was not located.', 'candidates': []},
        ], 'error': None}
    instructions = calls[0]['options']['sys_prompt']
    assert 'Never substitute a returned candidate name' in instructions
    assert 'not established identities or exhaustive coverage' in instructions
    saved = record(result['research_id'])
    assert record(saved['targets'][0]['text_artifact_id'])['text'] == text
    assert [candidate['case_name'] for candidate in saved['authorities'][0]['candidates']] == [
        'Returned Caption', 'Another Returned Caption']
    assert saved['authorities'][1]['provider_outcomes'][0]['status'] == 404


@pytest.mark.parametrize('mode', ['overview', 'audit'])
@pytest.mark.parametrize('whole_file', [False, True])
def test_discovery_receives_saved_assignment_without_expanding_selected_targets(ops, monkeypatch, mode, whole_file):
    from backend.util.attachment_parser import manifest_from_blocks

    assignment = 'Review the memorandum for citation reliability.\nDiscuss 88 U.S. 999 only if it appears in the source. Preserve qualifications.'
    data = json.loads(ops.row.data_json)
    data['query'] = assignment
    ops.row.data_json = json.dumps(data)
    db.session.commit()

    uid = ops.snapshot['files'][0]['file_id']
    original = ops.document(uid)
    selected = ('A reference to ' + CITATION + ' supports the first claim.\n\n'
                'The next discussion preserves a different qualification.\n\n'
                'A final reference appears in this selected text.')
    prefix, suffix = 'Outside the requested range.\n\n', '\n\nFurther material outside that range.'
    body = prefix + selected + suffix
    manifest = manifest_from_blocks([{'text': body, 'page': 1}])
    ops.document = lambda file_id: {**original, 'manifest': manifest}

    # Multiple portions plus a separate explicit-text target exercise every
    # provider request, rather than just the first extraction call.
    build = research._iter_lookup_windows
    monkeypatch.setattr(research, '_iter_lookup_windows',
        lambda text, *args, **kwargs: build(text, *args, max_chars=60, context_chars=10, **kwargs))
    api_inputs = []
    monkeypatch.setattr(sources, 'lookup_citations',
        lambda text, **kwargs: (api_inputs.append(text) or [], None))
    calls = capture_discovery_model(monkeypatch, [])
    standalone = 'A standalone research reference is 99 F.4th 222.'
    args = SimpleNamespace(targets=[target(file_id=uid,
        start=None if whole_file else len(prefix),
        end=None if whole_file else len(prefix) + len(selected)), target(standalone)],
        purpose='Identify references in the selected material.', research_id=None, mode=mode)
    result = research.lookup(ops, args)

    assert len(calls) == len(api_inputs) > 2
    for call, api_text in zip(calls, api_inputs):
        payload = call['input']
        assert payload['original_assignment'] == assignment
        assert payload['purpose'] == args.purpose
        assert payload['mode'] == mode
        assert 'original_text' not in payload
        supplied = ''.join(unit['text'] for unit in payload['source_units'])
        assert supplied == api_text
        assert '88 U.S. 999' not in supplied
    saved = record(result['research_id'])
    assert [record(meta['text_artifact_id'])['text'] for meta in saved['targets']] == [
        body if whole_file else selected, standalone]
    assert saved['coverage']['complete']


def test_candidate_assisted_discovery_retains_matched_uses_conflicts_and_other_references(ops, monkeypatch):
    first = f'Smith v. Jones, {CITATION}, is cited for the first proposition.'
    second = f'Other v. Caption, {CITATION}, is cited for a different proposition.'
    name_only = 'Smith is also discussed by name without a reporter citation.'
    short_form = 'Id. is cited for another point.'
    statute = 'The draft also invokes 42 U.S.C. § 1983.'
    text = '\n\n'.join([first, second, name_only, short_form, statute])
    mentions = [
        {'kind': 'case', 'citation_as_written': f'Smith v. Jones, {CITATION}',
         'case_name': 'Smith v. Jones', 'context': first, 'proposition': 'First proposition as drafted.'},
        {'kind': 'case', 'citation_as_written': f'Other v. Caption, {CITATION}',
         'case_name': 'Other v. Caption', 'context': second, 'proposition': 'Different proposition as drafted.'},
        {'kind': 'case', 'citation_as_written': 'Smith', 'case_name': 'Smith',
         'context': name_only, 'proposition': None},
        {'kind': 'case', 'citation_as_written': 'Id.', 'case_name': None,
         'context': short_form, 'proposition': 'Another point as drafted.'},
        {'kind': 'statute', 'citation_as_written': '42 U.S.C. § 1983', 'case_name': None,
         'context': statute, 'proposition': None},
    ]
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: (
        [case_result(name='CourtListener Caption')], None))
    calls = capture_discovery_model(monkeypatch, mentions)
    result = research.lookup(ops, lookup_args(text, mode='audit'))
    saved = record(result['research_id'])
    authority = saved['authorities'][0]
    assert len(authority['occurrences']) == 2
    assert [item['citation_as_written'] for item in authority['occurrences']] == [
        f'Smith v. Jones, {CITATION}', f'Other v. Caption, {CITATION}']
    assert [item['case_name_as_used'] for item in authority['occurrences']] == ['Smith v. Jones', 'Other v. Caption']
    assert [item['context'] for item in authority['occurrences']] == [text, text]
    assert [item['proposition'] for item in authority['occurrences']] == [
        'First proposition as drafted.', 'Different proposition as drafted.']
    assert [item['source_location']['start'] for item in authority['occurrences']] == [
        text.index(f'Smith v. Jones, {CITATION}'), text.index(f'Other v. Caption, {CITATION}')]
    assert authority['candidates'][0]['case_name'] == 'CourtListener Caption'
    assert [item['citation_as_written'] for item in saved['authorities'][1:]] == ['Smith', 'Id.', '42 U.S.C. § 1983']
    assert all(item['checking']['identity'] == 'not_assessed' for item in saved['authorities'])
    assert calls[0]['input']['courtlistener_findings']['results'][0]['candidates'][0]['case_name'] == 'CourtListener Caption'
    assert result['coverage_summary']['complete']


@pytest.mark.parametrize('lookup_error', [None, 'CourtListener is temporarily unavailable.'])
def test_discovery_still_runs_when_lookup_is_empty_or_errors(ops, monkeypatch, lookup_error):
    text = 'The draft invokes 42 U.S.C. § 1983.'
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([], lookup_error))
    calls = capture_discovery_model(monkeypatch, [
        {'kind': 'statute', 'citation_as_written': '42 U.S.C. § 1983',
         'case_name': None, 'context': text, 'proposition': None},
    ])
    result = research.lookup(ops, lookup_args(text))
    assert len(calls) == 1
    assert calls[0]['input']['courtlistener_findings'] == {'results': [], 'error': lookup_error}
    assert result['authority_count'] == 1 and result['authorities'][0]['kind'] == 'statute'
    assert result['coverage_summary']['complete'] is (lookup_error is None)
    assert result['error'] is bool(lookup_error)
    assert [item['stage'] for item in record(result['research_id'])['coverage']['failed_chunks']] == (
        ['courtlistener'] if lookup_error else [])


def test_original_anchors_ignore_provider_offsets_and_keep_repeated_propositions(ops, monkeypatch, app):
    first = f'Smith v. Jones, {CITATION}, is cited for the first proposition.'
    second = f'Other v. Caption, {CITATION}, is cited for a different proposition.'
    text = first + '\n\n' + second
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([case_result()], None))
    monkeypatch.setattr(research, '_discover_mentions', discovery_rows([
        {'kind': 'case', 'citation_as_written': f'Smith v. Jones, {CITATION}', 'case_name': 'Smith v. Jones',
         'context': first, 'proposition': 'First proposition as drafted.'},
        {'kind': 'case', 'citation_as_written': f'Other v. Caption, {CITATION}', 'case_name': 'Other v. Caption',
         'context': second, 'proposition': 'Different proposition as drafted.'},
    ]))
    app.config['PUBLIC_APP_URL'] = 'https://legal.example'
    result = research.lookup(ops, lookup_args(text, mode='audit'))
    saved = record(result['research_id'])
    assert len(saved['authorities']) == 1
    authority = saved['authorities'][0]
    assert len(authority['occurrences']) == 2
    assert [item['source_location']['start'] for item in authority['occurrences']] == [0, text.index('Other v. Caption')]
    assert authority['occurrences'][0]['context'] == text
    assert [item['case_name_as_used'] for item in authority['occurrences']] == ['Smith v. Jones', 'Other v. Caption']
    assert [item['proposition'] for item in authority['occurrences']] == ['First proposition as drafted.', 'Different proposition as drafted.']
    assert authority['checking']['identity'] == 'not_assessed'
    assert 'is_valid' not in authority
    assert authority['candidates'][0]['viewer_url']=='https://www.courtlistener.com/opinion/51/smith/'
    assert saved['coverage']['complete']


def test_overview_examples_expand_to_audit_occurrences_without_rewriting_prior_work(ops, monkeypatch):
    text = f'{CITATION} supports standing; {CITATION} supports remedies.'
    mentions = [
        {'kind': 'case', 'citation_as_written': CITATION, 'case_name': None, 'context': text,
         'proposition': 'Standing as drafted.', 'occurrence_index': 1},
        {'kind': 'case', 'citation_as_written': CITATION, 'case_name': None, 'context': text,
         'proposition': 'Remedies as drafted.', 'occurrence_index': 2},
    ]
    calls = []
    def discover(*args, **kwargs):
        calls.append(kwargs['mode'])
        return anchored_mentions(mentions, kwargs['window'])
    monkeypatch.setattr(research, '_discover_mentions', discover)
    overview = research.lookup(ops, lookup_args(text))
    before = db.session.get(AgentArtifact, overview['research_id']).content_json
    assert overview['discovery_mode'] == overview['coverage_summary']['discovery_mode'] == 'overview'
    assert overview['authorities'][0]['occurrences'] == 1
    audited = research.lookup(ops, SimpleNamespace(targets=[], purpose='Audit the same selected scope.',
        research_id=overview['research_id'], mode='audit'))
    saved = record(audited['research_id'])
    assert calls == ['overview', 'audit']
    assert audited['discovery_mode'] == audited['coverage_summary']['discovery_mode'] == 'audit'
    assert saved['authorities'][0]['id'] == record(overview['research_id'])['authorities'][0]['id']
    assert [item['proposition'] for item in saved['authorities'][0]['occurrences']] == [
        'Standing as drafted.', 'Remedies as drafted.']
    assert len(saved['authorities'][0]['occurrences']) == 2
    assert db.session.get(AgentArtifact, overview['research_id']).content_json == before
    assert research.catalogue(ops.row)[0]['discovery_mode'] == 'audit'


def test_catalogue_passage_index_is_opt_in_and_compact(ops, monkeypatch):
    base, source_id = add_web_source(ops, monkeypatch, 'Alpha rule. Beta rule.')
    monkeypatch.setattr(sources, 'fetch_source', lambda source, **kw: {
        'status': 'read', 'text': 'Alpha rule. Beta rule.',
        'content_type': 'text/html', 'title': 'Rule'})
    first = research.read(ops, read_args(base, source_id, query='Alpha'))
    second = research.read(ops, read_args(first['research_id'], source_id, query='Beta'))
    assert 'read_passages' not in research.catalogue(ops.row)[0]
    indexed = research.catalogue(ops.row, include_passages=True)[0]
    assert indexed['read_passage_count'] == 2
    assert [entry['artifact_id'] for entry in indexed['read_passages']] == [
        first['passage_artifact_id'], second['passage_artifact_id']]
    assert all({'artifact_id', 'source_id', 'start', 'end'} <= set(entry)
               for entry in indexed['read_passages'])


def test_audit_repeated_same_paragraph_uses_and_short_forms_have_independent_locations(ops, monkeypatch):
    text = f'{CITATION} supports A; {CITATION} supports B. Later Id. supports C.'
    rows = [
        {'kind': 'case', 'citation_as_written': CITATION, 'case_name': None,
         'context': text, 'proposition': 'A', 'occurrence_index': 1},
        {'kind': 'case', 'citation_as_written': CITATION, 'case_name': None,
         'context': text, 'proposition': 'B', 'occurrence_index': 2},
        {'kind': 'case', 'citation_as_written': 'Id.', 'case_name': None,
         'context': text, 'proposition': 'C', 'occurrence_index': 1},
    ]
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([case_result()], None))
    monkeypatch.setattr(research, '_discover_mentions', discovery_rows(rows))
    result = research.lookup(ops, lookup_args(text, mode='audit'))
    occurrences = sorted((item for authority in record(result['research_id'])['authorities']
                          for item in authority['occurrences']), key=lambda item: item['source_location']['start'])
    assert [item['source_location']['start'] for item in occurrences] == [
        0, text.rindex(CITATION), text.index('Id.')]
    assert [item['proposition'] for item in occurrences] == ['A', 'B', 'C']
    assert [item['citation_as_written'] for item in occurrences] == [CITATION, CITATION, 'Id.']
    for item in occurrences:
        span = item['source_location']
        assert text[span['start']:span['end']] == item['citation_as_written']


def test_overview_preserves_conflicting_captions_and_suspect_citation_variants(ops, monkeypatch):
    references = [f'Smith v. Jones, {CITATION}', f'Smyth v. Jones, {CITATION}',
                  'Smith v. Jones, 123 U.S. 465']
    text = '; '.join(references)
    rows = [{'kind': 'case', 'citation_as_written': reference,
             'case_name': reference.split(',')[0], 'context': text, 'proposition': None}
            for reference in references]
    monkeypatch.setattr(research, '_discover_mentions', discovery_rows(rows))
    result = research.lookup(ops, lookup_args(text))
    occurrences = [item for authority in record(result['research_id'])['authorities']
                   for item in authority['occurrences']]
    assert {item['citation_as_written'] for item in occurrences} == set(references)
    assert result['coverage_summary']['complete']


def test_pinned_explicit_range_is_not_expanded_when_switching_discovery_modes(ops, monkeypatch):
    selected = f'Only {CITATION} is selected.'
    text = 'Outside 99 F.4th 222.\n\n' + selected + '\n\nOutside 42 U.S.C. § 1983.'
    lo, hi = text.index(selected), text.index(selected) + len(selected)
    calls = []
    monkeypatch.setattr(sources, 'lookup_citations', lambda part, **kw: (calls.append(part) or [], None))
    monkeypatch.setattr(research, '_discover_mentions', discovery_rows([
        {'kind': 'case', 'citation_as_written': CITATION, 'case_name': None,
         'context': selected, 'proposition': None}]))
    first = research.lookup(ops, SimpleNamespace(targets=[target(text, start=lo, end=hi)],
        purpose='Inspect the selected range.', research_id=None, mode='overview'))
    second = research.lookup(ops, SimpleNamespace(targets=[], purpose='Audit the same range.',
        research_id=first['research_id'], mode='audit'))
    assert calls == [selected, selected]
    saved = record(second['research_id'])
    assert [(item['start'], item['end']) for item in saved['coverage']['scope']] == [(lo, hi)]
    location = saved['authorities'][0]['occurrences'][0]['source_location']
    assert location['start'] == text.index(CITATION)
    assert text[location['start']:location['end']] == CITATION


def test_empty_targets_continue_only_the_latest_explicit_scope(ops, monkeypatch):
    first_text, second_text = 'Document A mentions Smith.', 'Document B mentions Jones.'
    first = research.lookup(ops, lookup_args(first_text))
    second = research.lookup(ops, lookup_args(second_text, research_id=first['research_id']))
    previous = record(second['research_id'])
    assert len(previous['targets']) == 2
    calls = []
    monkeypatch.setattr(sources, 'lookup_citations', lambda text, **kw: (calls.append(text) or [], None))
    audited = research.lookup(ops, SimpleNamespace(targets=[], purpose='Audit the current scope.',
        research_id=second['research_id'], mode='audit'))
    assert calls == [second_text]
    assert record(audited['research_id'])['coverage']['scope'] == record(second['research_id'])['coverage']['scope']
    saved = record(audited['research_id'])
    assert len(saved['targets']) == 2  # Earlier pinned text remains available as history.


def test_same_source_span_does_not_duplicate_when_later_lookup_changes_authority_group(ops, monkeypatch):
    citation_as_written = f'Smith v. Jones, {CITATION}'
    text = citation_as_written + ' supports the drafted point.'
    monkeypatch.setattr(research, '_discover_mentions', discovery_rows([
        {'kind': 'case', 'citation_as_written': citation_as_written, 'case_name': 'Smith v. Jones',
         'context': text, 'proposition': 'The drafted point.'}]))
    initial = research.lookup(ops, lookup_args(text))
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([case_result()], None))
    continued = research.lookup(ops, SimpleNamespace(targets=[], purpose='Audit and attach database findings.',
        research_id=initial['research_id'], mode='audit'))
    saved = record(continued['research_id'])
    occurrences = [item for authority in saved['authorities'] for item in authority['occurrences']]
    assert len(occurrences) == 1
    assert occurrences[0]['citation_as_written'] == citation_as_written
    assert occurrences[0]['discovery_mode'] == 'audit'
    assert occurrences[0]['source_location']['start'] == 0
    assert occurrences[0]['source_location']['end'] == len(citation_as_written)
    assert any(authority['candidates'] for authority in saved['authorities'])


def test_old_record_checkpoints_cannot_certify_new_audit_windows(ops, monkeypatch):
    first = research.lookup(ops, lookup_args(CITATION))
    old = record(first['research_id'])
    old.pop('discovery_mode', None)
    old.pop('chunk_plan_version', None)
    old['coverage'].pop('discovery_mode', None)
    old['coverage'].pop('chunk_plan_version', None)
    old['coverage'].pop('plan_id', None)
    old['coverage']['completed_chunks'] = ['old-character-chunk-key']
    legacy_id = ops.save(research.RESEARCH_KIND, old)
    db.session.commit()
    before = db.session.get(AgentArtifact, legacy_id).content_json
    calls = []
    monkeypatch.setattr(sources, 'lookup_citations', lambda text, **kw: (calls.append(text) or [], None))
    result = research.lookup(ops, SimpleNamespace(targets=[], purpose='Audit pinned original source.',
        research_id=legacy_id, mode='audit'))
    assert calls == [CITATION]
    assert result['discovery_mode'] == 'audit' and result['coverage_summary']['complete']
    assert 'old-character-chunk-key' not in record(result['research_id'])['coverage']['completed_chunks']
    assert db.session.get(AgentArtifact, legacy_id).content_json == before


def test_missing_and_conflicting_candidates_remain_provider_observations(ops, monkeypatch):
    raw = [case_result(name='Different Case', cluster_id=10), case_result(status=404, cluster_id=None, citation='99 F.4th 222')]
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: (raw, None))
    result = research.lookup(ops, lookup_args(f'Expected Name, {CITATION}; and 99 F.4th 222.'))
    saved = record(result['research_id'])
    first, second = saved['authorities']
    assert first['candidates'][0]['case_name'] == 'Different Case'
    assert second['provider_outcomes'][0]['status'] == 404
    assert not second['candidates']
    assert all(item['checking']['identity'] == 'not_assessed' for item in saved['authorities'])
    assert result['error'] is False


def test_search_appends_all_observed_sources_without_overwriting_prior_snapshot(ops, monkeypatch):
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([case_result()], None))
    initial = research.lookup(ops, lookup_args(CITATION))
    before = db.session.get(AgentArtifact, initial['research_id']).content_json
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: {
        'results': [web_result(f'https://court.example/{i}.pdf') for i in range(7)], 'error': None})
    result = research.search(ops, SimpleNamespace(research_id=initial['research_id'],
        authority_ids=[initial['authorities'][0]['id']], query='official case', provider='web'))
    saved = record(result['research_id'])
    assert saved['parent_research_id'] == initial['research_id']
    assert len(saved['sources']) == 8 and len(result['sources']) == 5
    assert result['source_count'] == 7 and result['sources_truncated']
    assert saved['authorities'][0]['id'] == initial['authorities'][0]['id']
    assert len(saved['authorities'][0]['candidates']) == 8
    assert db.session.get(AgentArtifact, initial['research_id']).content_json == before


def test_search_preserves_findings_and_readable_citation_outside_source_preview(ops, monkeypatch):
    initial = research.lookup(ops, lookup_args('Research the overtime calculation.'))
    before = db.session.get(AgentArtifact, initial['research_id']).content_json
    urls = [f'https://official.example/section/{i}' for i in range(14)]
    summary = 'The bonus changes the regular rate; read section 12 for the rule.'
    citation = {'url': urls[12], 'title': 'Hourly rate employee', 'start_index': 43, 'end_index': 53}
    retrieved_at = '2026-11-14T15:00:00+00:00'
    limitations = ['Generated search synthesis; underlying pages have not been read.']
    calls = []

    def search_sources(*args, **kwargs):
        calls.append(args)
        return {'results': [web_result(url) for url in urls], 'error': None,
                'generated_summary': summary, 'summary_is_source_text': False,
                'citations': [citation], 'retrieved_at': retrieved_at, 'limitations': limitations}

    monkeypatch.setattr(sources, 'search_sources', search_sources)
    result = research.search(ops, SimpleNamespace(research_id=initial['research_id'],
        authority_ids=[], query='regular rate and overtime', provider='web'))
    db.session.commit()
    db.session.expire_all()
    saved = record(result['research_id'])
    cited_source = next(item for item in saved['sources'] if item['url'] == urls[12])
    expected = {'generated_summary': summary, 'summary_is_source_text': False,
                'citations': [{**citation, 'source_id': cited_source['id']}],
                'retrieved_at': retrieved_at, 'limitations': limitations}
    for key, value in expected.items():
        assert saved['queries'][-1][key] == value
        if key == 'citations':
            assert result[key] == [{**item, 'research_id': result['research_id']} for item in value]
        else:
            assert result[key] == value
    assert len(calls) == 1
    assert result['source_count'] == 14 and result['sources_truncated']
    assert urls[12] not in {item['url'] for item in result['sources']}
    assert cited_source['passage_artifact_ids'] == [] and not cited_source.get('cached_sources')
    assert db.session.get(AgentArtifact, initial['research_id']).content_json == before

    # The returned citation is a usable reading handle, not a claim of a read.
    fetched = []
    def fetch_source(source, **kwargs):
        fetched.append(source['id'])
        return {'status': 'read', 'text': 'The actual source passage.', 'url': source['url'],
                'sha256': 'sourcehash', 'retrieved_at': retrieved_at}

    monkeypatch.setattr(sources, 'fetch_source', fetch_source)
    passage = research.read(ops, read_args(result['research_id'], result['citations'][0]['source_id']))
    assert fetched == [cited_source['id']]
    assert passage['text'] == 'The actual source passage.'
    assert passage['passage_artifact_id']


def test_legal_search_records_explicit_scope_and_excluded_sources_without_mutating_history(ops, monkeypatch):
    initial = research.lookup(ops, lookup_args('Research document ABC-123.'))
    original = db.session.get(AgentArtifact, initial['research_id']).content_json
    excluded = web_result('https://mirror.example/abc-123.pdf')
    matching = web_result('https://archive.publisher.example/abc-123.pdf')
    seen = []

    def search(query, provider, **kwargs):
        seen.append((query, provider, kwargs['allowed_domains']))
        return {'results': [matching], 'error': None, 'generated_summary': 'Unchanged synthesis.',
                'citations': [{'url': matching['url']}, {'url': excluded['url']}],
                'excluded_sources': [excluded], 'excluded_source_count': 1,
                'limitations': ['One source outside allowed_domains was excluded.']}

    monkeypatch.setattr(sources, 'search_sources', search)
    result = research.search(ops, SimpleNamespace(research_id=initial['research_id'],
        authority_ids=[], query='document ABC-123', provider='web', allowed_domains=['Publisher.Example']))
    assert seen == [('document ABC-123', 'web', ['publisher.example'])]
    assert result['source_count'] == 1 and result['allowed_domains'] == ['publisher.example']
    assert result['excluded_source_count'] == 1 and 'excluded_sources' not in result
    assert len(result['citations']) == 1 and result['citations'][0]['url'] == matching['url']
    assert result['citations'][0]['source_id'] == result['sources'][0]['source_id']
    db.session.commit()
    db.session.expire_all()
    saved = record(result['research_id'])
    query = saved['queries'][-1]
    assert query['allowed_domains'] == ['publisher.example']
    assert query['excluded_sources'] == [excluded] and query['excluded_source_count'] == 1
    assert query['generated_summary'] == result['generated_summary'] == 'Unchanged synthesis.'
    assert all(item['url'] != excluded['url'] for item in saved['sources'])
    assert db.session.get(AgentArtifact, initial['research_id']).content_json == original


@pytest.mark.parametrize('provider', ['courtlistener', 'courtconnect'])
def test_incompatible_domain_scope_does_not_search_or_save(ops, monkeypatch, provider):
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: pytest.fail('No provider call expected'))
    before = AgentArtifact.query.filter_by(run_id=ops.row.id).count()
    with pytest.raises(ValueError, match='only to provider=web'):
        research.search(ops, SimpleNamespace(research_id=None, authority_ids=[],
            query='document', provider=provider, allowed_domains=['publisher.example']))
    assert AgentArtifact.query.filter_by(run_id=ops.row.id).count() == before


@pytest.mark.parametrize('provider', ['web', 'courtlistener', 'courtconnect'])
@pytest.mark.parametrize('error', [None, 'Search provider unavailable.'])
def test_search_without_summary_metadata_preserves_provider_outcome(ops, monkeypatch, provider, error):
    initial = research.lookup(ops, lookup_args('Research a question.'))
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: {
        'results': [] if error else [web_result()], 'error': error})
    result = research.search(ops, SimpleNamespace(research_id=initial['research_id'],
        authority_ids=[], query='research question', provider=provider))
    saved = record(result['research_id'])['queries'][-1]
    expected = {'generated_summary': '', 'summary_is_source_text': False,
                'citations': [], 'retrieved_at': None, 'limitations': []}
    for key, value in expected.items():
        assert result[key] == saved[key] == value
    assert result['error'] is bool(error)
    assert result['search_error'] == saved['error'] == error
    if error:
        assert result['message'] == error
        assert 'Full research coverage' not in result['message']
    else:
        assert result['message'].startswith('Full research coverage')
        assert 'Full research coverage' in result['message']


def test_courtconnect_invalid_case_number_returns_actionable_error_not_informational_message(ops, monkeypatch):
    initial = research.lookup(ops, lookup_args('Research a case.'))
    error = 'Supply one Delaware CourtConnect case number, such as N10C-02-044.'
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: {'results': [], 'error': error})
    result = research.search(ops, SimpleNamespace(
        research_id=initial['research_id'], authority_ids=[], query='2578-VCP',
        provider='courtconnect'))
    assert result['error'] is True
    assert result['search_error'] == result['message'] == error
    assert 'CourtConnect case number' in result['message']
    assert 'Full research coverage' not in result['message']
    saved = record(result['research_id'])['queries'][-1]
    assert saved['error'] == result['search_error']


@pytest.mark.parametrize('error', [None, 'CourtListener unavailable.'])
def test_courtlistener_empty_or_failed_search_returns_web_fallback(ops, monkeypatch, error):
    initial = research.lookup(ops, lookup_args('Research a case.'))
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: {
        'results': [], 'error': error, 'provider': 'courtlistener',
        'page': 1, 'provider_count': 0, 'has_more': False, 'next_page': None})
    result = research.search(ops, SimpleNamespace(research_id=initial['research_id'],
        authority_ids=[], query='Smith v. Jones 123 U.S. 456', provider='courtlistener'))
    assert result['next_action'] == 'search_web_for_official_source'
    assert result['suggested_provider'] == 'web'
    assert result['error'] is bool(error)
    saved = record(result['research_id'])['queries'][-1]
    assert saved['next_action'] == 'search_web_for_official_source'
    assert saved['page'] == 1 and saved['has_more'] is False


def test_web_search_zero_results_returns_refine_hint(ops, monkeypatch):
    initial = research.lookup(ops, lookup_args('Research a rule.'))
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: {
        'results': [], 'error': None, 'provider': 'web'})
    result = research.search(ops, SimpleNamespace(research_id=initial['research_id'],
        authority_ids=[], query='unknown rule', provider='web'))
    assert result['next_action'] == 'refine_query_or_disclose_gap'
    assert 'suggested_provider' not in result


def test_lookup_unresolved_case_returns_web_fallback_hint(ops, monkeypatch):
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: (
        [case_result(status=404, cluster_id=None, citation='99 F.4th 222')], None))
    result = research.lookup(ops, lookup_args('99 F.4th 222'))
    assert result['error'] is False
    assert result['unresolved_authority_ids'] == [result['authorities'][0]['id']]
    action = result['next_actions'][0]
    assert action['action'] == 'search_web_for_official_source'
    assert action['suggested_provider'] == 'web'
    assert action['authority_ids'] == result['unresolved_authority_ids']


def test_lookup_resolved_case_has_no_web_fallback_hint(ops, monkeypatch):
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([case_result()], None))
    result = research.lookup(ops, lookup_args(CITATION))
    assert 'unresolved_authority_ids' not in result
    assert 'next_actions' not in result


def test_search_records_courtlistener_pagination_and_continues(ops, monkeypatch):
    initial = research.lookup(ops, lookup_args('Research a case.'))
    seen = []

    def search_sources(query, provider, **kwargs):
        page = kwargs.get('page')
        seen.append(page)
        return {'results': [], 'error': None, 'provider': 'courtlistener', 'page': page,
                'provider_count': 40, 'has_more': page == 1,
                'next_page': 2 if page == 1 else None}

    monkeypatch.setattr(sources, 'search_sources', search_sources)
    first = research.search(ops, SimpleNamespace(research_id=initial['research_id'],
        authority_ids=[], query='case', provider='courtlistener', page=1))
    assert first['has_more'] is True and first['next_page'] == 2
    assert first['next_action'] == 'continue_courtlistener_page'
    assert seen == [1]
    second = research.search(ops, SimpleNamespace(research_id=first['research_id'],
        authority_ids=[], query='case', provider='courtlistener', page=2))
    assert second['has_more'] is False
    assert second['next_action'] == 'search_web_for_official_source'
    assert seen == [1, 2]


def test_read_returns_exact_passage_and_reuses_cached_body_across_pages(ops, monkeypatch):
    rid, sid = add_web_source(ops, monkeypatch)
    body = 'First page. ' * 1500 + 'Important holding.' + ' More text.' * 1500
    calls = []
    def fetch(*a, **kw):
        calls.append(1)
        return {'status': 'read', 'text': body, 'url': web_result()['url'], 'title': 'Official opinion',
            'sha256': 'bodyhash', 'retrieved_at': '2026-11-09T00:00:00Z',
            'blocks': [{'start': 0, 'end': 18_000, 'page': 1}, {'start': 18_000, 'end': len(body), 'page': 2}]}
    monkeypatch.setattr(sources, 'fetch_source', fetch)
    first = research.read(ops, read_args(rid, sid))
    assert first['text'] == body[:12_000]
    assert first['next_start'] == 12_000
    assert first['match_start'] is None and first['match_end'] is None
    material = record(first['passage_artifact_id'])
    assert material['role'] == 'passage' and material['research_id'] == rid
    assert material['match_start'] is None and material['match_end'] is None
    assert first['source_artifact_id'] == material['source_artifact_id']
    cache = record(first['source_artifact_id'])
    assert cache['role'] == 'source_cache' and cache['text'] == body
    assert record(first['passage_artifact_id'])['passage_catalogues'][0]['catalogue']['passages'][-1]['continues_after']
    assert material['locations'][0]['page'] == 1
    second = research.read(ops, read_args(first['research_id'], sid, query='important holding', start=12_000))
    assert second['start'] == 0 and second['match_fully_displayed'] is False
    assert second['match_start'] == body.index('Important holding')
    assert second['match_end'] == second['match_start'] + len('Important holding')
    assert second['source_artifact_id'] == first['source_artifact_id']
    assert record(second['passage_artifact_id'])['source_artifact_id'] == second['source_artifact_id']
    following = research.read(ops, read_args(second['research_id'], sid, start=second['next_start']))
    assert 'Important holding.' in following['text']
    assert record(following['passage_artifact_id'])['passage_catalogues'][0]['catalogue']['passages'][0]['continues_before']
    assert following['source_artifact_id'] == first['source_artifact_id']
    assert len(calls) == 1
    saved = record(following['research_id'])
    assert len(saved['sources'][0]['passage_artifact_ids']) == 3
    assert saved['authorities'] == []  # No authorities were invented from an uncited research question.


@pytest.mark.skipif(os.environ.get('ZYX_AUTHORITY_OCR_REPLAY') != '1',
                    reason='Opt in with ZYX_AUTHORITY_OCR_REPLAY=1 and stage the signed court PDFs.')
@pytest.mark.parametrize('filename,file_id,digest,checks', [
    ('brooks-official-141780.pdf', '141780',
     '94748a927a088c57be9ec7b7f65dc6424d08abf06b023b91262d3a5526d27364', [
         ('CPU5-10-001263', 1),
         ('Ms. Brooks has thirty days', 2),
         ('file an Answer on her behalf', 2),
         ('Otherwise, a default judgment may be entered', 2),
     ]),
    ('dill-official-140040.pdf', '140040',
     '8abd993d3fc028ee5e582910c71f95bc04ae47d69f7d5d64754d89a31a428c81', [
         ('CPU5-09-002797', 1),
         ('Motion to Dismiss is stricken', 1),
         ('Motion for Entry of Default Judgment is denied', 1),
         ('The defendant has thirty days', 1),
         ('file an Answer on her behalf', 2),
         ('Otherwise, a default judgment may be entered', 2),
     ]),
], ids=['brooks', 'dill'])
def test_read_authority_official_scanned_pinpoints(ops, monkeypatch, filename, file_id, digest, checks):
    import pytesseract

    folder = Path(__file__).resolve().parents[1] / 'instance/evaluation-inputs/model-benchmark-umi/reviewer-only'
    fixture = folder / filename
    assert fixture.is_file(), f'Missing offline replay fixture: {fixture}'
    body = fixture.read_bytes()
    assert hashlib.sha256(body).hexdigest() == digest
    assert 'eng' in pytesseract.get_languages(), 'Install Tesseract with the English language data.'

    url = f'https://courts.delaware.gov/opinions/download.aspx?ID={file_id}'
    downloads, ocr_calls = [], []
    recognize = pytesseract.image_to_string

    def read_fixture(requested_url, check_execution):
        assert requested_url == url
        downloads.append(url)
        return url, body, 'application/pdf'

    def count_ocr(*args, **kwargs):
        ocr_calls.append(1)
        return recognize(*args, **kwargs)

    monkeypatch.setattr(sources, '_download', read_fixture)
    monkeypatch.setattr(sources, 'fetch_source', REAL_FETCH_SOURCE)
    monkeypatch.setattr(sources, 'search_sources', lambda *args, **kwargs: {'results': [web_result(url)]})
    monkeypatch.setattr(pytesseract, 'image_to_string', count_ocr)
    initial = research.lookup(ops, lookup_args('Verify the official scanned order.'))
    found = research.search(ops, SimpleNamespace(research_id=initial['research_id'],
        authority_ids=[], query=url, provider='web'))
    research_id, source_id = found['research_id'], found['sources'][0]['id']

    cache_ids = set()
    for phrase, expected_page in checks:
        result = research.read(ops, read_args(research_id, source_id, query=phrase))
        assert result['read_status'] == 'passage_returned', result.get('read_error')
        assert result['original_query_found'], phrase
        assert result['url'] == url
        assert result['extraction_complete'] and result['unreadable_pages'] == []
        assert result['matched_published_pages'] is None
        assert 'OCR text' in result['location_note']
        matching_locations = [location for location in result['locations']
            if location['start'] < result['match_end'] and location['end'] > result['match_start']]
        assert [(location['page'], location['extraction_method'])
                for location in matching_locations] == [(expected_page, 'ocr')], phrase
        passage = record(result['passage_artifact_id'])
        assert passage['url'] == url and passage['source_sha256'] == digest
        assert passage['locations'] == result['locations']
        cache_ids.add(result['source_artifact_id'])
        research_id = result['research_id']

    assert len(cache_ids) == 1 and downloads == [url] and ocr_calls == [1, 1]
    (cache_id,) = cache_ids
    cache = record(cache_id)
    assert cache['sha256'] == digest
    assert [(block['page'], block['extraction_method']) for block in cache['blocks']] == [(1, 'ocr'), (2, 'ocr')]


def test_opinion_metadata_does_not_read_all_opinions_or_claim_support(ops, monkeypatch):
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([case_result()], None))
    initial = research.lookup(ops, lookup_args(CITATION))
    sid = record(initial['research_id'])['sources'][0]['id']
    calls = []
    def fetch(source, opinion_id=None, **kwargs):
        calls.append(opinion_id)
        if opinion_id is None:
            return {'status': 'metadata', 'opinions': [{'id': 7, 'type': 'lead-opinion'}, {'id': 8, 'type': 'dissent'}]}
        return {'status': 'read', 'text': 'The dissent explains this different view.', 'opinion_id': 8,
                'opinion_type': 'dissent', 'url': 'https://www.courtlistener.com/opinion/51/case/'}
    monkeypatch.setattr(sources, 'fetch_source', fetch)
    metadata = research.read(ops, read_args(initial['research_id'], sid))
    assert len(metadata['opinions']) == 2 and 'passage_artifact_id' not in metadata
    assert metadata['match_start'] is None and metadata['match_end'] is None
    assert not record(metadata['research_id'])['authorities'][0]['checking']['opinion_read']
    selected = research.read(ops, read_args(metadata['research_id'], sid, opinion_id=8))
    assert calls == [None, 8]
    passage = record(selected['passage_artifact_id'])
    source = record(metadata['research_id'])['sources'][0]
    assert passage['opinion_type'] == 'dissent'
    assert passage['url'] == selected['url'] == 'https://www.courtlistener.com/opinion/51/case/'
    for key in ('viewer_url', 'cluster_id', 'case_name', 'citations'):
        assert passage[key] == selected[key] == source[key]
    assert passage['cluster_id'] == 51 and passage['case_name'] == 'Smith v. Jones'
    assert passage['citations'] == [CITATION]
    assert passage['viewer_url']=='https://www.courtlistener.com/opinion/51/smith/'
    assert record(selected['research_id'])['authorities'][0]['checking']['proposition'] == 'not_assessed'


def test_partial_pdf_extraction_and_observed_links_remain_visible(ops, monkeypatch):
    rid, sid = add_web_source(ops, monkeypatch)
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: {
        'status': 'read', 'text': 'Readable first page.', 'extraction_complete': False, 'unreadable_pages': [2],
        'url': web_result()['url'], 'links': [{'url': 'https://court.example/section', 'title': 'Specific section'}]})
    result = research.read(ops, read_args(rid, sid))
    saved = record(result['research_id'])
    assert saved['coverage']['complete'] is True  # Discovery of selected source text already finished.
    assert saved['coverage']['limitations'][0]['unreadable_pages'] == [2]
    assert record(result['passage_artifact_id'])['unreadable_pages'] == [2]
    assert saved['sources'][0]['extraction_complete'] is False
    assert result['links'][0]['url'] == 'https://court.example/section'
    assert len(saved['sources']) == 2
    assert saved['sources'][1]['discovered_from'] == sid
    continued = research.lookup(ops, SimpleNamespace(targets=[], purpose='Continue the same research.',
        research_id=result['research_id']))
    assert continued['coverage_summary']['complete']
    assert record(continued['research_id'])['coverage']['limitations'][0]['unreadable_pages'] == [2]


def test_identification_context_budget_exhaustion_propagates_without_a_coverage_error(ops, monkeypatch):
    from backend.ai.token_budget import ContextBudgetExceeded
    def discover(*args, **kwargs):
        raise ContextBudgetExceeded('The identification request exceeds its context budget.')
    monkeypatch.setattr(research, '_discover_mentions', discover)
    args = lookup_args('A source to inspect.')
    with pytest.raises(ContextBudgetExceeded, match='context budget'):
        research.lookup(ops, args)
    checkpoint = (AgentArtifact.query.filter_by(run_id=ops.row.id, kind=research.RESEARCH_KIND)
        .order_by(AgentArtifact.created_at.desc()).first())
    saved = record(checkpoint.id)
    assert saved['coverage']['failed_chunks'] == []
    assert saved['coverage']['completed_chunks'] == []
    monkeypatch.setattr(research, '_discover_mentions', lambda *a, **kw: [])
    recovered = research.lookup(ops, args)
    assert recovered['coverage_summary']['complete']


def test_lookup_resumes_successful_chunks_after_interruption(ops, monkeypatch):
    build = research._iter_lookup_windows
    monkeypatch.setattr(research, '_iter_lookup_windows',
                        lambda text, *args, **kwargs: build(text, *args, max_chars=5, context_chars=0, **kwargs))
    calls = []
    def lookup(text, **kwargs):
        calls.append(text)
        if len(calls) == 2:
            raise workflow.WorkflowStopped('Simulated interrupted attempt')
        return [], None
    monkeypatch.setattr(sources, 'lookup_citations', lookup)
    args = lookup_args('FirstOther')
    with pytest.raises(workflow.WorkflowStopped):
        research.lookup(ops, args)
    result = research.lookup(ops, args)
    assert calls == ['First', 'Other', 'Other']
    assert record(result['research_id'])['coverage']['complete']


def test_lookup_reuses_completed_default_chunks_after_interruption(ops, monkeypatch):
    text = 'A' * 20_000 + 'B' * 5_000
    calls = []
    def lookup(chunk, **kwargs):
        calls.append(chunk)
        if len(calls) == 2:
            raise workflow.WorkflowStopped('Interrupt the second real chunk.')
        return [], None
    monkeypatch.setattr(sources, 'lookup_citations', lookup)
    args = lookup_args(text)
    with pytest.raises(workflow.WorkflowStopped):
        research.lookup(ops, args)
    result = research.lookup(ops, args)
    assert calls == [text[:21_500], text[18_500:], text[18_500:]]
    assert len(record(result['research_id'])['coverage']['completed_chunks']) == 2
    assert result['coverage_summary']['complete']


def test_explicit_continuation_retries_failed_chunks_without_invalidity(ops, monkeypatch):
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([case_result(status=429, cluster_id=None)], None))
    initial = research.lookup(ops, lookup_args(CITATION))
    assert initial['error'] and not initial['coverage_summary']['complete']
    assert initial['authorities'][0]['checking']['identity'] == 'not_assessed'
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([case_result()], None))
    followup_ops = step_ops(ops.row)
    result = research.lookup(followup_ops, SimpleNamespace(targets=[], purpose='Retry the unavailable lookup.', research_id=initial['research_id']))
    saved = record(result['research_id'])
    assert saved['coverage']['complete'] and not saved['coverage']['failed_chunks']
    assert [item['status'] for item in saved['authorities'][0]['provider_outcomes']] == [429, 200]


def test_full_file_scan_uses_canonical_text_beyond_preview_and_original_blocks(ops, monkeypatch):
    from backend.util.attachment_parser import manifest_from_blocks
    uid = ops.snapshot['files'][0]['file_id']
    original = ops.document(uid)
    text = 'Background ' * 5000 + '\n\n42 U.S.C. § 1983 appears near the end.'
    manifest = manifest_from_blocks([{'text': text, 'page': 3, 'location': 'Page 3'}])
    ops.document = lambda file_id: {**original, 'manifest': manifest}
    calls = []
    monkeypatch.setattr(sources, 'lookup_citations', lambda text, **kw: (calls.append(text) or [], None))
    needle = '42 U.S.C. § 1983'
    def discover(purpose, **kwargs):
        part = kwargs['window']['text']
        return [] if needle not in part else anchored_mentions([{'kind': 'statute', 'citation_as_written': needle,
            'context': '42 U.S.C. § 1983 appears near the end.', 'proposition': None, 'case_name': None}], kwargs['window'])
    monkeypatch.setattr(research, '_discover_mentions', discover)
    result = research.lookup(ops, SimpleNamespace(targets=[SimpleNamespace(file_id=uid, draft_id=None,
        text=None, start=None, end=None)], purpose='Review every authority.', research_id=None))
    saved = record(result['research_id'])
    assert len(calls) == 3 and any(needle in part for part in calls)
    occurrence = saved['authorities'][0]['occurrences'][0]
    assert occurrence['source_location']['start'] == text.index(needle)
    assert occurrence['source_location']['page'] == 3
    assert occurrence['source_location']['block_ids']
    assert saved['targets'][0]['full_target']


def test_invented_context_is_replaced_and_interpretation_remains_unverified(ops, monkeypatch):
    monkeypatch.setattr(research, '_discover_mentions', discovery_rows([
        {'kind': 'statute', 'citation_as_written': '99 U.S.C. § 999', 'context': 'Invented', 'proposition': None},
        {'kind': 'case', 'citation_as_written': 'Smith', 'context': 'Smith held an invented proposition.', 'proposition': 'Invented'},
    ]))
    result = research.lookup(ops, lookup_args('The user mentions Smith.'))
    assert [a['citation_as_written'] for a in result['authorities']] == ['Smith']
    occurrence = record(result['research_id'])['authorities'][0]['occurrences'][0]
    assert occurrence['context'] == 'The user mentions Smith.'
    assert occurrence['proposition'] == 'Invented'  # Retained as interpretation, never verified wording.
    assert occurrence['interpretation_status'] == 'LLM interpretation; not independently verified'
    assert result['authorities'][0]['checking']['identity'] == 'not_assessed'
    assert not result['coverage_summary']['complete']
    assert len(record(result['research_id'])['coverage']['failed_chunks']) == 1


def test_same_chat_research_and_linked_assessments_survive_new_request(ops, monkeypatch):
    initial = research.lookup(ops, lookup_args('A research question with no asserted authority.'))
    analysis_id = ops.save('analysis', {'kind': 'analysis', 'text': 'A generated interpretation.'})
    db.session.commit()
    with pytest.raises(ValueError, match='not linked'):
        research.resolve_artifact(ops, analysis_id)
    assessed = research.attach_assessment(ops, [initial['research_id']], analysis_id, 'A generated interpretation.')[0]
    db.session.commit()
    data = json.loads(ops.row.data_json)
    ops.row.status = 'completed'; ops.row.active_draft_id = None
    db.session.commit()
    data.pop('run_id', None); data['query'] = 'Continue the earlier legal research.'
    next_row = workflow.submit(ops.row.user_id, data)
    next_ops = step_ops(next_row)
    assert research.resolve_artifact(next_ops, analysis_id)['text'] == 'A generated interpretation.'
    assert research.resolve_artifact(next_ops, assessed)['parent_research_id'] == initial['research_id']
    assert [item['research_id'] for item in research.catalogue(next_row)] == [assessed]
    for user_id, draft_id in [(2, 1), (1, 2)]:
        unauthorized = SimpleNamespace(row=SimpleNamespace(user_id=user_id, chat_thread_id=draft_id))
        with pytest.raises(ValueError, match='unavailable'):
            research.resolve_artifact(unauthorized, assessed)


@pytest.mark.parametrize('text,query', [
    ('§ 778.110\nHourly rate employee.', '§ 778.110 Hourly rate employee'),
    ('hours worked in excess \nof 40', 'Hours worked in excess of 40'),
    ('A\t \r\nB\u00a0C', 'a b c'),
    ('“Employee’s” hourly—rate', '"Employee\'s" hourly-rate'),
    ('hourly‐rate and non‑discretionary pay', 'hourly-rate and non-discretionary pay'),
    ('compen\u00adsation', 'compensation'),
    ('Straße rate', 'STRASSE RATE'),
])
def test_source_phrase_matches_formatting_at_original_positions(text, query):
    prefix = 'Unrelated introduction. '
    body = prefix + text + ' Trailing material.'
    assert research._find_source_phrase(body, query, 0) == (len(prefix), len(prefix) + len(text.rstrip('.')))


@pytest.mark.parametrize('text,query', [
    ('§ 778.109', '§ 778.110'),
    ('hourly rate employee', 'hourly rate employer'),
    ('hourly rate employee', 'employee hourly rate'),
    ('non-discretionary', 'nondiscretionary'),
    ('hourly rate', 'houry rate'),
    ('anything', ' \t\n\u00ad'),
    ('anything', ''),
])
def test_source_phrase_does_not_guess_words_numbers_or_empty_queries(text, query):
    assert research._find_source_phrase(text, query, 0) is None


def test_authority_match_context_includes_previous_heading_and_following_exception(ops, monkeypatch):
    from backend.util.attachment_parser import manifest_from_blocks
    rid, sid = add_web_source(ops, monkeypatch)
    manifest = manifest_from_blocks([
        {'text': 'Unrelated cover.', 'page': 1},
        {'text': '5. Approval requirements\n' + 'Background. ' * 160, 'page': 2},
        {'text': '(b) A completed compatibility assessment is required.', 'page': 3},
        {'text': 'An existing approval is an exception.', 'page': 4},
        {'text': 'Unrelated appendix.', 'page': 5}])
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: {
        'status': 'read', 'text': manifest['text'], 'blocks': manifest['blocks'], 'sha256': 'original'})
    result = research.read(ops, read_args(rid, sid, query='compatibility assessment'))
    assert '5. Approval requirements' in result['text']
    assert 'An existing approval is an exception.' in result['text']
    assert result['match_fully_displayed'] is True
    assert result['match_start'] == manifest['text'].index('compatibility assessment')
    assert result['start'] <= manifest['blocks'][1]['start']
    assert record(result['passage_artifact_id'])['text'] == manifest['text'][result['start']:result['end']]


def test_tolerant_read_preserves_original_passages_locations_and_cache(ops, monkeypatch):
    rid, sid = add_web_source(ops, monkeypatch)
    prefix = 'Introductory material. ' * 700
    heading = '§ 778.110\nHourly\u00a0rate employee.'
    body = prefix + heading + '\n' + 'Further explanation. ' * 700
    calls = []
    def fetch(*args, **kwargs):
        calls.append(1)
        return {'status': 'read', 'text': body, 'sha256': 'original-hash',
                'blocks': [{'start': 0, 'end': len(prefix), 'page': 1},
                           {'start': len(prefix), 'end': len(body), 'page': 2}]}
    monkeypatch.setattr(sources, 'fetch_source', fetch)
    first = research.read(ops, read_args(rid, sid, query='§ 778.110 Hourly rate employee'))
    assert first['match_found']
    assert first['match_start'] == len(prefix)
    assert first['match_end'] == len(prefix) + len(heading) - 1
    assert first['start'] == 0
    assert first['end'] == first['start'] + research.PAGE_CHARACTERS
    assert first['text'] == body[first['start']:first['end']]
    assert heading not in first['text'] and first['match_fully_displayed'] is False
    assert first['reading_context'] == {'start': 0, 'end': len(body)}
    saved = record(first['passage_artifact_id'])
    assert saved['source_sha256'] == 'original-hash'
    assert (saved['match_start'], saved['match_end']) == (first['match_start'], first['match_end'])
    assert saved['locations'] == [{'start': 0, 'end': first['end'], 'page': 1}]
    second = research.read(ops, read_args(first['research_id'], sid, query='hourly rate employee'))
    assert second['source_artifact_id'] == first['source_artifact_id'] and calls == [1]
    missed = research.read(ops, read_args(second['research_id'], sid,
        query='hourly rate employee', start=len(prefix) + len(heading)))
    assert missed['match_found'] is False and 'passage_artifact_id' not in missed
    empty = research.read(ops, read_args(missed['research_id'], sid, query=' \t\u00ad'))
    assert empty['match_found'] is False and 'passage_artifact_id' not in empty
    page = research.read(ops, read_args(empty['research_id'], sid, start=first['next_start']))
    assert page['text'] == body[page['start']:page['end']]
    assert heading in page['text']
    assert calls == [1]
    for outcome in (missed, empty, page):
        assert outcome['match_start'] is None and outcome['match_end'] is None


@pytest.mark.parametrize('gap', [30, 14_000])
def test_match_end_finds_next_occurrence_inside_or_beyond_returned_chunk(ops, monkeypatch, gap):
    rid, sid = add_web_source(ops, monkeypatch)
    phrase = 'Hourly rate employee'
    later = 'Hourly\nrate employee'
    body = phrase + '\nTable of contents\n' + '.' * gap + later + '\nActual section\n' + '.' * 13_000
    calls = []
    def fetch(*args, **kwargs):
        calls.append(1)
        return {'status': 'read', 'text': body}
    monkeypatch.setattr(sources, 'fetch_source', fetch)
    first = research.read(ops, read_args(rid, sid, query=phrase))
    assert (first['match_start'], first['match_end']) == (0, len(phrase))
    assert first['next_start'] == research.PAGE_CHARACTERS
    position = body.index(later)
    assert (position < first['next_start']) is (gap == 30)
    second = research.read(ops, read_args(first['research_id'], sid, query=phrase, start=first['match_end']))
    assert (second['match_start'], second['match_end']) == (position, position + len(later))
    assert body[second['match_start']:second['match_end']] == later
    assert second['text'] == body[second['start']:second['end']]
    assert second['source_artifact_id'] == first['source_artifact_id']
    db.session.commit()
    db.session.expire_all()
    saved = record(second['passage_artifact_id'])
    assert (saved['match_start'], saved['match_end']) == (position, position + len(later))
    restarted = research.read(ops, read_args(second['research_id'], sid, query=phrase))
    assert restarted['match_start'] == 0  # No automatic table-of-contents skipping.
    assert calls == [1]


@pytest.mark.parametrize('query', ['', 'absent', 'source'])
def test_search_with_no_match_or_match_at_end_returns_unambiguous_positions(ops, monkeypatch, query):
    rid, sid = add_web_source(ops, monkeypatch)
    body = 'Short source'
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: {'status': 'read', 'text': body})
    found = research.read(ops, read_args(rid, sid, query=query))
    if query == 'source':
        assert (found['match_start'], found['match_end']) == (6, len(body))
        assert found['next_start'] is None
        exhausted = research.read(ops, read_args(found['research_id'], sid, query=query, start=found['match_end']))
        assert exhausted['end_of_source']
        assert exhausted['match_start'] is None and exhausted['match_end'] is None
    else:
        assert found['match_found'] is False
        assert found['match_start'] is None and found['match_end'] is None
        assert 'passage_artifact_id' not in found


def test_source_read_errors_and_query_misses_are_saved_observations(ops, monkeypatch):
    rid, sid = add_web_source(ops, monkeypatch)
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: {'status': 'unavailable', 'error': 'The source returned HTTP 429.', 'http_status': 429, 'error_code': 'source_unavailable'})
    failed = research.read(ops, read_args(rid, sid))
    assert failed['error'] and '429' in failed['read_error']
    assert failed['match_start'] is None and failed['match_end'] is None
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: {'status': 'read', 'text': 'Some readable source text.'})
    missed = research.read(ops, read_args(failed['research_id'], sid, query='not in this text'))
    assert missed['match_found'] is False and 'passage_artifact_id' not in missed
    assert record(missed['research_id'])['sources'][0]['read_errors']
    assert missed['match_start'] is None and missed['match_end'] is None


def test_read_authority_result_omits_whole_record_metadata(ops, monkeypatch):
    rid, sid = add_web_source(ops, monkeypatch)
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: {
        'status': 'read', 'text': 'Readable passage for the selected source.'})
    result = research.read(ops, read_args(rid, sid))
    for key in ('coverage', 'extraction', 'authorities', 'review_items',
                'review_limitations', 'interruption_recovery'):
        assert key not in result
    assert result['coverage_summary']['complete'] == record(
        result['research_id'])['coverage']['complete']
    assert 'quotation_locations' in result['extraction_summary']
    assert result['research_id'] and result['source_id'] == sid


def test_lookup_result_keeps_authorities_but_not_full_record_metadata(ops, monkeypatch):
    monkeypatch.setattr(sources, 'lookup_citations',
                        lambda *a, **kw: ([case_result()], None))
    result = research.lookup(ops, lookup_args('A cited case ' + CITATION))
    assert result['authorities'][0]['kind'] == 'case'
    assert 'coverage' not in result
    assert result['extraction']['quotation_locations']
    saved = record(result['research_id'])
    assert result['coverage_summary']['complete'] == saved['coverage']['complete']
    assert 'quotation_locations' in result['extraction_summary']
    assert saved['coverage']['targets']


def test_read_authority_failure_omits_whole_record_metadata(ops, monkeypatch):
    rid, sid = add_web_source(ops, monkeypatch)
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: {
        'status': 'unavailable', 'error': 'The source returned HTTP 404.',
        'http_status': 404, 'error_code': 'source_unavailable'})
    result = research.read(ops, read_args(rid, sid))
    assert result['error']
    for key in ('coverage', 'extraction', 'authorities', 'review_items',
                'review_limitations', 'interruption_recovery'):
        assert key not in result
    assert result['coverage_summary']['complete'] == record(
        result['research_id'])['coverage']['complete']


def test_search_result_keeps_findings_and_compact_summaries(ops, monkeypatch):
    initial = research.lookup(ops, lookup_args('A cited case ' + CITATION))
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: {
        'results': [web_result()], 'error': None})
    result = research.search(ops, SimpleNamespace(
        research_id=initial['research_id'], authority_ids=[],
        query='Find the official source', provider='web'))
    assert result['sources'] and result['source_count'] == 1
    assert 'coverage' not in result and 'extraction' not in result
    assert result['coverage_summary'] and result['extraction_summary']
    assert result['research_id']


def authority_web_sources(ops, monkeypatch, urls):
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([case_result()], None))
    initial = research.lookup(ops, lookup_args('A cited case ' + CITATION))
    authority_ids = [item['id'] for item in initial['authorities']]
    rid = initial['research_id']
    for url in urls:
        monkeypatch.setattr(sources, 'search_sources', lambda *a, u=url, **kw: {
            'results': [web_result(u)], 'error': None})
        result = research.search(ops, SimpleNamespace(
            research_id=rid, authority_ids=authority_ids,
            query='Find the official source', provider='web'))
        rid = result['research_id']
    data = record(rid)
    by_url = {sources.canonical_source_url(item.get('url') or ''): item['id']
              for item in data['sources'] if item.get('url')}
    return rid, authority_ids, by_url


def test_tracking_parameter_variants_share_source_identity(ops, monkeypatch):
    rid, _, by_url = authority_web_sources(ops, monkeypatch, [
        'https://official.example/rule?utm_source=openai',
        'https://official.example/rule'])
    assert len([item for item in record(rid)['sources'] if item.get('type') == 'web']) == 1
    assert by_url['https://official.example/rule']


@pytest.mark.parametrize('failure', [
    {'status': 'unavailable', 'error': 'The source returned HTTP 404.',
     'http_status': 404, 'error_code': 'source_unavailable'},
    {'status': 'unavailable', 'error': 'The source HTTPS/TLS connection failed: certificate verify failed.',
     'error_code': 'source_tls_error'},
], ids=['not-found', 'tls'])
def test_terminal_source_failure_lists_alternatives_and_suppresses_retry(ops, monkeypatch, failure):
    rid, _, by_url = authority_web_sources(ops, monkeypatch, [
        'https://official.example/a', 'https://official.example/b'])
    failed_id = by_url['https://official.example/a']
    alternative_id = by_url['https://official.example/b']
    calls = []

    def fetch(source, **kwargs):
        calls.append(source['id'])
        if source['id'] == failed_id:
            return failure
        return {'status': 'read', 'text': 'Readable alternative.'}

    monkeypatch.setattr(sources, 'fetch_source', fetch)
    first = research.read(ops, read_args(rid, failed_id))
    assert first['attempts'] == 1 and first['retryable'] is False
    assert first['remaining_attempts'] == 0
    assert not first.get('passage_artifact_id')
    saved = next(item for item in record(first['research_id'])['sources'] if item['id'] == failed_id)
    assert saved['read_errors'][-1]['error_code'] == failure['error_code']
    assert saved['read_errors'][-1]['error'] == failure['error']
    assert not saved.get('reads')
    assert not next(item for item in record(rid)['sources'] if item['id'] == failed_id).get('read_errors')
    assert alternative_id in first['alternative_source_ids']
    assert first['next_action'] == 'choose_another_source'
    second = research.read(ops, read_args(first['research_id'], failed_id))
    assert second['retry_suppressed'] is True
    assert calls == [failed_id]
    corrected = research.read(ops, read_args(first['research_id'], alternative_id))
    assert corrected['text'] == 'Readable alternative.'


def test_tls_failure_without_alternative_preserves_gap_and_another_host_remains_readable(ops, monkeypatch):
    failed_url = 'https://official.example/section'
    other_url = 'https://other-official.example/section'
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: {
        'results': [web_result(failed_url)], 'error': None})
    found = research.search(ops, SimpleNamespace(research_id=None, authority_ids=[],
        query='Find an official rule', provider='web'))
    sid = found['sources'][0]['id']
    calls = []

    def fetch(source, **kwargs):
        calls.append(source['url'])
        if source['url'] == failed_url:
            return {'status': 'unavailable', 'error': 'The source HTTPS/TLS connection failed.',
                    'url': failed_url, 'requested_url': failed_url, 'error_code': 'source_tls_error'}
        return {'status': 'read', 'text': 'Original rule from another official source.'}

    monkeypatch.setattr(sources, 'fetch_source', fetch)
    failed = research.read(ops, read_args(found['research_id'], sid))
    assert failed['retryable'] is False and failed['alternative_source_ids'] == []
    assert failed['next_action'] == 'search_for_official_source'
    assert 'disclose the source-access limitation' in failed['message']
    assert failed['read_status'] == 'source_unavailable'
    assert failed['reading_progress']['status'] == 'unknown'

    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: {
        'results': [web_result(other_url)], 'error': None})
    alternate = research.search(ops, SimpleNamespace(research_id=failed['research_id'], authority_ids=[],
        query='Find another official copy', provider='web'))
    result = research.read(ops, read_args(alternate['research_id'], alternate['sources'][0]['id']))
    assert result['text'] == 'Original rule from another official source.'
    assert calls == [failed_url, other_url]


def test_blocked_opinion_recovery_promotes_matching_sources_without_automatic_fetch(ops, monkeypatch):
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: (
        [case_result(status=404, cluster_id=None)], None))
    initial = research.lookup(ops, lookup_args(CITATION))
    authority_id = initial['authorities'][0]['id']
    blocked = 'https://publisher.example/smith.pdf'
    official = 'https://court.example/opinions/smith.pdf'
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: {
        'results': [{**web_result(blocked), 'title': f'Smith v. Jones, {CITATION}'}]})
    discovered = research.search(ops, SimpleNamespace(research_id=initial['research_id'],
        authority_ids=[], query='Smith v. Jones', provider='web'))
    source_id = discovered['sources'][0]['id']
    calls = []

    def fetch(source, **kwargs):
        calls.append(source['url'])
        if source['url'] == blocked:
            return {'status': 'unavailable', 'error': 'The source returned HTTP 403.',
                    'http_status': 403, 'error_code': 'source_blocked'}
        return {'status': 'read', 'text': 'The underlying opinion text.'}

    monkeypatch.setattr(sources, 'fetch_source', fetch)
    failure = research.read(ops, read_args(discovered['research_id'], source_id))
    assert failure['read_status'] == 'source_unavailable' and failure['http_status'] == 403
    assert failure['authority_targets'][0]['authority_id'] == authority_id
    unrelated = [web_result(f'https://court.example/other/{index}') for index in range(7)]
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: {'results': [
        *unrelated, {**web_result(official), 'title': f'Smith v. Jones, {CITATION}'}
    ]})
    recovered = research.search(ops, SimpleNamespace(research_id=failure['research_id'],
        authority_ids=[authority_id], query='Smith v. Jones official court copy', provider='web'))
    assert recovered['sources'][0]['url'] == official
    assert calls == [blocked]
    again = research.read(ops, read_args(recovered['research_id'], source_id))
    assert again['retry_suppressed'] and again['alternative_sources'][0]['url'] == official
    assert calls == [blocked]
    result = research.read(ops, read_args(recovered['research_id'], recovered['sources'][0]['id']))
    assert result['read_status'] == 'passage_returned'
    assert result['text'] == 'The underlying opinion text.'
    assert calls == [blocked, official]


def test_grouped_web_search_keeps_blocked_opinion_attempts_separate(ops, monkeypatch):
    second_citation = '124 U.S. 457'
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([
        case_result(status=404, cluster_id=None, citation=citation)
        for citation in (CITATION, second_citation)
    ], None))
    initial = research.lookup(ops, lookup_args(f'{CITATION}; {second_citation}'))
    authority_ids = {item['lookup_citation']: item['id'] for item in initial['authorities']}
    first_id, second_id = authority_ids[CITATION], authority_ids[second_citation]
    blocked_urls = [f'https://publisher.example/first/{index}' for index in range(3)]
    second_url = 'https://court.example/second.pdf'
    unidentified = 'https://publisher.example/unidentified'
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: {'results': [
        *({**web_result(url), 'title': CITATION} for url in blocked_urls),
        {**web_result(second_url), 'title': second_citation},
        web_result(unidentified),
    ]})
    found = research.search(ops, SimpleNamespace(research_id=initial['research_id'],
        authority_ids=[first_id, second_id], query='Search for both opinions', provider='web'))
    by_url = {item['url']: item for item in found['sources']}
    assert by_url[unidentified]['authority_ids'] == []
    assert by_url[second_url]['authority_ids'] == [second_id]
    assert all(by_url[url]['authority_ids'] == [first_id] for url in blocked_urls)

    def fetch(source, **kwargs):
        if source['url'] == second_url:
            return {'status': 'read', 'text': 'Second opinion text.'}
        return {'status': 'unavailable', 'http_status': 403, 'error_code': 'source_blocked'}

    monkeypatch.setattr(sources, 'fetch_source', fetch)
    research_id = found['research_id']
    for url in blocked_urls:
        blocked = research.read(ops, read_args(research_id, by_url[url]['id']))
        assert [item['authority_id'] for item in blocked['authority_targets']] == [first_id]
        assert second_url not in [item['url'] for item in blocked['alternative_sources']]
        research_id = blocked['research_id']
    assert blocked['authority_attempts'] == 3
    result = research.read(ops, read_args(research_id, by_url[second_url]['id']))
    assert result['text'] == 'Second opinion text.'


@pytest.mark.parametrize('failure', [
    {'status': 'unavailable', 'error': 'The source returned HTTP 429.',
     'http_status': 429, 'error_code': 'source_unavailable', 'retry_after': '7'},
    {'status': 'unavailable', 'error': 'Source retrieval exceeded its time limit.',
     'error_code': 'source_unavailable'},
], ids=['rate-limit', 'timeout'])
def test_retryable_source_failure_allows_one_controller_retry(ops, monkeypatch, failure):
    rid, _, by_url = authority_web_sources(ops, monkeypatch, ['https://official.example/a'])
    sid = by_url['https://official.example/a']
    calls = []
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: calls.append(1) or failure)
    first = research.read(ops, read_args(rid, sid))
    assert first['retryable'] is True and first['remaining_attempts'] == 1
    assert first['retry_after'] == failure.get('retry_after')
    assert first['next_action'] == 'retry_same_source'
    second = research.read(ops, read_args(first['research_id'], sid))
    assert second['attempts'] == 2 and second['retryable'] is False
    third = research.read(ops, read_args(second['research_id'], sid))
    assert third['retry_suppressed'] is True
    assert len(calls) == 2


def test_authority_source_attempt_cap_blocks_fourth_source(ops, monkeypatch):
    urls = [f'https://official.example/{name}' for name in ('a', 'b', 'c', 'd')]
    rid, _, by_url = authority_web_sources(ops, monkeypatch, urls)
    calls = []

    def fetch(source, **kwargs):
        calls.append(source['id'])
        return {'status': 'unavailable', 'error': 'The source returned HTTP 404.',
                'http_status': 404, 'error_code': 'source_unavailable'}

    monkeypatch.setattr(sources, 'fetch_source', fetch)
    current = rid
    for url in urls[:3]:
        result = research.read(ops, read_args(current, by_url[url]))
        assert not result.get('retry_suppressed')
        current = result['research_id']
    fourth = by_url[urls[3]]
    result = research.read(ops, read_args(current, fourth))
    assert result['retry_suppressed'] is True
    assert result['authority_attempts'] == 3
    assert result['remaining_authority_attempts'] == 0
    assert result['next_action'] == 'disclose_gap'
    assert fourth not in calls


@pytest.mark.parametrize('failure,expected,forbidden', [
    ({'status': 'unavailable', 'error': 'The source HTTPS/TLS connection failed: certificate verify failed.',
      'error_code': 'source_tls_error'},
     'HTTPS/TLS connection failed', 'timed out'),
    ({'status': 'unavailable', 'error': 'The source returned HTTP 404.',
      'http_status': 404, 'error_code': 'source_unavailable'},
     'not found (HTTP 404)', 'access-challenge'),
    ({'status': 'unavailable', 'error': 'The source returned HTTP 429.',
      'http_status': 429, 'error_code': 'source_unavailable'},
     'rate-limited the request (HTTP 429)', 'access-challenge'),
    ({'status': 'unavailable', 'error': 'Source retrieval exceeded its time limit.',
      'error_code': 'source_unavailable'},
     'timed out', 'access-challenge'),
    ({'status': 'unavailable', 'error': 'The PDF has no readable native text; OCR was not performed.',
      'error_code': 'source_unavailable'},
     'could not be extracted', 'access-challenge'),
    ({'status': 'unavailable', 'error': 'The source returned an access challenge or access-denied page.',
      'error_code': 'source_blocked'},
     'access was denied or challenged', None),
])
def test_source_unavailable_messages_describe_the_actual_failure(
        ops, monkeypatch, failure, expected, forbidden):
    rid, sid = add_web_source(ops, monkeypatch)
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: failure)
    result = research.read(ops, read_args(rid, sid))
    assert result['error']
    assert expected in result['message']
    if forbidden:
        assert forbidden not in result['message']
    assert 'does not establish that the authority is invalid' in result['message']


def test_unlocatable_provider_citation_remains_a_lead_without_an_invented_occurrence(ops, monkeypatch):
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([case_result(citation='123 US 456')], None))
    result = research.lookup(ops, lookup_args('The wrapped citation 123\nU.S. 456 is in this paragraph.'))
    authority = record(result['research_id'])['authorities'][0]
    assert authority['occurrences'] == []
    assert authority['provider_outcomes'][0]['citation'] == '123 US 456'
    assert authority['candidates'][0]['case_name'] == 'Smith v. Jones'


def test_standalone_search_can_start_without_any_invented_case(ops, monkeypatch):
    initial = research.lookup(ops, lookup_args('Find authorities addressing the legal research question.'))
    assert initial['authority_count'] == 0
    monkeypatch.setattr(sources, 'search_sources', lambda *a, **kw: {'results': [web_result()], 'error': None})
    found = research.search(ops, SimpleNamespace(research_id=initial['research_id'], authority_ids=[],
        query='public legal question', provider='web'))
    assert found['source_count'] == 1 and found['authority_count'] == 0
    with pytest.raises(ValueError, match='Authority IDs'):
        research.search(ops, SimpleNamespace(research_id=found['research_id'], authority_ids=['invented'],
            query='public legal question', provider='web'))


def test_empty_end_of_source_is_not_marked_as_a_read_passage(ops, monkeypatch):
    rid, sid = add_web_source(ops, monkeypatch)
    monkeypatch.setattr(sources, 'fetch_source', lambda *a, **kw: {'status': 'read', 'text': 'Short source.'})
    result = research.read(ops, read_args(rid, sid, start=len('Short source.')))
    assert result['match_start'] is None and result['match_end'] is None
    searched = research.read(ops, read_args(result['research_id'], sid, query='source', start=len('Short source.')))
    assert searched['match_start'] is None and searched['match_end'] is None
    assert searched['end_of_source']
    assert result['end_of_source'] and 'passage_artifact_id' not in result
    saved = record(result['research_id'])
    assert saved['sources'][0]['passage_artifact_ids'] == []


def test_tools_run_through_controller_and_analysis_links_a_new_snapshot(agent, monkeypatch):
    from backend.ai import base
    from tests.test_agent_controller import operation, last_result
    monkeypatch.setattr(research, '_discover_mentions', lambda *a, **kw: [])
    monkeypatch.setattr(sources, 'lookup_citations', lambda *a, **kw: ([case_result()], None))
    operation(agent, monkeypatch, 'lookup_authorities', {
        'targets': [{'file_id': None, 'draft_id': None, 'text': CITATION, 'start': None, 'end': None}],
        'purpose': 'Research the cited decision.', 'research_id': None})
    initial = last_result(agent)
    assert initial['kind'] == 'authority_research' and initial['authority_count'] == 1
    monkeypatch.setattr(base, 'chat_completion', lambda *a, **kw: 'The database identifies a candidate; substantive support is not assessed.')
    operation(agent, monkeypatch, 'analyze_material', {'instructions': 'Assess identity observations only.',
        'material_ids': [initial['research_id']]})
    analyzed = last_result(agent)
    assert len(analyzed['research_ids']) == 1
    updated = record(analyzed['research_ids'][0])
    assert updated['parent_research_id'] == initial['research_id']
    assert updated['assessments'][0]['artifact_id'] == analyzed['artifact_id']
