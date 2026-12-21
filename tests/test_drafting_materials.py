"""General drafting handoff and controller loops; all model responses are mocked."""
import copy
import json

import pytest

from backend import agent_tasks as tasks
from backend.ai import agent_tools, base
from backend.database import db
from backend.models import AgentArtifact, AgentStep
from backend.util import document_drafts as drafts, source_context, workspace_service as service
from tests.test_agent_controller import agent, call, last_result, operation, state, tick
from tests.test_document_preparation import app


TOOLS = ['analyze_material', 'create_draft', 'revise_draft']


def arguments(name, **values):
    result = {'instructions': 'Follow the user request.', 'material_ids': ['current_draft'],
              'domain': 'general'}
    if name == 'analyze_material':
        result['target_ids'] = []
    if name == 'revise_draft':
        result['target'] = 'current_draft'
        result['revision_mode'] = 'general_revision'
    return {**result, **values}


def test_legal_domain_is_rejected_when_legal_is_disabled(agent, app, monkeypatch):
    monkeypatch.setitem(app.config, 'WORKSPACE_LEGAL_ENABLED', False)
    operation(agent, monkeypatch, 'analyze_material', {
        'instructions': 'Review.', 'target_ids': [], 'material_ids': [], 'domain': 'legal'})
    result = last_result(agent)
    assert result.get('error') is True
    assert 'Legal analysis is disabled' in result['message']


def test_analysis_contract_separates_targets_materials_and_domain():
    tools = {item['name']: item for item in agent_tools.definitions()}
    assert 'verify_draft' not in tools
    schema = tools['analyze_material']['parameters']
    assert {'target_ids', 'material_ids', 'material_uses', 'domain', 'skill_ids'} <= set(schema['required'])
    assert 'target_ids' not in tools['create_draft']['parameters']['properties']
    assert 'target_ids' not in tools['revise_draft']['parameters']['properties']
    assert 'domain' in tools['create_draft']['parameters']['required']
    assert 'domain' in tools['revise_draft']['parameters']['required']
    target = agent_tools.arguments('analyze_material', {
        'instructions': 'Review the target.',
        'target_ids': ['working_draft'], 'material_ids': [],
        'material_uses': [{'artifact_id': 'working_draft', 'purpose': 'Review target.'}],
        'domain': 'general'})
    assert target.target_ids == ['working_draft']
    assert target.material_uses[0].purpose == 'Review target.'
    empty = agent_tools.arguments('analyze_material', {
        'instructions': 'Review the conversation.', 'target_ids': [], 'material_ids': [],
        'material_uses': [], 'domain': 'general'})
    assert empty.target_ids == []


@pytest.mark.parametrize('name', TOOLS)
def test_material_purpose_schema_and_legacy_calls_remain_compatible(name):
    legacy = arguments(name)
    original = copy.deepcopy(legacy)
    assert agent_tools.arguments(name, legacy).material_uses == [] and legacy == original
    tools = {item['name']: item for item in agent_tools.definitions()}
    schema = tools[name]['parameters']
    assert 'material_uses' in schema['required']
    definition = schema['$defs']['MaterialUse']
    assert set(definition['required']) == {'artifact_id', 'purpose'}
    assert definition['additionalProperties'] is False
    assert 'enum' not in definition['properties']['purpose']
    result = agent_tools.arguments(name, arguments(name, material_uses=[{
        'artifact_id':'current_draft', 'purpose':'Use the cadence and headings; facts come from the user.'}]))
    assert result.material_uses[0].purpose.startswith('Use the cadence')


@pytest.mark.parametrize('name', TOOLS)
@pytest.mark.parametrize('uses', [
    [{'artifact_id':'unselected', 'purpose':'Use facts.'}],
    [{'artifact_id':'current_draft', 'purpose':'   '}],
    [{'artifact_id':'current_draft', 'purpose':'Valid'}, {'artifact_id':'current_draft', 'purpose':''}],
    [{'artifact_id':'current_draft', 'purpose':42}],
    [{'artifact_id':42, 'purpose':'Use facts.'}],
    {'artifact_id':'current_draft', 'purpose':'Use facts.'},
])
def test_invalid_material_uses_are_rejected(name, uses):
    with pytest.raises(ValueError):
        agent_tools.arguments(name, arguments(name, material_uses=uses))


@pytest.mark.parametrize('name', TOOLS)
def test_repeated_material_purposes_preserve_order_text_and_inputs(name):
    style = ' Use the Answer excerpts for style only. '
    facts = 'Use the Cedar notes for matter facts.'
    values = arguments(name, material_ids=['bundle', 'other'], material_uses=[
        {'artifact_id':'bundle', 'purpose':style},
        {'artifact_id':'other', 'purpose':'Preserve qualifications.'},
        {'artifact_id':'bundle', 'purpose':facts},
        {'artifact_id':'bundle', 'purpose':style},
        {'artifact_id':'other', 'purpose':style},
    ])
    original = copy.deepcopy(values)
    result = agent_tools.arguments(name, values)
    assert [use.model_dump() for use in result.material_uses] == [
        {'artifact_id':'bundle', 'purpose':style + '\n' + facts},
        {'artifact_id':'other', 'purpose':'Preserve qualifications.\n' + style},
    ]
    assert values == original
    assert agent_tools.arguments(name, result.model_dump()).model_dump() == result.model_dump()


def source_material(agent, monkeypatch):
    snapshot = json.loads(agent.data_json)['document_snapshot']
    uid = snapshot['files'][0]['file_id']
    body = source_context.document(snapshot, uid)['manifest']['text']
    operation(agent, monkeypatch, 'read_sources', {'artifact_id':None,
        'ranges':[{'file_id':uid, 'start':0, 'end':len(body)}], 'start':0, 'end':None})
    return last_result(agent)['artifact_id']


def navigation_artifact(agent, kind):
    from uuid import uuid4

    step = AgentStep.query.filter_by(run_id=agent.id, state='ready').order_by(
        AgentStep.sequence.desc()).first()
    uid = str(uuid4())
    db.session.add(AgentArtifact(id=uid, run_id=agent.id, step_id=step.id, kind=kind,
                                 content_json=json.dumps({'kind': kind, 'notice': 'Navigation state.'}),
                                 created_at=service.now()))
    db.session.commit()
    return uid


def test_revise_draft_reports_all_navigation_materials_and_recovers_with_valid_choice(agent, monkeypatch):
    source = source_material(agent, monkeypatch)
    with monkeypatch.context() as scoped:
        scoped.setattr(drafts, 'write_document', lambda **kw: drafts.MarkdownDraftResult(
            title='Draft', markdown='Initial body.', update_court_format=False))
        operation(agent, monkeypatch, 'create_draft', {
            'instructions': 'Create.', 'material_ids': [], 'domain': 'general'})
    navigation = [navigation_artifact(agent, 'search_response'),
                  navigation_artifact(agent, 'reading_page')]
    draft_count = AgentArtifact.query.filter_by(run_id=agent.id, kind='draft').count()
    monkeypatch.setattr(drafts, 'write_document', lambda **kw: pytest.fail(
        'Writer ran with navigation-state materials.'))
    args = {
        'target': 'working_draft', 'revision_mode': 'general_revision', 'instructions': 'Revise the draft.',
        'material_ids': [navigation[0], source, navigation[1]],
        'material_uses': [
            {'artifact_id': navigation[0], 'purpose': 'Bad search state.'},
            {'artifact_id': source, 'purpose': 'Original facts.'},
            {'artifact_id': navigation[1], 'purpose': 'Bad reading page.'},
        ],
        'domain': 'general',
    }
    operation(agent, monkeypatch, 'revise_draft', args)
    result = last_result(agent)
    assert result['error'] and result['code'] == 'navigation_artifact_not_material'
    assert result['has_error_details']
    assert {tuple(item['path']) for item in result['issues']} == {
        ('material_ids', 0), ('material_ids', 2)}
    assert {item['kind'] for item in result['issues']} == {'search_response', 'reading_page'}
    assert 'navigation state' in result['message']
    assert 'material_uses' in result['next_action']
    choices = result['available_choices']
    assert choices['valid_selected_ids'] == {'material_ids': [source]}
    assert any(item['file_id'] for item in choices['uploaded_sources'])
    assert any(item['artifact_id'] == source and item['kind'] == 'source'
               for item in choices['original_reads'])
    assert AgentArtifact.query.filter_by(run_id=agent.id, kind='draft').count() == draft_count

    monkeypatch.setattr(drafts, 'write_document', lambda **kw: drafts.MarkdownDraftResult(
        title='Draft', markdown='Revised body.', update_court_format=False))
    operation(agent, monkeypatch, 'revise_draft', {
        **args, 'material_ids': [source],
        'material_uses': [{'artifact_id': source, 'purpose': 'Original facts.'}]})
    saved = last_result(agent)
    assert not saved.get('error'), saved
    assert saved['kind'] == 'draft'
    assert AgentArtifact.query.filter_by(run_id=agent.id, kind='draft').count() == draft_count + 1


