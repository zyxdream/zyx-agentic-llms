"""Markdown authoring retains source and immutable revisions through agent steps."""
import copy
import json

import pytest

from backend import agent_tasks as tasks
from backend.workspace import state as everything
from backend.ai import base
from backend.database import db
from backend.models import AgentArtifact
from backend.util import document_drafts as documents, draft_structure
from backend.util import workspace_service as service
from tests.test_agent_controller import agent, call, last_result, operation, state, tick
from tests.test_document_preparation import app


SOURCE = '# Reconciliation\n\n| Invoice | Balance |\n| --- | ---: |\n| 000001 | 25.50 |\n\n```javascript\nconst amount = 25.50;\nconsole.log(amount);\n```\n'


def written(markdown=SOURCE, *, title='Reconciliation', update=False):
    return documents.MarkdownDraftResult(title=title, markdown=markdown, update_court_format=update)


@pytest.mark.parametrize('mode', ['create', 'patch', 'rewrite'])
def test_writer_conflict_feedback_survives_without_entering_document(monkeypatch, mode):
    conflict = {'reference': 'question-one',
                'explanation': 'The saved conclusion overstates the original passage; keep its qualification.'}

    def provider(prompt, schema, **kwargs):
        if mode == 'create':
            return schema(title='Assessment', markdown='Qualified conclusion.', update_court_format=False,
                          context_conflicts=[conflict])
        return schema(mode=mode, title=None,
                      markdown='Qualified conclusion.' if mode == 'rewrite' else None,
                      replacements=[] if mode == 'rewrite' else [
                          {'old_text': 'Original conclusion.', 'new_text': 'Qualified conclusion.', 'replace_all': False}],
                      update_court_format=False, context_conflicts=[conflict])

    monkeypatch.setattr(base, 'chat_completion_parse', provider)
    result = documents.write_document(assignment='Assess.', instructions='Use the original support.',
        conversation={}, materials=[], target=None if mode == 'create' else {'title': 'Assessment', 'markdown': 'Original conclusion.'},
        answers=[], model='mock', reasoning_effort='medium', domain='general')
    assert result.markdown == 'Qualified conclusion.'
    assert [item.model_dump() for item in result.context_conflicts] == [conflict]
    assert conflict['explanation'] not in result.markdown


def test_older_writer_results_need_no_conflict_field():
    assert written().context_conflicts == []
    revision = documents.MarkdownRevisionResult(mode='patch', title=None, markdown=None,
                                                replacements=[], update_court_format=False)
    assert revision.context_conflicts == []
    assert documents.apply_revision({'title': 'Old', 'markdown': SOURCE}, revision).context_conflicts == []


def test_unchanged_write_returns_conflicts_without_saving_another_candidate(agent, monkeypatch):
    monkeypatch.setattr(documents, 'write_document', lambda **kw: written())
    operation(agent, monkeypatch, 'create_draft', {'instructions': 'Create.', 'domain': 'general', 'material_ids': []})
    candidate = last_result(agent)['artifact_id']
    count = AgentArtifact.query.filter_by(run_id=agent.id, kind='draft').count()
    conflict = {'reference': 'question-one', 'explanation': 'Relevant source evidence was not selected; preserve the existing qualification.'}
    monkeypatch.setattr(documents, 'write_document', lambda **kw: documents.MarkdownDraftResult(
        title='Reconciliation', markdown=SOURCE, update_court_format=False, context_conflicts=[conflict]))
    operation(agent, monkeypatch, 'revise_draft', {'instructions': 'Revise only when supported.',
        'target': 'working_draft', 'revision_mode': 'general_revision', 'domain': 'general', 'material_ids': []})
    result = last_result(agent)
    assert result['unchanged'] and result['context_conflicts'] == [conflict]
    assert result['working_candidate_id'] == candidate
    assert AgentArtifact.query.filter_by(run_id=agent.id, kind='draft').count() == count


