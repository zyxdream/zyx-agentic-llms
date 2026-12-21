"""Recorded passage expansion through real SQL tools; all providers are offline."""
import copy
import json
import uuid
from types import SimpleNamespace

import pytest

from backend.ai import agent_tools, base
from backend.database import db
from backend.models import AgentArtifact, AgentStep, WorkspaceRun
from backend.domains.legal import authority_sources
from backend.util import source_expansion, document_reading
from backend.util.tool_errors import ToolExecutionError
from tests.test_agent_controller import agent, call, last_result, tick
from tests.test_document_preparation import app
from tests.test_agent_spreadsheets import add_input


def operation(row, monkeypatch, name, args):
    # Provider call IDs are unique across decisions; receipts use that identity.
    monkeypatch.setattr(base, 'responses_completion', lambda request:
        call(name, args, call_id='expansion-' + uuid.uuid4().hex))
    assert tick(row) == {'continued': True}
    return tick(row)


def value(uid):
    return json.loads(db.session.get(AgentArtifact, uid).content_json)


def selection(result, positions=None):
    uid = result.get('passage_artifact_id') or result['artifact_id']
    ids = [p['passage_id'] for entry in value(uid)['passage_catalogues'] for p in entry['catalogue']['passages']]
    return {'artifact_id': uid, 'passage_ids': ids if positions is None else [ids[i] for i in positions]}


def arguments(selections=None, **extra):
    return {'artifact_id': None, 'ranges': [], 'start': 0, 'end': None,
            'selections': selections or [], 'continuation_id': None, **extra}


def uploaded(row, monkeypatch, text, *, start=0, end=None, filename='requirements.txt'):
    fid = add_input(row, monkeypatch, filename, text.encode())
    assert operation(row, monkeypatch, 'read_sources', {'artifact_id': None, 'start': 0, 'end': None,
        'ranges': [{'file_id': fid, 'start': start, 'end': len(text) if end is None else end}]}) == {'continued': True}
    return fid, last_result(row)


def external(row, monkeypatch, text, *, blocks=None, url='https://publisher.example/original'):
    monkeypatch.setattr(authority_sources, '_public_url', lambda s: s)
    assert operation(row, monkeypatch, 'search_legal_sources', {
        'research_id': None, 'authority_ids': [], 'query': url, 'provider': 'web'}) == {'continued': True}
    found = last_result(row)
    monkeypatch.setattr(authority_sources, 'fetch_source', lambda *a, **kw: {
        'status': 'read', 'text': text, 'blocks': blocks or [], 'url': url, 'title': 'Original',
        'opinion_id': None, 'opinion_type': None, 'sha256': 'frozen-original'})
    assert operation(row, monkeypatch, 'read_authority', {
        'research_id': found['research_id'], 'source_id': found['sources'][0]['id'],
        'opinion_id': None, 'query': None, 'start': 0}) == {'continued': True}
    result = last_result(row)
    assert not result.get('error'), result
    monkeypatch.setattr(authority_sources, 'fetch_source', lambda *a, **kw: pytest.fail('Expansion fetched a source'))
    monkeypatch.setattr(authority_sources, 'resolve_page_metadata', lambda *a, **kw: pytest.fail('Expansion requested metadata'))
    return result


def expand(row, monkeypatch, selected):
    assert operation(row, monkeypatch, 'read_sources', arguments(selected)) == {'continued': True}
    result = last_result(row)
    assert not result.get('error'), result
    return result


def test_partial_original_expands_to_original_requirement_and_exception(agent, monkeypatch):
    text = 'Covered project definition.\n\nApproval is required.\n\nPreviously approved projects are exempt.\n\nAppendix.'
    start, end = text.index('Approval'), text.index('Previously')
    fid, original = uploaded(agent, monkeypatch, text, start=start, end=end)
    result = expand(agent, monkeypatch, [selection(original)])
    assert 'Covered project definition.' in result['text']
    assert 'Previously approved projects are exempt.' in result['text'] and 'Appendix.' not in result['text']
    assert result['references'][0]['file_id'] == fid
    assert result['references'][0]['start'] == 0 and result['end'] == text.index('Appendix.')
    assert result['reading_context_complete'] and result['next_read'] is None
    assert value(original['artifact_id'])['references'][0]['start'] == start
    assert value(result['artifact_id'])['kind'] == 'source'
    assert not document_reading.sessions(agent)