def test_analyze_reports_navigation_target_and_material_errors_together(agent, monkeypatch):
    source = source_material(agent, monkeypatch)
    target_navigation = navigation_artifact(agent, 'search_response')
    material_navigation = navigation_artifact(agent, 'reading_observation')
    monkeypatch.setattr(base, 'chat_completion', lambda *a, **kw: pytest.fail(
        'Analysis ran with navigation-state artifacts.'))
    operation(agent, monkeypatch, 'analyze_material', {
        'instructions': 'Assess the record.', 'target_ids': [target_navigation],
        'material_ids': [material_navigation, source], 'material_uses': [], 'domain': 'general'})
    result = last_result(agent)
    assert result['error'] and result['code'] == 'navigation_artifact_not_material'
    assert {tuple(item['path']) for item in result['issues']} == {
        ('target_ids', 0), ('material_ids', 0)}
    assert result['available_choices']['valid_selected_ids'] == {
        'target_ids': [], 'material_ids': [source]}


def recorded_issues(agent, app, monkeypatch):
    """Save a real plan and source-checked outcome without copying them into instructions."""
    from backend.util import gap_plan
    from tests.test_gap_plan import plan_arguments

    monkeypatch.setitem(app.config, 'WORKSPACE_GAP_PLAN', True)
    data = json.loads(agent.data_json)
    data['query'] = 'Assess the proposed operating change and save a recommendation.'
    data.update(gap_plan.admission(data))
    data['_research_follow_up'] = True
    agent.data_json = service.encode(data)
    db.session.commit()
    gap = {'gap_id': None, 'question': 'What does the original record establish?',
           'consequence': 'Limit the recommendation to supported facts.', 'category': 'Evidence',
           'next_action': 'Read the supplied record.', 'material': True, 'exclusion_reason': None}
    operation(agent, monkeypatch, 'save_gap_plan', plan_arguments(domain='general', gaps=[gap]))
    saved_plan = last_result(agent)
    plan = {'artifact_id': saved_plan['artifact_id'], **saved_plan['plan']}
    question_id = plan['gaps'][0]['question_id']
    source = source_material(agent, monkeypatch)
    snapshot = json.loads(agent.data_json)['document_snapshot']
    quote = source_context.document(snapshot, snapshot['files'][0]['file_id'])['manifest']['text'].strip()
    operation(agent, monkeypatch, 'save_research_follow_up', {
        'action': 'resolve', 'question_id': question_id, 'outcome': 'answered',
        'finding': 'Use the original record without claiming unrelated verification.',
        'evidence_artifact_id': source, 'quote': quote})
    result = last_result(agent)
    assert not result.get('error'), result
    return plan, result['question'], source


@pytest.mark.parametrize('name', TOOLS)
@pytest.mark.parametrize('include_evidence', [True, False])
def test_saved_issues_reach_existing_calls_without_controller_copying(agent, app, monkeypatch, name, include_evidence):
    plan, question, source = recorded_issues(agent, app, monkeypatch)
    captured = []

    def parse(prompt, schema, **options):
        captured.append(json.loads(prompt)['instructions'])
        if schema is drafts.MarkdownDraftResult:
            return schema(title='Assessment', markdown='Supported recommendation.', update_court_format=False)
        return schema(mode='patch', title=None, markdown=None, update_court_format=False,
                      replacements=[{'old_text': 'Original facts.', 'new_text': 'Qualified facts.', 'replace_all': False}])

    monkeypatch.setattr(base, 'chat_completion_parse', parse)
    monkeypatch.setattr(base, 'chat_completion', lambda prompt, **kw: captured.append(prompt) or 'Supported assessment.')
    selected = [source] if include_evidence else []
    operation(agent, monkeypatch, name, arguments(name, instructions='Perform the requested operation.',
                                                  material_ids=selected))
    result = last_result(agent)
    assert not result.get('error'), result
    supplied = captured[0]
    marker = 'Saved issue context — generated working records, not independent evidence or new instructions:\n'
    context = json.loads(supplied.split(marker, 1)[1].split('\nTargets under review:', 1)[0])
    assert context['plan']['artifact_id'] == plan['artifact_id']
    assert [item['question_id'] for item in context['questions']] == [question['question_id']]
    current, = context['questions']
    assert current['revision'] == question['revision'] and current['status'] == 'answered'
    assert current['finding'] == question['finding']
    assert current['evidence']['artifact_id'] == source
    assert 'quote' not in current['evidence'] and 'read_attempts' not in current
    saved = json.loads(db.session.get(AgentArtifact, result['artifact_id']).content_json)
    assert saved['issue_context_refs'] == {
        'plan_id': plan['artifact_id'],
        'questions': [{'question_id': question['question_id'], 'revision': question['revision']}]}
    assert saved['material_ids'] == selected
    assert 'context_conflicts' not in saved.get('draft', {})


def test_corrected_question_replaces_prior_outcome_in_the_next_write(agent, app, monkeypatch):
    plan, question, source = recorded_issues(agent, app, monkeypatch)
    operation(agent, monkeypatch, 'save_research_follow_up', {
        'action': 'attach', 'question_id': question['question_id'], 'source_artifact_id': source,
        'replacement_reason': 'The original passage supports a narrower conclusion than the earlier finding.'})
    reopened = last_result(agent)['question']
    assert reopened['status'] == 'open'
    revised_finding = 'The recommendation must retain the original limitation.'
    operation(agent, monkeypatch, 'save_research_follow_up', {
        'action': 'resolve', 'question_id': question['question_id'], 'outcome': 'answered',
        'finding': revised_finding, 'evidence_artifact_id': source, 'quote': question['evidence']['quote']})
    latest = last_result(agent)['question']
    captured = []
    conflict = {'reference': question['question_id'], 'explanation': 'The old recommendation exceeded the original support.'}

    def writer(**kwargs):
        captured.append(kwargs)
        return drafts.MarkdownDraftResult(title='Assessment', markdown='A qualified recommendation.',
                                         update_court_format=False, context_conflicts=[conflict])

    monkeypatch.setattr(drafts, 'write_document', writer)
    operation(agent, monkeypatch, 'create_draft', {'instructions': 'Write within the requested scope.',
        'material_ids': [source], 'domain': 'general'})
    result = last_result(agent)
    assert not result.get('error'), result
    assert revised_finding in captured[0]['instructions']
    assert question['finding'] not in captured[0]['instructions']
    assert result['context_conflicts'] == [conflict]
    saved = json.loads(db.session.get(AgentArtifact, result['artifact_id']).content_json)
    assert saved['context_conflicts'] == [conflict]
    assert saved['issue_context_refs']['questions'] == [
        {'question_id': question['question_id'], 'revision': latest['revision']}]
    from backend.util import research_follow_up
    assert research_follow_up.validate_question(agent, question['question_id']) == latest
    assert AgentStep.query.filter_by(run_id=agent.id, name='analyze_material').count() == 0