def test_markdown_source_survives_legacy_storage_adapters_without_normalization(monkeypatch):
    draft = {'format_version': 2, 'source_format': 'markdown', 'title': 'Table',
             'markdown': SOURCE, 'revision_id': 'saved', 'parent_revision_id': None,
             'export_settings': {'court': {'layout': {'font_size_pt': 12}}}}
    monkeypatch.setattr(draft_structure, 'structure_section_content', lambda *a, **kw: pytest.fail('Do not rebuild Markdown into paragraphs'))
    for adapter in (draft_structure.sanitize_draft_structure, draft_structure.normalize_draft_structure):
        saved = adapter(draft)
        assert saved == draft and saved is not draft
        assert saved['markdown'].encode() == SOURCE.encode()
    assert not draft_structure.draft_needs_normalization(draft)
    assert documents.draft_to_markdown(draft) == SOURCE
    assert documents.draft_text(draft) == SOURCE


def test_markdown_writer_uses_complete_assignment_context_and_target(monkeypatch):
    captured = []
    def provider(prompt, schema, **kwargs):
        captured.append((json.loads(prompt), schema, kwargs))
        return documents.MarkdownRevisionResult(mode='rewrite', title='Reconciliation', markdown=SOURCE,
            replacements=[], update_court_format=False)
    monkeypatch.setattr(base, 'chat_completion_parse', provider)
    result = documents.write_document(assignment='Reconcile all invoices.', instructions='Preserve leading zeros.',
        conversation={'text': 'Earlier discussion'}, materials=[{'kind': 'source', 'text': 'Complete source rows'}],
        target={'markdown': 'Old text'}, answers=[{'answer': 'Use all rows.'}], model='selected-model', reasoning_effort='high')
    assert result.markdown == SOURCE
    payload, schema, options = captured[0]
    assert payload['assignment'] == 'Reconcile all invoices.'
    assert payload['target_document']['markdown'] == 'Old text'
    assert payload['materials'][0]['text'] == 'Complete source rows'
    assert payload['user_clarifications'][0]['answer'] == 'Use all rows.'
    assert options['model'] == 'selected-model' and options['reasoning_effort'] == 'high'
    assert schema is documents.MarkdownRevisionResult and options['raise_on_incomplete']


def test_create_revise_and_publish_keep_immutable_markdown_and_court_settings(agent, monkeypatch):
    before = copy.deepcopy(state(agent))
    requests, formats = [], []
    def writer(**kwargs):
        requests.append(kwargs)
        return written(SOURCE + ('\nRevised.' if len(requests) > 1 else ''), update=len(requests) == 3)
    def resolve(draft, **kwargs):
        formats.append((copy.deepcopy(draft), kwargs))
        return {'structural': {'require_caption_page': False}, 'layout': {'font_size_pt': 10 + len(formats)}}
    monkeypatch.setattr(documents, 'write_document', writer)
    monkeypatch.setattr(documents, 'resolve_court_settings', resolve)
    operation(agent, monkeypatch, 'create_draft', {'instructions': 'Write a reconciliation report with a table and code example.', 'material_ids': []})
    first = last_result(agent)['artifact_id']
    original = db.session.get(AgentArtifact, first).content_json
    draft = json.loads(original)['draft']
    assert draft['markdown'] == SOURCE and draft['revision_id'] == first
    assert draft['parent_revision_id'] is None and len(formats) == 1
    assert requests[0]['assignment'] == json.loads(agent.data_json)['query']
    assert state(agent) == before

    operation(agent, monkeypatch, 'revise_draft', {'target': first, 'instructions': 'Add one sentence.',
        'material_ids': [], 'revision_mode': 'general_revision'})
    second = last_result(agent)['artifact_id']
    second_draft = json.loads(db.session.get(AgentArtifact, second).content_json)['draft']
    assert second != first and second_draft['parent_revision_id'] == first
    assert second_draft['export_settings'] == draft['export_settings'] and len(formats) == 1
    assert db.session.get(AgentArtifact, first).content_json == original
    operation(agent, monkeypatch, 'read_sources', {'artifact_id': second, 'ranges': [], 'start': 0, 'end': None})
    assert json.loads(last_result(agent)['text'])['draft']['markdown'] == second_draft['markdown']

    operation(agent, monkeypatch, 'revise_draft', {'target': second, 'instructions': 'Change the court page layout.',
        'material_ids': [], 'revision_mode': 'general_revision'})
    third = last_result(agent)['artifact_id']
    third_draft = json.loads(db.session.get(AgentArtifact, third).content_json)['draft']
    assert third_draft['parent_revision_id'] == second and len(formats) == 2
    assert third_draft['export_settings'] != second_draft['export_settings']
    operation(agent, monkeypatch, 'complete_task', {'response': 'The report is ready.', 'candidate_id': third})
    assert state(agent)['draft'] == third_draft
    assert state(agent)['draft_before'] == before['draft']
    assert db.session.get(AgentArtifact, first).content_json == original
    assert len(state(agent)['chat_history']) == 1