def test_external_expansion_reuses_exact_cache_and_can_be_selected_again(agent, monkeypatch):
    text = 'Definition.\n\nApproval is required.\n\nAn existing approval is an exception.\n\nAppendix.'
    original = external(agent, monkeypatch, text)
    result = expand(agent, monkeypatch, [selection(original, [1])])
    assert result['kind'] == 'authority_source' and result['artifact_id'] == result['passage_artifact_id']
    assert result['source_artifact_id'] == original['source_artifact_id']
    assert result['text'] == text[:text.index('Appendix.')]
    assert result['text_origin'] == 'saved_text' and result['match_found'] is None
    again = expand(agent, monkeypatch, [selection(result, [1])])
    assert again['source_artifact_id'] == original['source_artifact_id']
    assert again['text'] == result['text']


def test_multiple_selections_merge_overlaps_and_continue_separate_sources(agent, monkeypatch):
    text = '\n\n'.join(f'Paragraph {i}.' for i in range(10))
    _, original = uploaded(agent, monkeypatch, text)
    other = external(agent, monkeypatch, 'External requirement.\n\nExternal exception.')
    result = expand(agent, monkeypatch, [selection(original, [1, 2, 8]), selection(other)])
    assert result['text'].count('Paragraph 1.') == 1
    assert 'Paragraph 3.' in result['text'] and 'Paragraph 4.' not in result['text']
    assert len(result['expanded_from'][0]['passage_ids']) == 2
    assert result['reading_context_complete'] and result['next_read']
    assert operation(agent, monkeypatch, 'read_sources', result['next_read']) == {'continued': True}
    second = last_result(agent)
    assert 'Paragraph 8.' in second['text'] and 'Paragraph 1.' not in second['text']
    assert operation(agent, monkeypatch, 'read_sources', second['next_read']) == {'continued': True}
    third = last_result(agent)
    assert third['kind'] == 'authority_source' and third['next_read'] is None
    count = AgentArtifact.query.filter_by(run_id=agent.id).count()
    assert operation(agent, monkeypatch, 'read_sources', second['next_read']) == {'continued': True}
    assert last_result(agent) == third
    assert AgentArtifact.query.filter_by(run_id=agent.id).count() == count


@pytest.mark.parametrize('bad', ['unknown', 'generated', 'legacy'])
def test_invalid_selection_saves_no_expansion_or_original_read(agent, monkeypatch, bad):
    _, original = uploaded(agent, monkeypatch, 'Requirement.\n\nException.')
    selected = selection(original)
    artifact = db.session.get(AgentArtifact, original['artifact_id'])
    if bad == 'unknown':
        selected['passage_ids'] = ['unknown']
    else:
        saved = json.loads(artifact.content_json)
        if bad == 'generated':
            artifact.kind = 'analysis'
        else:
            saved.pop('passage_catalogues')
            artifact.content_json = json.dumps(saved)
        db.session.commit()
    count = AgentArtifact.query.filter_by(run_id=agent.id).count()
    assert operation(agent, monkeypatch, 'read_sources', arguments([selected])) == {'continued': True}
    assert last_result(agent)['error']
    assert AgentArtifact.query.filter_by(run_id=agent.id).count() == count


@pytest.mark.parametrize('extra', [{'artifact_id': 'other'}, {'ranges': [{'file_id': 'file', 'start': 0, 'end': 1}]},
                                  {'start': 1}, {'end': 20}, {'continuation_id': 'cursor'}])