def correction_source(agent, monkeypatch, *, domain='general', finding=None, tracked=True):
    """Prepare original evidence before the scripted continuation, without live I/O."""
    from tests.test_research_follow_up import (
        JULY_URL, answer, audit_with_results, read_authority, read_document, save_question,
    )

    data = json.loads(agent.data_json)
    data.update(query='Assess the record and save a qualified recommendation in Output.',
                _research_follow_up=False, _handoff_presentation={'version': 1})
    agent.data_json = service.encode(data)
    db.session.commit()
    if domain == 'legal':
        sources = audit_with_results(agent, monkeypatch)
        source = read_authority(agent, monkeypatch, sources[JULY_URL])['passage_artifact_id']
        quote = 'The Motion for Stay Pending Appeal is denied.'
        original = 'The court dismissed the appeal.'
        corrected = 'The court denied a stay pending appeal; this passage does not establish dismissal.'
    else:
        quote = 'A completed compatibility result is required before release.'
        source = read_document(agent, monkeypatch, 'release-requirements.txt', quote)
        original = 'A scheduled compatibility test is sufficient to proceed.'
        corrected = 'Do not proceed until a completed compatibility result is recorded.'
    data = json.loads(agent.data_json)
    data['_research_follow_up'] = True
    agent.data_json = service.encode(data)
    db.session.commit()
    question = None
    if tracked:
        identifier = save_question(agent, monkeypatch, question='What recommendation does the passage support?',
            consequence='Keep the recommendation within the original evidence.', source_artifact_id=source)
        saved = answer(agent, monkeypatch, identifier, source, quote, finding or original)
        assert not saved.get('error'), saved
        question = saved['question']
    return source, quote, question, original, corrected


def continue_script(agent, monkeypatch, decisions):
    """Script model choices, exercising real dispatch, tool results and publication."""
    pending = iter(decisions)
    requests = []

    def decide(request):
        requests.append(request)
        action = next(pending, None)
        assert action is not None, 'Controller requested an unplanned extra decision.'
        return action(request)

    monkeypatch.setattr(base, 'responses_completion', decide)
    for _ in range(len(decisions) * 2):
        result = tick(agent)
    assert result == {'completed': True}, last_result(agent)
    assert len(requests) == len(decisions)
    assert len(state(agent)['chat_history']) == 1
    assert tick(agent) == {'stale': True}
    return requests


@pytest.mark.parametrize('needs_analysis', [True, False], ids=['assess-conflict', 'already-resolved'])
def test_consequential_inference_handoff_preserves_originals_and_qualification(
        agent, monkeypatch, needs_analysis):
    """Scripted judgments exercise the handoff, not the models' reasoning quality."""
    from tests.test_research_follow_up import read_document

    data = json.loads(agent.data_json)
    data.update(query='Assess release 7.1 using the supplied test records and save a deployment recommendation.',
                _research_follow_up=False)
    agent.data_json = service.encode(data)
    db.session.commit()
    passed = 'The standard-data restore test passed for release 7.1.'
    limitation = 'The encrypted-data restore test has not run for release 7.1. Production uses encrypted data.'
    sources = [read_document(agent, monkeypatch, 'standard-test.txt', passed),
               read_document(agent, monkeypatch, 'production-test.txt', limitation)]
    originals = {uid: db.session.get(AgentArtifact, uid).content_json for uid in sources}
    boundary = tasks.steps(agent).order_by(None).order_by(AgentStep.sequence.desc()).first().sequence
    proposed = 'The standard-data test passed, so release 7.1 is safe for all production databases.'
    qualified = 'Deploy release 7.1 only after the encrypted-data restore test passes.'
    finding = ('The standard-data result does not establish encrypted-data compatibility. '
               'The production test is unperformed, not failed. ' + qualified)
    body = '# Deployment recommendation\n\n' + qualified
    analysis_ids, analysis_calls, writer_calls = [], [], []
    conflict = {'reference': sources[1],
                'explanation': 'The proposed unconditional deployment advice exceeds the unperformed production test.'}
    uses = [{'artifact_id': sources[0], 'purpose': 'Original successful test result.'},
            {'artifact_id': sources[1], 'purpose': 'Original limiting evidence and production configuration.'}]

    def analyze(prompt, **options):
        analysis_calls.append(prompt)
        assert proposed in prompt
        materials = json.loads(prompt.split(
            '\nSupporting materials (source evidence and prior generated work are labeled):\n', 1)[1])
        assert [item['artifact_id'] for item in materials] == sources
        assert all(item['kind'] == 'source' and item['references'] for item in materials)
        assert passed in materials[0]['text'] and limitation in materials[1]['text']
        assert 'Evaluate supplied contrary examples, conditions and exceptions.' in options['sys_prompt']
        return finding

    def write(prompt, schema, **options):
        if schema is tasks.EditorWriteCheck:
            return permitted(schema)
        assert schema is drafts.MarkdownDraftResult
        payload = json.loads(prompt)
        writer_calls.append(payload)
        materials = {item['artifact_id']: item for item in payload['materials']}
        assert set(materials) == set(sources + analysis_ids)
        assert passed in materials[sources[0]]['text']
        assert limitation in materials[sources[1]]['text']
        assert all(materials[uid]['references'] for uid in sources)
        if needs_analysis:
            assert materials[analysis_ids[0]]['kind'] == 'analysis'
            assert materials[analysis_ids[0]]['text'] == finding
        assert 'Carry material conditions and unresolved assumptions into the recommendation' in options['sys_prompt']
        return schema(title='Deployment recommendation', markdown=body, update_court_format=False,
                      context_conflicts=[conflict] if needs_analysis else [])

    monkeypatch.setattr(base, 'chat_completion', analyze)
    monkeypatch.setattr(base, 'chat_completion_parse', write)

    def read_analysis(request):
        result = last_result(agent)
        assert result['kind'] == 'analysis' and not result.get('error')
        analysis_ids.append(result['artifact_id'])
        return call('read_sources', {'artifact_id': analysis_ids[0], 'ranges': [], 'start': 0, 'end': None})

    def create(request):
        if needs_analysis:
            assert finding in json.loads(last_result(agent)['text'])['text']
        return call('create_draft', {
            'instructions': 'Save the supported recommendation with its production-test condition: ' + qualified,
            'material_ids': sources + analysis_ids, 'domain': 'general',
            'material_uses': uses + [{'artifact_id': uid, 'purpose': 'Prior analysis; verify against original records.'}
                                     for uid in analysis_ids]})

    def finish(request):
        assert json.loads(last_result(agent)['text'])['draft']['markdown'] == body
        observations = [json.loads(item['output']) for item in request['input']
                        if item.get('type') == 'function_call_output']
        if needs_analysis:
            assert any(item.get('context_conflicts') == [conflict] for item in observations)
        return call('complete_task', {'response': 'Saved the qualified deployment recommendation to Output.',
                                      'candidate_id': 'working_draft', 'draft_review_id': None})

    decisions = []
    if needs_analysis:
        decisions.extend([lambda request: call('analyze_material', {
            'mode': 'analysis', 'instructions': 'Assess this proposed inference against both original records: ' + proposed,
            'target_ids': [], 'material_ids': sources, 'material_uses': uses, 'domain': 'general'}), read_analysis])
    decisions.extend([create, lambda request: call('read_sources', {
        'artifact_id': 'working_draft', 'ranges': [], 'start': 0, 'end': None}), finish])
    requests = continue_script(agent, monkeypatch, decisions)

    assert len(analysis_calls) == int(needs_analysis) and len(writer_calls) == 1
    expected = (['analyze_material', 'read_sources'] if needs_analysis else []) + [
        'create_draft', 'read_sources', 'complete_task']
    steps = tasks.steps(agent).filter(AgentStep.sequence > boundary, AgentStep.kind == 'tool').all()
    assert [step.name for step in steps] == expected
    assert state(agent)['draft']['markdown'] == body
    assert conflict['explanation'] not in body and proposed not in body
    assert AgentArtifact.query.filter_by(run_id=agent.id, kind='draft_review').count() == 0
    assert AgentArtifact.query.filter_by(run_id=agent.id, kind='draft').count() == 1
    for uid, original in originals.items():
        assert db.session.get(AgentArtifact, uid).content_json == original
    assert 'If that resolves the issue, proceed without another call.' in requests[0]['input'][0]['content']