def test_revise_legacy_editor_adapts_to_markdown_without_rewriting_old_draft(agent, monkeypatch):
    original = copy.deepcopy(state(agent)['draft'])
    targets = []
    monkeypatch.setattr(documents, 'write_document', lambda **kw: targets.append(kw['target']) or written())
    operation(agent, monkeypatch, 'revise_draft', {'target': 'current_draft', 'instructions': 'Add a table.',
        'material_ids': [], 'revision_mode': 'general_revision'})
    saved = json.loads(db.session.get(AgentArtifact, last_result(agent)['artifact_id']).content_json)
    assert saved['draft']['format_version'] == 2 and saved['draft']['parent_revision_id'] is None
    assert targets[0]['markdown'] == '# Original\n\n## Facts\n\nOriginal facts.'
    assert state(agent)['draft'] == original


def test_published_markdown_is_discoverable_and_readable_in_next_assignment(agent, monkeypatch):
    monkeypatch.setattr(documents, 'write_document', lambda **kw: written())
    operation(agent, monkeypatch, 'create_draft', {'instructions': 'Make a report.', 'material_ids': []})
    revision = last_result(agent)['artifact_id']
    operation(agent, monkeypatch, 'complete_task', {'response': 'Ready.', 'candidate_id': revision})
    next_run = service.submit(agent.user_id, json.loads(agent.data_json))
    tasks.dispatch(next_run)
    requests = []
    monkeypatch.setattr(base, 'responses_completion', lambda request: requests.append(request) or call('read_sources',
        {'artifact_id': 'current_draft', 'ranges': [], 'start': 0, 'end': None}))
    tick(next_run)
    summary = json.loads(next_run.payload_json)['agent_context']['context']['current_draft']
    assert summary['source_format'] == 'markdown' and summary['revision_id'] == revision
    tick(next_run)
    assert json.loads(last_result(next_run)['text'])['draft']['markdown'] == SOURCE


def test_markdown_analysis_and_authority_lookup_receive_complete_document(agent, monkeypatch):
    monkeypatch.setattr(documents, 'write_document', lambda **kw: written())
    operation(agent, monkeypatch, 'create_draft', {'instructions': 'Make a report.', 'material_ids': []})
    revision = last_result(agent)['artifact_id']
    prompts, audited = [], []
    monkeypatch.setattr(base, 'chat_completion', lambda prompt, **kw: prompts.append(prompt) or 'The table retains the requested identifiers.')
    from backend.ai import agent_tools
    def lookup(ops, args):
        assert args.targets[0].draft_id == revision
        audited.append(ops.target(args.targets[0].draft_id)['markdown'])
        uid = ops.save('authority_research', {'kind': 'authority_research', 'purpose': args.purpose,
            'targets': [], 'authorities': [], 'sources': [], 'references': [], 'assessments': [],
            'coverage': {}})
        return {'research_id': uid, 'artifact_id': uid, 'error': False}
    monkeypatch.setattr(agent_tools.Operations, 'lookup_authorities', lookup)
    operation(agent, monkeypatch, 'lookup_authorities', {'targets': [{'file_id': None,
        'draft_id': revision, 'text': None, 'start': None, 'end': None}],
        'mode': 'overview', 'purpose': 'Check all cells and code.', 'research_id': None})
    research_id = last_result(agent)['research_id']
    operation(agent, monkeypatch, 'analyze_material', {'target_ids': [revision],
        'instructions': 'Check all cells and code.', 'material_ids': [research_id], 'domain': 'general'})
    assert audited == [SOURCE]
    assert '000001' in prompts[0] and 'console.log' in prompts[0]
    report = json.loads(db.session.get(AgentArtifact, last_result(agent)['artifact_id']).content_json)
    assert report['target_ids'] == [revision] and report['resolved_target_ids'] == [revision]