def test_selection_modes_cannot_be_mixed(extra):
    with pytest.raises(ValueError, match='Use selections or continuation_id'):
        agent_tools.arguments('read_sources', arguments([{'artifact_id': 'read', 'passage_ids': ['p']}], **extra))


def test_strict_schema_and_legacy_read_arguments():
    parsed = agent_tools.arguments('read_sources', {'artifact_id': 'old-read', 'ranges': [], 'start': 0, 'end': None})
    assert parsed.selections == [] and parsed.continuation_id is None
    schema = next(t['parameters'] for t in agent_tools.definitions() if t['name'] == 'read_sources')
    assert set(schema['required']) == set(schema['properties'])
    assert {'type': 'null'} in schema['properties']['continuation_id']['anyOf']


def test_pdf_context_returns_recorded_surrounding_pages(agent, monkeypatch):
    from backend.util.attachment_parser import manifest_from_blocks
    manifest = manifest_from_blocks([{'page': i, 'text': text} for i, text in enumerate([
        'Cover.', 'Requirements heading.', 'Approval is required.', 'Prior approval is an exception.', 'Appendix.'], 1)])
    original = external(agent, monkeypatch, manifest['text'], blocks=manifest['blocks'])
    result = expand(agent, monkeypatch, [selection(original, [2])])
    assert [loc['page'] for loc in result['locations']] == [2, 3, 4]
    assert 'Requirements heading.' in result['text'] and 'Prior approval is an exception.' in result['text']
    assert 'Cover.' not in result['text'] and 'Appendix.' not in result['text']
    assert result['matched_published_pages'] is None


def test_native_word_expansion_uses_the_containing_section(agent, monkeypatch, tmp_path):
    from tests.test_attachment_structure import word_file, paragraph
    from backend.util import source_context
    heading = '<w:pStyle w:val="Heading1"/>'
    styles = '<w:style w:styleId="Heading1"><w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style>'
    path = word_file(tmp_path, ''.join([paragraph('Approval', heading), paragraph('Definition.'),
        paragraph('Approval is required.'), paragraph('Exception.'), paragraph('Other', heading), paragraph('Appendix.')]), styles=styles)
    fid = add_input(agent, monkeypatch, 'native.docx', path.read_bytes())
    doc = source_context.document(json.loads(agent.data_json)['document_snapshot'], fid)
    text = doc['manifest']['text']
    start, end = text.index('Approval is required.'), text.index('Exception.')
    operation(agent, monkeypatch, 'read_sources', {'artifact_id': None, 'ranges': [
        {'file_id': fid, 'start': start, 'end': end}], 'start': 0, 'end': None})
    result = expand(agent, monkeypatch, [selection(last_result(agent))])
    assert result['references'][0]['start'] == 0 and result['end'] == text.index('Other')
    assert 'Exception.' in result['text'] and 'Appendix.' not in result['text']


@pytest.mark.parametrize('origin', ['uploaded', 'external'])
def test_oversized_context_continues_without_gaps_within_measured_headroom(agent, monkeypatch, origin):
    text = 'Requirements.\n\n' + 'Original conditions and explanation. ' * 1400 + '\n\nAn existing approval is an exception.'
    if origin == 'uploaded':
        _, original = uploaded(agent, monkeypatch, text)
    else:
        original = external(agent, monkeypatch, text)
    budget = {'basis': 'controller_context', 'available_tokens': 2200, 'current_available_tokens': 2200}
    monkeypatch.setattr(source_expansion, 'controller_read_budget', lambda ops: budget)
    result = expand(agent, monkeypatch, [selection(original, [1])])
    pages = [result]
    while result['next_read']:
        operation(agent, monkeypatch, 'read_sources', result['next_read'])
        result = last_result(agent)
        assert not result.get('error'), result
        pages.append(result)
        assert len(pages) < 40
    assert len(pages) > 1 and all(a['end'] == b['start'] for a, b in zip(pages, pages[1:]))
    assert pages[0]['start'] == 0 and pages[-1]['end'] == len(text)
    assert all(p['reading_budget']['estimated_reply_tokens'] <= 2200 for p in pages)
    assert pages[-1]['reading_context_complete']
    for page in pages:
        uid = page.get('passage_artifact_id') or page['artifact_id']
        saved = value(uid)
        if origin == 'external':
            assert saved['text'] == text[page['start']:page['end']]
        else:
            assert saved['references'][0]['start'] == page['start']
            # The source renderer inserts block labels between original blocks.
            from backend.util import source_context
            doc = source_context.document(json.loads(agent.data_json)['document_snapshot'], saved['references'][0]['file_id'])
            for block in doc['manifest']['blocks']:
                lo, hi = max(page['start'], block['start']), min(page['end'], block['end'])
                if lo < hi:
                    assert text[lo:hi] in saved['text']