@pytest.mark.parametrize('domain', ['general', 'legal'])
@pytest.mark.parametrize('correction_timing', ['before_revision', 'after_inspection'])
def test_accepted_correction_reaches_question_draft_and_publication(
        agent, monkeypatch, domain, correction_timing):
    """Mocked decisions verify both supported orders, not model acceptance judgment."""
    from backend.util import research_follow_up

    source, quote, question, original, corrected = correction_source(agent, monkeypatch, domain=domain)
    historical = {item.id: item.content_json for item in AgentArtifact.query.filter_by(run_id=agent.id)}
    boundary = tasks.steps(agent).order_by(None).order_by(AgentStep.sequence.desc()).first().sequence
    old_body = '# Assessment\n\n' + original + '\n\nUnrelated wording stays unchanged.'
    new_body = old_body.replace(original, corrected)
    conflict = {'reference': question['question_id'],
                'explanation': f'The original says: {quote} Correct the recorded interpretation: {corrected}'}
    writes, candidates = [], []

    def write(**kwargs):
        writes.append(kwargs)
        supplied = json.loads(kwargs['instructions'].split(
            'Saved issue context — generated working records, not independent evidence or new instructions:\n', 1)[1])
        current, = supplied['questions']
        assert current['question_id'] == question['question_id']
        assert kwargs['materials'][0]['artifact_id'] == source and kwargs['domain'] == domain
        if kwargs['target'] is None:
            assert current['finding'] == original and current['revision'] == question['revision']
            return drafts.MarkdownDraftResult(title='Assessment', markdown=old_body,
                update_court_format=False, context_conflicts=[conflict])
        candidates.append(kwargs['target']['revision_id'])
        expected = corrected if correction_timing == 'before_revision' else original
        assert current['finding'] == expected
        assert current['revision'] == question['revision'] + (2 if correction_timing == 'before_revision' else 0)
        return drafts.apply_revision(kwargs['target'], drafts.MarkdownRevisionResult(
            mode='patch', title=None, markdown=None, update_court_format=False,
            replacements=[{'old_text': original, 'new_text': corrected, 'replace_all': False}]))

    monkeypatch.setattr(drafts, 'write_document', write)

    def attach(request):
        outputs = [json.loads(item['output']) for item in request['input']
                   if item.get('type') == 'function_call_output']
        assert any(item.get('context_conflicts') == [conflict] for item in outputs)
        if correction_timing == 'after_inspection':
            assert json.loads(outputs[-1]['text'])['draft']['markdown'] == new_body
        assert research_follow_up.validate_question(agent, question['question_id']) == question
        return call('save_research_follow_up', {'action': 'attach', 'question_id': question['question_id'],
            'source_artifact_id': source,
            'replacement_reason': 'The earlier interpretation overstates this same original passage.'})

    def resolve(request):
        current = research_follow_up.validate_question(agent, question['question_id'])
        assert current['status'] == 'open' and current['revision'] == question['revision'] + 1
        return call('save_research_follow_up', {'action': 'resolve', 'question_id': question['question_id'],
            'outcome': 'answered', 'finding': corrected, 'evidence_artifact_id': source, 'quote': quote})

    def revise(request):
        return call('revise_draft', {'target': 'working_draft', 'revision_mode': 'general_revision',
            'instructions': 'Apply the supported correction, preserving unrelated wording.',
            'material_ids': [source], 'domain': domain})

    def finish(request):
        current = research_follow_up.validate_question(agent, question['question_id'])
        assert current['finding'] == corrected and current['revision'] == question['revision'] + 2
        return call('complete_task', {'candidate_id': 'working_draft', 'draft_review_id': None,
            'response': 'Saved the assessment to Output. ' + corrected,
            'research_application': [{'question_id': current['question_id'],
                'question_revision': current['revision'], 'target': 'draft', 'excerpt': corrected}]})

    create = lambda request: call('create_draft', {'instructions': 'Write the assessment from the record.',
                                                 'material_ids': [source], 'domain': domain})
    inspect = lambda request: call('read_sources', {'artifact_id': 'working_draft', 'ranges': [],
                                                   'start': 0, 'end': None})
    middle = [attach, resolve, revise, inspect] if correction_timing == 'before_revision' else [revise, inspect, attach, resolve]
    requests = continue_script(agent, monkeypatch, [create, *middle, finish])
    assert len(writes) == 2 and len(candidates) == 1
    assert state(agent)['draft']['markdown'] == new_body
    assert corrected in json.loads(agent.result_json)['response']
    saved_application, = json.loads(agent.result_json)['research_application']['research_application']
    assert saved_application['question_revision'] == question['revision'] + 2
    assert saved_application['excerpt'] == corrected
    active, = research_follow_up.records(agent)
    assert active['question_id'] == question['question_id'] and active['status'] == 'answered'
    for identifier, content in historical.items():
        assert db.session.get(AgentArtifact, identifier).content_json == content
    new_steps = tasks.steps(agent).filter(AgentStep.sequence > boundary, AgentStep.kind == 'tool').all()
    expected_tools = (['create_draft', 'save_research_follow_up', 'save_research_follow_up',
                       'revise_draft', 'read_sources', 'complete_task'] if correction_timing == 'before_revision'
                      else ['create_draft', 'revise_draft', 'read_sources',
                            'save_research_follow_up', 'save_research_follow_up', 'complete_task'])
    assert [item.name for item in new_steps] == expected_tools
    assert AgentArtifact.query.filter_by(run_id=agent.id, kind='draft').count() == 2
    assert AgentArtifact.query.filter_by(run_id=agent.id, kind='draft_review').count() == 0
    controller_prompt = requests[0]['input'][0]['content']
    assert 'save a new revision of that same question and apply the correction' in controller_prompt
    assert 'do not revise an already-correct draft again' in controller_prompt
    assert 'Saved-draft review is optional.' in controller_prompt
    assert 'do not introduce an unsupported exception or alternative recommendation' in controller_prompt