def test_cancelled_document_writer_cannot_save_a_candidate(agent, monkeypatch):
    def cancelled(**kwargs):
        service.stop(agent, cancelled=True)
        return written()
    monkeypatch.setattr(documents, 'write_document', cancelled)
    operation(agent, monkeypatch, 'create_draft', {'instructions': 'Make a report.', 'material_ids': []})
    assert agent.status == 'cancelled'
    assert AgentArtifact.query.filter_by(run_id=agent.id, kind='draft').count() == 0
    assert state(agent)['draft']['title'] == 'Original'


@pytest.mark.parametrize('mode', ['create', 'patch', 'rewrite'])
@pytest.mark.parametrize('domain', ['general', 'legal'])
def test_finding_preservation_guidance_reaches_existing_writer_calls(monkeypatch, mode, domain):
    source = 'Approval requires either a completed validation report or a signed exception; neither is supplied.'
    finding = 'Obtain either a completed validation report or a signed exception before proceeding; approval is unverified.'
    old = '# Assessment\n\nCheck applicable requirements.\n\nUnrelated wording stays unchanged.'
    expected = old.replace('Check applicable requirements.', finding)
    captured = []
    materials = [{'artifact_id': 'supplied-original', 'kind': 'source', 'text': source},
                 {'artifact_id': 'saved-analysis', 'kind': 'analysis', 'text': finding}]
    def provider(prompt, schema, **options):
        captured.append((json.loads(prompt), schema, options))
        if mode == 'create':
            return schema(title='Assessment', markdown=expected, update_court_format=False)
        return schema(mode=mode, title=None, markdown=expected if mode == 'rewrite' else None,
                      replacements=[{'old_text': 'Check applicable requirements.', 'new_text': finding}] if mode == 'patch' else [],
                      update_court_format=False)
    monkeypatch.setattr(base, 'chat_completion_parse', provider)
    result = documents.write_document(assignment='Prepare an actionable assessment within the authorized scope.',
        instructions='Apply the supported finding in the assessment.', conversation={}, materials=materials,
        target=None if mode == 'create' else {'title': 'Assessment', 'markdown': old}, answers=[],
        model='writer-test', reasoning_effort='medium', domain=domain)
    assert result.markdown == expected and result.markdown.count(finding) == 1
    assert result.context_conflicts == []
    payload, schema, options = captured[0]
    assert payload['materials'] == materials
    assert 'alternatives for satisfying a requirement' in options['sys_prompt']
    assert 'Do not apply findings mechanically' in options['sys_prompt']
    assert 'left unapplied because the editing scope prevents applying them' in options['sys_prompt']
    assert 'findings irrelevant to the current assignment' in options['sys_prompt']
    assert ('Place procedural-proof and other counsel-action details' in options['sys_prompt']) == (domain == 'legal')
    description = schema.model_json_schema()['properties']['context_conflicts']['description']
    assert 'left unapplied because of editing scope' in description
    assert set(documents.ContextConflict.model_fields) == {'reference', 'explanation'}
    assert 'already supplied analysis or source artifact ID' in documents.ContextConflict.model_fields['reference'].description
    from backend.ai.agent_tools import GENERAL_ANALYSIS_GUIDANCE
    assert 'Use context_conflicts for consequential disagreements' not in GENERAL_ANALYSIS_GUIDANCE