@pytest.mark.parametrize('origin', ['uploaded', 'external'])
def test_capacity_failure_does_not_save_passage_or_expansion_cursor(agent, monkeypatch, origin):
    if origin == 'uploaded':
        _, original = uploaded(agent, monkeypatch, 'Requirement.\n\nException.')
    else:
        original = external(agent, monkeypatch, 'Requirement.\n\nException.')
    before = {kind: AgentArtifact.query.filter_by(run_id=agent.id, kind=kind).count()
              for kind in ('source', 'authority_source', source_expansion.KIND)}
    monkeypatch.setattr(source_expansion, 'controller_read_budget', lambda ops:
        {'basis': 'controller_context', 'available_tokens': 100, 'current_available_tokens': 100})
    operation(agent, monkeypatch, 'read_sources', arguments([selection(original)]))
    result = last_result(agent)
    assert result['error'] and result['code'].endswith('context_capacity')
    assert before == {kind: AgentArtifact.query.filter_by(run_id=agent.id, kind=kind).count() for kind in before}


@pytest.mark.parametrize('damage', ['deleted', 'opinion', 'text'])
def test_external_cache_mismatch_cannot_silently_fetch_or_switch(agent, monkeypatch, damage):
    original = external(agent, monkeypatch, 'Before.\n\nRequirement.\n\nException.')
    cache = db.session.get(AgentArtifact, original['source_artifact_id'])
    stored = json.loads(cache.content_json)
    if damage == 'deleted':
        db.session.delete(cache)
    else:
        stored['opinion_id' if damage == 'opinion' else 'text'] = 999 if damage == 'opinion' else 'Changed original'
        cache.content_json = json.dumps(stored)
    db.session.commit()
    before = AgentArtifact.query.filter_by(run_id=agent.id).count()
    operation(agent, monkeypatch, 'read_sources', arguments([selection(original)]))
    assert last_result(agent)['error']
    if damage == 'deleted':
        assert last_result(agent)['code'] == 'source_expansion_cache_unavailable'
        assert last_result(agent)['next_action']
    assert AgentArtifact.query.filter_by(run_id=agent.id).count() == before


def test_uploaded_source_version_is_checked_before_expansion(agent, monkeypatch):
    from backend.util import source_context
    fid, original = uploaded(agent, monkeypatch, 'Requirement.\n\nException.')
    snapshot = json.loads(agent.data_json)['document_snapshot']
    doc = source_context.document(snapshot, fid)
    ops = SimpleNamespace(row=agent, snapshot=snapshot, document=lambda uid: {**doc, 'artifact_id': 'changed-version'})
    with pytest.raises(ToolExecutionError) as exc:
        source_expansion._resolve(ops, [agent_tools.passages.EvidenceSelection(**selection(original))])
    assert any('source version changed' in issue['message'] for issue in exc.value.details['issues'])