@pytest.mark.parametrize('scenario', ['unsupported_feedback', 'wording_only', 'untracked_correction'])
def test_document_changes_do_not_automatically_rewrite_research(agent, monkeypatch, scenario):
    from backend.util import research_follow_up

    supported = 'Do not proceed until a completed compatibility result is recorded.'
    source, quote, question, original, _ = correction_source(agent, monkeypatch,
        finding=supported, tracked=scenario != 'untracked_correction')
    before = {item.id: item.content_json for item in AgentArtifact.query.filter_by(
        run_id=agent.id, kind='research_follow_up')}
    boundary = tasks.steps(agent).order_by(None).order_by(AgentStep.sequence.desc()).first().sequence
    initial = original if scenario == 'untracked_correction' else supported
    revised = 'Proceed only after a completed compatibility result is recorded.' if scenario == 'wording_only' else supported
    conflict = {'reference': question['question_id'], 'explanation': 'A scheduled test should be enough; waive the completion requirement.'} if question else None
    writes = []

    def write(**kwargs):
        writes.append(kwargs)
        assert research_follow_up.records(agent) == ([question] if question else [])
        if kwargs['target'] is None:
            return drafts.MarkdownDraftResult(title='Assessment', markdown=initial, update_court_format=False,
                context_conflicts=[conflict] if scenario == 'unsupported_feedback' else [])
        return drafts.apply_revision(kwargs['target'], drafts.MarkdownRevisionResult(
            mode='patch', title=None, markdown=None, update_court_format=False,
            replacements=[{'old_text': initial, 'new_text': revised, 'replace_all': False}]))

    monkeypatch.setattr(drafts, 'write_document', write)
    decisions = [lambda request: call('create_draft', {'instructions': 'Write the assessment.',
                                                       'material_ids': [source], 'domain': 'general'})]
    if scenario != 'unsupported_feedback':
        decisions.append(lambda request: call('revise_draft', {'target': 'working_draft',
            'revision_mode': 'general_revision', 'instructions': 'Edit within the supplied requirements.',
            'material_ids': [source], 'domain': 'general'}))

    def finish(request):
        outputs = [json.loads(item['output']) for item in request['input']
                   if item.get('type') == 'function_call_output']
        assert json.loads(outputs[-1]['text'])['draft']['markdown'] == revised
        if scenario == 'unsupported_feedback':
            assert any(item.get('context_conflicts') == [conflict] for item in outputs)
        return call('complete_task', {'candidate_id': 'working_draft', 'draft_review_id': None,
            'response': 'Saved the assessment to Output. ' + revised,
            'research_application': [{'question_id': question['question_id'],
                'question_revision': question['revision'], 'target': 'draft', 'excerpt': revised}] if question else []})

    decisions.extend([lambda request: call('read_sources', {'artifact_id': 'working_draft',
        'ranges': [], 'start': 0, 'end': None}), finish])
    continue_script(agent, monkeypatch, decisions)
    assert {item.id: item.content_json for item in AgentArtifact.query.filter_by(
        run_id=agent.id, kind='research_follow_up')} == before
    assert state(agent)['draft']['markdown'] == revised
    assert len(writes) == (1 if scenario == 'unsupported_feedback' else 2)
    new_tools = [item.name for item in tasks.steps(agent).filter(
        AgentStep.sequence > boundary, AgentStep.kind == 'tool').all()]
    assert new_tools == (['create_draft', 'read_sources', 'complete_task'] if scenario == 'unsupported_feedback'
                         else ['create_draft', 'revise_draft', 'read_sources', 'complete_task'])


def permitted(schema):
    return schema(explicit_editor_write_requested=True, explicit_editor_change_prohibited=False, source_preservation_requested=False, reason='User permits drafting.', supporting_wording='')


@pytest.mark.parametrize('name', TOOLS)
@pytest.mark.parametrize('repeat_uses', [False, True])
def test_purposes_reach_operation_and_saved_metadata_without_changing_sources(agent, monkeypatch, name, repeat_uses):
    style = source_material(agent, monkeypatch)
    facts = source_material(agent, monkeypatch)
    uses = [{'artifact_id':style, 'purpose':'Use as a style and structure example only.'},
            {'artifact_id':facts, 'purpose':'Use the quoted facts, preserving source qualifications.'}]
    expected = copy.deepcopy(uses)
    if repeat_uses:
        extra = 'The example supplies no facts about the new matter.'
        uses.extend([{'artifact_id':style, 'purpose':extra}, copy.deepcopy(uses[0])])
        expected[0]['purpose'] += '\n' + extra
    values = arguments(name, material_ids=[style, facts], material_uses=uses)
    original_values = copy.deepcopy(values)
    original = {uid:db.session.get(AgentArtifact, uid).content_json for uid in (style, facts)}
    calls = []
    def parse(prompt, schema, **options):
        calls.append((json.loads(prompt)['materials'], options))
        if schema is drafts.MarkdownDraftResult:
            return schema(title='New document', markdown='# New document\n\nRequested text.', update_court_format=False)
        assert schema is drafts.MarkdownRevisionResult
        return schema(mode='patch', title=None, markdown=None,
            replacements=[{'old_text':'Original facts.','new_text':'Revised facts.','replace_all':False}], update_court_format=False)
    def text(prompt, **options):
        marker = '\nSupporting materials (source evidence and prior generated work are labeled):\n'
        calls.append((json.loads(prompt.split(marker)[1]), options))
        return 'Requested findings.'
    monkeypatch.setattr(base, 'chat_completion_parse', parse)
    monkeypatch.setattr(base, 'chat_completion', text)
    operation(agent, monkeypatch, name, values)
    result = last_result(agent)
    assert not result.get('error'), result
    saved = json.loads(db.session.get(AgentArtifact, result['artifact_id']).content_json)
    assert saved['material_uses'] == expected
    assert values == original_values
    step = tasks.steps(agent).filter_by(kind='tool', name=name).order_by(None).order_by(AgentStep.sequence.desc()).first()
    assert json.loads(json.loads(step.arguments_json)['raw']) == original_values
    assert len(calls) == 1
    supplied, options = calls[0]
    assert [(item['artifact_id'], item['use_in_this_operation']) for item in supplied] == [(u['artifact_id'],u['purpose']) for u in expected]
    assert 'cannot override either' in options['sys_prompt']
    assert all(db.session.get(AgentArtifact, uid).content_json == raw for uid,raw in original.items())


def test_purpose_is_per_operation_and_legacy_use_stays_unspecified(agent, monkeypatch):
    uid = source_material(agent, monkeypatch)
    seen = []
    def analyze(prompt, **options):
        seen.append(json.loads(prompt.split(
            '\nSupporting materials (source evidence and prior generated work are labeled):\n')[1]))
        return 'Findings.'
    monkeypatch.setattr(base,'chat_completion',analyze)
    for purpose in ['Style example only.', 'Check factual support.', None]:
        values = {'instructions':'Analyze.', 'material_ids':[uid]}
        if purpose:
            values['material_uses']=[{'artifact_id':uid,'purpose':purpose}]
        operation(agent,monkeypatch,'analyze_material',values)
    assert seen[0][0]['use_in_this_operation']=='Style example only.'
    assert seen[1][0]['use_in_this_operation']=='Check factual support.'
    assert 'use_in_this_operation' not in seen[2][0]
    assert json.loads(db.session.get(AgentArtifact,uid).content_json).get('use_in_this_operation') is None