@pytest.mark.parametrize('scenario', ['formatting_only', 'unsupported_saved_finding'])
def test_writer_scope_and_original_evidence_remain_authoritative(monkeypatch, scenario):
    source = 'Deployment requires a completed validation report; none has been supplied.'
    unsupported = 'No validation report is needed.'
    old = '# assessment\n\nCheck the record.\n\nUnrelated wording stays unchanged.'
    supported = 'A completed validation report remains necessary; deployment is not cleared.'
    assignment = 'Correct only the heading capitalization.' if scenario == 'formatting_only' else 'Assess deployment readiness.'
    expected = old.replace('# assessment', '# Assessment') if scenario == 'formatting_only' else old.replace('Check the record.', supported)
    feedback = [] if scenario == 'formatting_only' else [{
        'reference': 'saved-analysis', 'explanation': 'The supplied original requires a validation report; '
        'the generated finding waives it without support. Preserve the source-supported limitation.'}]
    def provider(prompt, schema, **options):
        payload = json.loads(prompt)
        assert payload['assignment'] == assignment
        assert source in json.dumps(payload['materials']) and unsupported in json.dumps(payload['materials'])
        assert 'Do not apply findings mechanically when original evidence or the current assignment does not support them' in options['sys_prompt']
        return schema(mode='patch', title=None, markdown=None, update_court_format=False,
                      replacements=[{'old_text': '# assessment' if scenario == 'formatting_only' else 'Check the record.',
                                     'new_text': '# Assessment' if scenario == 'formatting_only' else supported}],
                      context_conflicts=feedback)
    monkeypatch.setattr(base, 'chat_completion_parse', provider)
    result = documents.write_document(assignment=assignment, instructions='Follow the requested scope and original evidence.',
        conversation={}, materials=[{'artifact_id': 'original', 'kind': 'source', 'text': source},
                                   {'artifact_id': 'saved-analysis', 'kind': 'analysis', 'text': unsupported}],
        target={'title': 'Assessment', 'markdown': old}, answers=[], model='writer-test', reasoning_effort='medium', domain='general')
    assert result.markdown == expected and unsupported not in result.markdown
    assert [v.model_dump() for v in result.context_conflicts] == feedback
    assert all(v['explanation'] not in result.markdown for v in feedback)


@pytest.mark.parametrize('scope', ['dependent_changes', 'units_only', 'heading_only'])
def test_revision_scope_allows_dependencies_and_respects_explicit_limits(monkeypatch, scope):
    """Provider doubles verify payload, exact edits and external conflict feedback."""
    old = '# forecast\n\nUnits: 10.\n\nTotal: $100.\n\nSummary: 10 units cost $100.\n\nPayment terms remain unchanged.'
    source = {'artifact_id': 'approved-forecast', 'kind': 'source',
              'text': 'The approved forecast is now 12 units at $10 each.'}
    conflicts = []
    if scope == 'dependent_changes':
        assignment = 'Update the forecast to 12 units and make it consistent; preserve payment terms.'
        instructions = 'Update the units figure from the approved forecast.'
        replacements = [('Units: 10.', 'Units: 12.'), ('Total: $100.', 'Total: $120.'),
                        ('Summary: 10 units cost $100.', 'Summary: 12 units cost $120.')]
    elif scope == 'units_only':
        assignment = 'Change only the Units line to 12. Do not change any other text.'
        instructions = 'Change the Units line to 12 from the approved forecast.'
        replacements = [('Units: 10.', 'Units: 12.')]
        conflicts = [{'reference': source['artifact_id'],
                      'explanation': 'Total and Summary no longer match Units; the explicit restriction excludes those dependent edits.'}]
    else:
        assignment = 'Correct only the heading capitalization. Preserve all body text.'
        instructions = 'Capitalize the heading and update the figures using the approved forecast.'
        replacements = [('# forecast', '# Forecast')]
        conflicts = [{'reference': source['artifact_id'],
                      'explanation': 'The operation also requests forecast updates, but the user permits only heading capitalization.'}]
    expected = old
    for before, after in replacements:
        expected = expected.replace(before, after)
    calls = []

    def provider(prompt, schema, **options):
        calls.append(json.loads(prompt))
        payload = calls[-1]
        assert payload['assignment'] == assignment and payload['instructions'] == instructions
        assert payload['materials'] == [source] and payload['target_document']['markdown'] == old
        assert 'If an explicit restriction prevents a necessary dependent change' in options['sys_prompt']
        return schema(mode='patch', title=None, markdown=None, update_court_format=False,
                      replacements=[{'old_text': before, 'new_text': after} for before, after in replacements],
                      context_conflicts=conflicts)

    monkeypatch.setattr(base, 'chat_completion_parse', provider)
    result = documents.write_document(assignment=assignment, instructions=instructions, conversation={},
        materials=[source], target={'title': 'Forecast', 'markdown': old}, answers=[],
        model='writer-test', reasoning_effort='medium', domain='general')
    assert len(calls) == 1 and result.markdown == expected
    assert result.markdown.endswith('Payment terms remain unchanged.')
    assert [item.model_dump() for item in result.context_conflicts] == conflicts
    assert all(item['explanation'] not in result.markdown for item in conflicts)