def test_expanded_originals_reach_writer_review_and_comparison_as_originals(agent, monkeypatch):
    from backend.util import document_drafts, draft_review_evidence, research_follow_up
    from backend.workspace import comparison_judge_input, comparison_last_prompt
    text = 'Definition.\n\nApproval is required.\n\nPreviously approved projects are exempt.'
    original = external(agent, monkeypatch, text)
    result = expand(agent, monkeypatch, [selection(original, [1])])
    calls = []
    def writer(**kwargs):
        calls.append(kwargs)
        return document_drafts.MarkdownDraftResult(title='Assessment', markdown='Approval is required unless prior approval applies.', update_court_format=False)
    monkeypatch.setattr(document_drafts, 'write_document', writer)
    operation(agent, monkeypatch, 'create_draft', {'instructions': 'Explain the condition.', 'material_ids': [result['artifact_id']], 'domain': 'general'})
    candidate = last_result(agent)['artifact_id']
    assert any(m.get('text') == text for m in calls[0]['materials'])
    through = AgentStep.query.filter_by(run_id=agent.id).count() + 1
    reviewed = draft_review_evidence.collect(agent, candidate, through=through, additional_ids=[result['artifact_id']])
    assert any(m.get('text') == text for m in reviewed['materials'])
    _, _, external_items, _ = comparison_judge_input._step_materials(agent, [], candidate)
    selected = [m for m in external_items if m.get('artifact_id') == result['artifact_id']]
    assert len(selected) == 1 and selected[0]['evidence_type'] == 'read_passage'
    assert selected[0]['text'] == text  # No duplicate observation/body evidence.
    assert comparison_last_prompt._read_origin(agent, result, arguments([selection(original)]), []) == 'external_original_passage'
    operation(agent, monkeypatch, 'read_sources', {'artifact_id': result['artifact_id'], 'ranges': [], 'start': 0, 'end': None})
    reread = AgentStep.query.filter_by(run_id=agent.id, kind='tool').order_by(AgentStep.sequence.desc()).first()
    assert not research_follow_up.returned_authority(reread, last_result(agent))


def test_navigation_is_not_material_and_cached_continuation_revalidates(agent, monkeypatch):
    text = '\n\n'.join(f'Paragraph {i}.' for i in range(12))
    _, original = uploaded(agent, monkeypatch, text)
    result = expand(agent, monkeypatch, [selection(original, [1, 10])])
    continuation = result['next_read']
    operation(agent, monkeypatch, 'create_draft', {'instructions': 'Draft.', 'material_ids': [continuation['continuation_id']], 'domain': 'general'})
    assert last_result(agent)['code'] == 'navigation_artifact_not_material'
    operation(agent, monkeypatch, 'read_sources', continuation)
    delivered = last_result(agent)
    assert 'Paragraph 10.' in delivered['text']
    original_artifact = db.session.get(AgentArtifact, original['artifact_id'])
    saved = json.loads(original_artifact.content_json)
    saved['passage_catalogues'] = []
    original_artifact.content_json = json.dumps(saved)
    db.session.commit()
    operation(agent, monkeypatch, 'read_sources', continuation)
    assert last_result(agent)['error']  # Cached responses cannot bypass current proof.


@pytest.mark.parametrize('user_id,permitted', [(1, True), (2, False)])
def test_earlier_original_reads_preserve_existing_visibility_rules(agent, monkeypatch, user_id, permitted):
    _, original = uploaded(agent, monkeypatch, 'Definition.\n\nRequirement.\n\nException.')
    artifact = db.session.get(AgentArtifact, original['artifact_id'])
    step = db.session.get(AgentStep, artifact.step_id)
    fields = {column.name: copy.deepcopy(getattr(agent, column.name)) for column in WorkspaceRun.__table__.columns}
    fields.update(id='wf_' + uuid.uuid4().hex, user_id=user_id, status='completed', active_chat_thread_id=None)
    earlier = WorkspaceRun(**fields)
    step_fields = {column.name: copy.deepcopy(getattr(step, column.name)) for column in AgentStep.__table__.columns}
    step_fields.update(id=str(uuid.uuid4()), run_id=earlier.id)
    prior_step = AgentStep(**step_fields)
    prior_id = str(uuid.uuid4())
    body = json.loads(prior_step.result_json)
    body['artifact_id'] = prior_id
    prior_step.result_json = json.dumps(body)
    prior = AgentArtifact(id=prior_id, run_id=earlier.id, step_id=prior_step.id, kind='source',
                          content_json=artifact.content_json, created_at=artifact.created_at)
    db.session.add_all([earlier, prior_step, prior])
    db.session.commit()
    selected = {**selection(original, [1]), 'artifact_id': prior_id}
    operation(agent, monkeypatch, 'read_sources', arguments([selected]))
    result = last_result(agent)
    if permitted:
        assert not result.get('error'), result
        assert 'Exception.' in result['text']
    else:
        assert result['error']
        assert not AgentArtifact.query.filter_by(run_id=agent.id, kind=source_expansion.KIND).count()