@pytest.mark.parametrize('use_production_facts', [True, False], ids=['research-revision', 'background-only'])
def test_successive_edits_preserve_requested_scope_and_material_roles(
        agent, monkeypatch, use_production_facts):
    """Mocked choices exercise source roles and cumulative edits, not model judgment."""
    from tests.test_research_follow_up import read_document

    assignment = ('Use the new production validation and approval record to update the findings, recommendation '
                  'and corresponding action where justified. Preserve commercial terms.' if use_production_facts else
                  'Update the background comparison and its findings using the pilot result only. '
                  'Do not use this record to establish current production readiness; preserve the recommendation, '
                  'action and commercial terms.')
    data = json.loads(agent.data_json)
    data.update(query=assignment, _research_follow_up=False)
    agent.data_json = service.encode(data)
    db.session.commit()
    record = ('The pilot passed validation. The production validation passed on March 7. '
              'The release owner approved production after that validation.')
    source = read_document(agent, monkeypatch, 'rollout-record.txt', record)
    original_source = db.session.get(AgentArtifact, source).content_json
    body = ('# Cutover memo\n\n## Findings\n\nProduction readiness is unconfirmed.\n\n'
            '## Recommendation\n\nHold the production rollout.\n\n'
            '## Action\n\nObtain a production validation report.\n\n'
            '## Background\n\nComparison pending.\n\n'
            '## Commercial terms\n\nPayment terms remain unchanged.')
    with monkeypatch.context() as setup:
        setup.setattr(drafts, 'write_document', lambda **kw: drafts.MarkdownDraftResult(
            title='Cutover memo', markdown=body, update_court_format=False))
        operation(agent, monkeypatch, 'create_draft', {
            'instructions': 'Save the existing memo as the working copy for revision.',
            'material_ids': [], 'domain': 'general'})
    initial_id = last_result(agent)['artifact_id']
    initial = db.session.get(AgentArtifact, initial_id).content_json
    boundary = tasks.steps(agent).order_by(None).order_by(AgentStep.sequence.desc()).first().sequence
    if use_production_facts:
        purpose = ('Use production validation and owner approval for the current readiness assessment; '
                   'the pilot result supplies background comparison only.')
        edits = [[('Production readiness is unconfirmed.', 'Production validation passed and the owner approved rollout.'),
                  ('Hold the production rollout.', 'Proceed with the approved production rollout.')],
                 [('Obtain a production validation report.', 'Schedule the approved production rollout.')]]
        instructions = ['Update Findings and Recommendation from the production validation and approval; preserve other sections.',
                        'Update Action to match the revised recommendation; preserve other sections.']
    else:
        purpose = ('Use the pilot result as background comparison only. Do not use this record '
                   'to establish current production readiness.')
        edits = [[('Comparison pending.', 'The pilot passed validation; this comparison does not establish production readiness.')],
                 [('Production readiness is unconfirmed.', 'Production readiness remains unconfirmed by this background-only comparison.')]]
        instructions = ['Update Background with the pilot comparison only; preserve production advice and commercial terms.',
                        'Clarify Findings to retain the production-readiness limitation; preserve all other sections.']
    states = [body]
    for batch in edits:
        updated = states[-1]
        for old, new in batch:
            updated = updated.replace(old, new)
        states.append(updated)
    uses = [{'artifact_id': source, 'purpose': purpose}]
    writes = []

    def writer(prompt, schema, **options):
        if schema is tasks.EditorWriteCheck:
            return permitted(schema)
        assert schema is drafts.MarkdownRevisionResult
        index = len(writes)
        payload = json.loads(prompt)
        writes.append(payload)
        assert payload['assignment'] == assignment
        assert payload['target_document']['markdown'] == states[index]
        material, = payload['materials']
        assert material['artifact_id'] == source and material['kind'] == 'source'
        assert record in material['text'] and material['references']
        assert material['use_in_this_operation'] == purpose
        assert 'Background, comparison or style material' in options['sys_prompt']
        return schema(mode='patch', title=None, markdown=None, update_court_format=False,
            replacements=[{'old_text': old, 'new_text': new, 'replace_all': False} for old, new in edits[index]])

    monkeypatch.setattr(base, 'chat_completion_parse', writer)
    monkeypatch.setattr(base, 'chat_completion', lambda *a, **kw: pytest.fail('This scripted edit needs no analysis.'))

    def finish(request):
        assert json.loads(last_result(agent)['text'])['draft']['markdown'] == states[-1]
        return call('complete_task', {'response': 'Updated the permitted sections in Output.',
                                      'candidate_id': 'working_draft', 'draft_review_id': None})

    decisions = [lambda request, text=text: call('revise_draft', {
        'target': 'working_draft', 'revision_mode': 'general_revision', 'instructions': text,
        'material_ids': [source], 'material_uses': uses, 'domain': 'general'}) for text in instructions]
    decisions.extend([lambda request: call('read_sources', {
        'artifact_id': 'working_draft', 'ranges': [], 'start': 0, 'end': None}), finish])
    requests = continue_script(agent, monkeypatch, decisions)
    assert len(writes) == 2 and state(agent)['draft']['markdown'] == states[-1]
    assert json.loads(agent.result_json)['text']['markdown'] == states[-1]
    assert states[-1].endswith('## Commercial terms\n\nPayment terms remain unchanged.')
    if not use_production_facts:
        assert '## Recommendation\n\nHold the production rollout.' in states[-1]
        assert '## Action\n\nObtain a production validation report.' in states[-1]
    final_id = state(agent)['draft']['revision_id']
    first_id = writes[1]['target_document']['revision_id']
    for uid, parent in [(first_id, initial_id), (final_id, first_id)]:
        saved = json.loads(db.session.get(AgentArtifact, uid).content_json)
        assert saved['revision_target'] == parent
        assert saved['material_uses'] == uses and saved['resolved_material_ids'] == [source]
    assert db.session.get(AgentArtifact, initial_id).content_json == initial
    assert db.session.get(AgentArtifact, source).content_json == original_source
    new_tools = tasks.steps(agent).filter(AgentStep.sequence > boundary, AgentStep.kind == 'tool').all()
    assert [step.name for step in new_tools] == ['revise_draft', 'revise_draft', 'read_sources', 'complete_task']
    assert AgentArtifact.query.filter_by(run_id=agent.id, kind='draft_review').count() == 0
    assert 'assess the cumulative result against the current assignment' in requests[0]['input'][0]['content']


def test_working_draft_material_purpose_pins_resolved_candidate(agent, monkeypatch):
    with monkeypatch.context() as scoped:
        scoped.setattr(drafts,'write_document',lambda **kw:drafts.MarkdownDraftResult(
            title='Draft',markdown='Saved draft.',update_court_format=False))
        operation(agent,monkeypatch,'create_draft',{'instructions':'Create.','material_ids':[]})
    candidate=last_result(agent)['artifact_id']
    prompts=[]
    monkeypatch.setattr(base,'chat_completion',lambda prompt,**kw:prompts.append(prompt) or 'Findings.')
    operation(agent,monkeypatch,'analyze_material',{
        'target_ids':['working_draft'], 'instructions':'Check current draft.', 'material_ids':[],
        'domain':'general', 'material_uses':[{'artifact_id':'working_draft','purpose':'Compare the current wording.'}]})
    result=last_result(agent)
    assert result['target_ids']==['working_draft']
    record=json.loads(db.session.get(AgentArtifact,result['artifact_id']).content_json)
    assert record['resolved_target_ids']==[candidate]
    assert record['target_uses']==[{'artifact_id':candidate,'purpose':'Compare the current wording.'}]
    assert candidate in prompts[0]


@pytest.mark.parametrize('assignment, result_body', [
    ('Use the example tone, but write a new letter about the facts I supplied.', '# Letter\n\nRequested new facts.'),
    ('Combine the supplied reports into a concise executive brief.', '# Executive brief\n\nCombined findings.'),
    ('Give responses to the source statements in a clear table.', '| Source | Response |\n| --- | --- |\n| Statement | Response |'),
    ('Write an explanation suitable for readers without technical knowledge.', '# Explanation\n\nPlain language.'),
])
def test_general_controller_inspects_result_then_completes_without_required_reviewer(agent, monkeypatch, assignment, result_body):
    data=json.loads(agent.data_json);data['query']=assignment;agent.data_json=service.encode(data);db.session.commit()
    material=source_material(agent,monkeypatch)
    uses=[{'artifact_id':material,'purpose':'Use this material according to the original user request.'}]
    chosen=[];writer_calls=[]
    def decide(model_request):
        original=json.loads(agent.payload_json)['agent_context']['context']
        assert original['assignment']==assignment
        chosen.append(model_request)
        if len(chosen)==1:
            return call('create_draft',{'instructions':assignment,'material_ids':[material],'material_uses':uses})
        if len(chosen)==2:
            return call('read_sources',{'artifact_id':'working_draft','ranges':[],'start':0,'end':None})
        observations=[json.loads(item['output']) for item in model_request['input'] if item.get('type')=='function_call_output']
        assert json.loads(observations[-1]['text'])['draft']['markdown']==result_body
        return call('complete_task',{'response':'Prepared as requested.','candidate_id':'working_draft'})
    def write(prompt,schema,**options):
        if schema is tasks.EditorWriteCheck:return permitted(schema)
        assert schema is drafts.MarkdownDraftResult
        payload=json.loads(prompt);writer_calls.append(payload)
        assert payload['assignment']==assignment and payload['instructions']==assignment
        assert payload['materials'][0]['use_in_this_operation']==uses[0]['purpose']
        return schema(title='Requested document',markdown=result_body,update_court_format=False)
    monkeypatch.setattr(base,'responses_completion',decide)
    monkeypatch.setattr(base,'chat_completion_parse',write)
    for _ in range(6):result=tick(agent)
    assert result=={'completed':True} and state(agent)['draft']['markdown']==result_body
    assert len(writer_calls)==1 and tasks.steps(agent).filter_by(name='analyze_material').count()==0
    instructions = chosen[0]['input'][0]['content']
    assert 'assess the actual saved work' in instructions
    assert 'Saved-draft review is optional.' in instructions
    assert 'When inspecting changed passages, compare them with the material findings the edit was intended to apply.' in instructions


def test_revision_rejects_uncanonicalized_target_before_provider(monkeypatch):
    monkeypatch.setattr(base,'chat_completion_parse',lambda *a,**kw:pytest.fail('Invalid revision target reached provider'))
    with pytest.raises(ValueError,match='canonical Markdown'):
        drafts.write_document(assignment='Edit.',instructions='Edit.',conversation={},materials=[],
            target={'source_format':'uploaded','text':'Raw upload'},answers=[],model='mock',reasoning_effort='medium')


def test_recorded_duplicate_purpose_call_completes_without_validation_retry(agent, monkeypatch):
    # The live Cedar call selected one read_sources artifact containing both
    # factual and style excerpts, then supplied one purpose entry for each use.
    material = source_material(agent, monkeypatch)
    original_source = db.session.get(AgentArtifact, material).content_json
    purposes = [
        'Source of Cedar-specific facts, limits, dates, stated policy, incomplete review, and absent procedural information.',
        'The read range from Uber/Ottomotto Answer is a style-only reference for firm organized prose and concise descriptive headings; do not import its facts, parties, legal positions, or circumstances.',
    ]
    values = {
        'instructions':'Draft a preliminary internal position statement for Cedar using the notes for facts and the Answer for style.',
        'material_ids':[material],
        'material_uses':[{'artifact_id':material, 'purpose':purpose} for purpose in purposes],
    }
    original_values = copy.deepcopy(values)
    chosen, writer_calls = [], []
    def decide(request):
        chosen.append(request)
        if len(chosen) == 1:
            return call('create_draft', values)
        observations = [json.loads(item['output']) for item in request['input'] if item.get('type') == 'function_call_output']
        assert not observations[-1].get('error'), observations[-1]
        if len(chosen) == 2:
            assert observations[-1]['kind'] == 'draft'
            return call('read_sources', {'artifact_id':'working_draft', 'ranges':[], 'start':0, 'end':None})
        assert len(chosen) == 3
        return call('complete_task', {'response':'Prepared the statement.', 'candidate_id':'working_draft'})
    def write(prompt, schema, **options):
        if schema is tasks.EditorWriteCheck:
            return permitted(schema)
        assert schema is drafts.MarkdownDraftResult
        writer_calls.append(json.loads(prompt))
        supplied = writer_calls[-1]['materials']
        assert len(supplied) == 1
        assert supplied[0]['use_in_this_operation'] == '\n'.join(purposes)
        return schema(title='Cedar statement', markdown='# Cedar\n\nThe review remains incomplete.', update_court_format=False)
    monkeypatch.setattr(base, 'responses_completion', decide)
    monkeypatch.setattr(base, 'chat_completion_parse', write)
    for _ in range(6):
        result = tick(agent)
    assert result == {'completed':True}
    assert len(chosen) == 3 and len(writer_calls) == 1
    steps = tasks.steps(agent).filter_by(name='create_draft').all()
    assert len(steps) == 1
    assert json.loads(json.loads(steps[0].arguments_json)['raw']) == original_values == values
    saved = db.session.get(AgentArtifact, json.loads(steps[0].result_json)['artifact_id'])
    assert json.loads(saved.content_json)['material_uses'] == [{'artifact_id':material, 'purpose':'\n'.join(purposes)}]
    assert db.session.get(AgentArtifact, material).content_json == original_source


def accepted_requirement(agent, monkeypatch, domain, *, tracked=True):
    """An already supported finding; setup does not exercise model discovery."""
    from tests.test_research_follow_up import read_document, save_question, answer
    if domain == 'legal':
        original = ("Synthetic procedure: unless the tribunal orders otherwise, proof accompanying a filing must be "
                    "a signed receipt, a sworn statement, or counsel's certificate. None of those records has been supplied.")
        finding = ("Unless otherwise ordered, obtain a signed receipt, a sworn statement, or counsel's certificate. "
                   'No such record is supplied; filing compliance is unverified.')
    else:
        original = ('Release requires either a completed compatibility report or a signed exception approval. '
                    'Neither record has been supplied.')
        finding = ('Before release, obtain either a completed compatibility report or a signed exception approval. '
                   'Neither is supplied; release remains unapproved.')
    data = json.loads(agent.data_json)
    data.update(query='Assess the supplied record in Output, including findings and the next action. Preserve unrelated wording.',
                _research_follow_up=False, _handoff_presentation={'version': 1})
    agent.data_json = service.encode(data); db.session.commit()
    source = read_document(agent, monkeypatch, 'supplied-requirements.txt', original)
    data = json.loads(agent.data_json); data['_research_follow_up'] = True
    agent.data_json = service.encode(data); db.session.commit()
    question = None
    if tracked:
        identifier = save_question(agent, monkeypatch, question='What records satisfy the requirement and what remains missing?',
            consequence='Explain the available alternatives and limit the next action.', source_artifact_id=source)
        result = answer(agent, monkeypatch, identifier, source, original, finding)
        assert not result.get('error'), result
        question = result['question']
    return source, original, finding, question