def test_expanded_external_evidence_can_resolve_a_research_question(agent, monkeypatch):
    data = json.loads(agent.data_json)
    data['_research_follow_up'] = True
    agent.data_json = json.dumps(data)
    db.session.commit()
    original = external(agent, monkeypatch, 'Definition.\n\nApproval is required.\n\nPrior approval is an exception.')
    result = expand(agent, monkeypatch, [selection(original, [1])])
    operation(agent, monkeypatch, 'save_research_follow_up', {'action': 'open',
        'question': 'Can prior approval satisfy the requirement?', 'consequence': 'Qualify the recommendation.',
        'source_artifact_id': result['artifact_id'], 'source_id': result['source_id']})
    question = last_result(agent)
    assert not question.get('error'), question.get('message', question)
    operation(agent, monkeypatch, 'save_research_follow_up', {'action': 'resolve',
        'question_id': question['question_id'], 'outcome': 'answered', 'finding': 'Approval is required unless prior approval applies.',
        'evidence_selections': [selection(result, [1, 2])]})
    answered = last_result(agent)
    assert not answered.get('error'), answered
    assert len(answered['question']['evidence_items']) == 2
    assert 'exception' in answered['question']['evidence_items'][-1]['quote']


def test_expanded_docket_passage_counts_as_an_original_filing_read(agent, monkeypatch):
    from backend.domains.legal import research_follow_up as docket
    from tests.test_research_follow_up import JULY_COPY, JULY_TEXT
    original = external(agent, monkeypatch, JULY_TEXT, url=JULY_COPY)
    result = expand(agent, monkeypatch, [selection(original)])
    sources = value(result['research_id'])['sources']
    selected_source = next(s for s in sources if s['id'] == result['source_id'])
    selected_source['passage_artifact_ids'] = [result['artifact_id']]
    reads, stays = docket._read_entries(agent, [selected_source])
    assert reads == {('ded', '1:2024cv00358'): 26}
    assert stays == {('ded', '1:2024cv00358')}


def test_expanded_upload_uses_existing_returned_and_presented_notes_ledger(agent, monkeypatch):
    text = 'Definition.\n\nApproval is required.\n\nPrior approval is an exception.\n\nAppendix.'
    start, end = text.index('Approval'), text.index('Prior approval')
    fid, original = uploaded(agent, monkeypatch, text, start=start, end=end)
    operation(agent, monkeypatch, 'read_documents', {'action': 'start', 'reading_id': None,
        'documents': [{'file_id': fid, 'purpose': 'Assess the approval conditions.', 'coverage': 'selective', 'ranges': []}],
        'purpose': 'Review approval.', 'continuation_id': None})
    assert not last_result(agent).get('error'), last_result(agent)
    result = expand(agent, monkeypatch, [selection(original)])
    ref = result['references'][0]
    key = fid, ref['prepared_artifact_id']
    returned, presented = document_reading.coverage_events(agent)
    expected = {'start': result['start'], 'end': result['end']}
    assert expected in document_reading.merge(returned[key])
    assert expected not in document_reading.merge(presented[key])
    operation(agent, monkeypatch, 'list_documents', {})
    _, presented = document_reading.coverage_events(agent)
    assert expected in document_reading.merge(presented[key])