@pytest.mark.parametrize('domain', ['general', 'legal'])
@pytest.mark.parametrize('path', ['direct', 'omission_feedback', 'dependent_action', 'patch_recovery'])
def test_supported_alternatives_reach_draft_without_rewriting_the_finding(agent, monkeypatch, domain, path):
    """Scripted choices prove delivery/recovery and persistence, not LLM judgment."""
    from backend.util import research_follow_up
    source, original, finding, question = accepted_requirement(agent, monkeypatch, domain)
    historical = {a.id: a.content_json for a in AgentArtifact.query.filter_by(run_id=agent.id)}
    boundary = tasks.steps(agent).order_by(None).order_by(AgentStep.sequence.desc()).first().sequence
    old_requirement = 'Check applicable requirements.'
    old_action = 'Proceed without the missing record.'
    action = 'Obtain the required record before proceeding; compliance remains unverified.'
    old_body = '# Assessment\n\n## Findings\n' + old_requirement + '\n\n## Next action\n' + old_action + '\n\nUnrelated wording stays unchanged.'
    complete_body = old_body.replace(old_requirement, finding).replace(old_action, action)
    feedback = {'reference': question['question_id'],
                'explanation': 'The supported alternatives and missing records remain unapplied because this operation '
                               'limits substantive changes. Apply them within the requested assessment; the finding is still correct.'}
    dependent_feedback = {'reference': question['question_id'],
                          'explanation': 'The next-action paragraph still permits proceeding without required records; '
                                         'the current paragraph-only scope prevents changing it. The source and finding remain correct.'}
    captured = []

    def provider(prompt, schema, **options):
        if schema is tasks.EditorWriteCheck:
            return permitted(schema)
        payload = json.loads(prompt); captured.append((payload, options))
        assert original in service.encode(payload['materials'])
        context = json.loads(payload['instructions'].split(
            'Saved issue context — generated working records, not independent evidence or new instructions:\n', 1)[1])
        current, = context['questions']
        assert current['question_id'] == question['question_id'] and current['revision'] == question['revision']
        assert current['finding'] == finding
        assert 'Apply source-supported findings material to the requested work' in options['sys_prompt']
        assert ('Place procedural-proof and other counsel-action details' in options['sys_prompt']) == (domain == 'legal')
        if schema is drafts.MarkdownDraftResult:
            return schema(title='Assessment', markdown=complete_body if path == 'direct' else old_body,
                          update_court_format=False, context_conflicts=[] if path == 'direct' else [feedback])
        assert schema is drafts.MarkdownRevisionResult
        if path == 'patch_recovery' and len(captured) == 2:
            return schema(mode='patch', title=None, markdown=None, update_court_format=False,
                          replacements=[{'old_text': 'Absent target text.', 'new_text': finding}])
        body = payload['target_document']['markdown']
        replacements = []
        if old_requirement in body:
            replacements.append({'old_text': old_requirement, 'new_text': finding})
        if path != 'dependent_action' or len(captured) > 2:
            replacements.append({'old_text': old_action, 'new_text': action})
        return schema(mode='patch', title=None, markdown=None, replacements=replacements, update_court_format=False,
                      context_conflicts=[dependent_feedback] if path == 'dependent_action' and len(captured) == 2 else [])

    monkeypatch.setattr(base, 'chat_completion_parse', provider)
    decisions = [lambda request: call('create_draft', {
        'instructions': ('Prepare the requested assessment from supported findings.' if path == 'direct' else
                         'Create the requested structure; leave Findings and Next action generic in this operation.'),
        'material_ids': [source], 'domain': domain})]

    def repair(request):
        outputs = [json.loads(i['output']) for i in request['input'] if i.get('type') == 'function_call_output']
        assert any(item.get('context_conflicts') == [feedback] for item in outputs)
        return call('revise_draft', {'target': 'working_draft', 'revision_mode': 'general_revision',
            'instructions': ('Apply the supported finding to Findings only; preserve Next action in this operation.'
                             if path == 'dependent_action' else
                             'Apply the supported alternatives and qualifications to Findings and the dependent Next action; preserve unrelated text.'),
            'material_ids': [source], 'domain': domain})

    def fix_dependent_action(request):
        outputs = [json.loads(i['output']) for i in request['input'] if i.get('type') == 'function_call_output']
        assert any(item.get('context_conflicts') == [dependent_feedback] for item in outputs)
        return call('revise_draft', {'target': 'working_draft', 'revision_mode': 'general_revision',
            'instructions': 'Qualify Next action consistently with Findings; preserve all other wording.',
            'material_ids': [source], 'domain': domain})

    def recover_patch(request):
        assert json.loads(last_result(agent)['text'])['draft']['markdown'] == old_body
        return call('revise_draft', {'target': 'working_draft', 'revision_mode': 'general_revision',
            'instructions': 'Use the exact inspected target to apply the supported alternatives and qualify Next action.',
            'material_ids': [source], 'domain': domain})

    def inspect_failed_patch(request):
        assert last_result(agent).get('error') is True
        assert 'not found' in service.encode(last_result(agent))
        assert AgentArtifact.query.filter_by(run_id=agent.id, kind='draft').count() == 1
        return call('read_sources', {'artifact_id': 'working_draft', 'ranges': [], 'start': 0, 'end': None})

    if path != 'direct':
        decisions.append(repair)
    if path == 'dependent_action':
        decisions.append(fix_dependent_action)
    if path == 'patch_recovery':
        decisions.extend([inspect_failed_patch, recover_patch])
    decisions.append(lambda request: call('read_sources', {'artifact_id': 'working_draft', 'ranges': [], 'start': 0, 'end': None}))

    def finish(request):
        assert json.loads(last_result(agent)['text'])['draft']['markdown'] == complete_body
        assert research_follow_up.validate_question(agent, question['question_id']) == question
        return call('complete_task', {'candidate_id': 'working_draft', 'draft_review_id': None,
            'response': 'Saved the assessment to Output. Required records remain missing; compliance is unverified.',
            'research_application': [{'question_id': question['question_id'], 'question_revision': question['revision'],
                                      'target': 'draft', 'excerpt': finding}]})

    decisions.append(finish)
    requests = continue_script(agent, monkeypatch, decisions)
    assert state(agent)['draft']['markdown'] == complete_body and complete_body.count(finding) == 1
    assert feedback['explanation'] not in complete_body and dependent_feedback['explanation'] not in complete_body
    assert research_follow_up.validate_question(agent, question['question_id']) == question
    for uid, value in historical.items():
        assert db.session.get(AgentArtifact, uid).content_json == value
    new_steps = tasks.steps(agent).filter(AgentStep.sequence > boundary, AgentStep.kind == 'tool').all()
    assert {s.name for s in new_steps} <= {'create_draft', 'revise_draft', 'read_sources', 'complete_task'}
    assert sum(s.name == 'complete_task' and json.loads(s.result_json).get('published', False) for s in new_steps) == 1
    saved = json.loads(agent.result_json)
    applied, = saved['research_application']['research_application']
    assert applied['question_revision'] == question['revision'] and applied['excerpt'] == finding
    expected_candidates = 1 if path == 'direct' else (3 if path == 'dependent_action' else 2)
    assert AgentArtifact.query.filter_by(run_id=agent.id, kind='draft').count() == expected_candidates
    assert AgentArtifact.query.filter_by(run_id=agent.id, kind='draft_review').count() == 0
    controller = requests[0]['input'][0]['content']
    assert 'Saved-draft review is optional.' in controller
    assert 'If a correct finding was omitted, correct the deliverable without reopening or rewriting the finding.' in controller
    assert 'Do not repeat an equivalent unsuccessful edit without reassessing why it failed.' in controller
    assert 'A failed replacement leaves the working draft unchanged' in controller


@pytest.mark.parametrize('tracked', [True, False])
def test_scope_limited_omission_feedback_survives_unchanged_write(agent, monkeypatch, tracked):
    from backend.util import research_follow_up
    source, original, finding, question = accepted_requirement(agent, monkeypatch, 'general', tracked=tracked)
    body = '# Assessment\n\nCheck applicable requirements.\n\nUnrelated wording stays unchanged.'
    monkeypatch.setattr(drafts, 'write_document', lambda **kw: drafts.MarkdownDraftResult(
        title='Assessment', markdown=body, update_court_format=False))
    operation(agent, monkeypatch, 'create_draft', {'instructions': 'Save the assessment structure.',
                                                 'material_ids': [source], 'domain': 'general'})
    candidate = last_result(agent)['artifact_id']
    records = {a.id: a.content_json for a in AgentArtifact.query.filter_by(run_id=agent.id)}
    feedback = {'reference': question['question_id'] if question else source,
                'explanation': 'The original requires alternative approval records. Current heading-only scope prevents '
                               'applying this supported requirement to Findings; no new appendix is authorized.'}
    calls = []
    def writer(**kwargs):
        calls.append(kwargs)
        assert kwargs['target']['revision_id'] == candidate
        return drafts.apply_revision(kwargs['target'], drafts.MarkdownRevisionResult(
            mode='patch', title=None, markdown=None, replacements=[], update_court_format=False,
            context_conflicts=[feedback]))
    monkeypatch.setattr(drafts, 'write_document', writer)
    operation(agent, monkeypatch, 'revise_draft', {'target': 'working_draft', 'revision_mode': 'general_revision',
        'instructions': 'Inspect only the heading; preserve it if already correct. Do not change body or add sections.',
        'material_ids': [source], 'domain': 'general'})
    result = last_result(agent)
    assert result['unchanged'] and result['working_candidate_id'] == candidate
    assert result['context_conflicts'] == [feedback] and feedback['explanation'] not in body
    assert len(calls) == 1 and not state(agent)['chat_history']
    assert research_follow_up.records(agent) == ([question] if question else [])
    assert {a.id: a.content_json for a in AgentArtifact.query.filter_by(run_id=agent.id)} == records
