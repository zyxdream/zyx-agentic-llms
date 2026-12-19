"""Save early issue plans and enforce the admitted legal-review procedure."""
from __future__ import annotations

import json
import re
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from flask import current_app
from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.models import AgentArtifact, AgentStep, UploadedFiles
from backend.util import research_follow_up
from backend.util import workspace_service as service
from backend.util.tool_errors import ToolExecutionError


KIND = 'gap_plan'
VERSION = 1
GENERAL_GUIDANCE = (
    'For substantive assessments, compare the requested outcome with prerequisites, exceptions, dependencies and '
    'conflicting evidence that could change it, including issues absent from the document. Treat domain knowledge '
    'as a source of questions, not verified facts. An early plan is provisional: later original text can introduce '
    'another consequential condition. Investigate within the permitted source scope, then apply findings to the '
    'requested conclusion or explain the remaining limitation. Keep this proportionate to the task and preserve '
    'material questions across context compaction.'
)
GENERAL_PROCEDURE = (
    'Prepare an initial issue plan using the assignment, actual user clarifications, and available original material.\n'
    'Establish the requested decision or deliverable, relevant context, and source restrictions. Identify the facts, '
    'claims, constraints, and assumptions explicitly provided, with their source references.\n'
    'Explicit input sources are limited to assignment, uploaded file IDs or filenames, and artifact IDs returned by '
    'successful original reads. Do not use current_draft, working_draft, generated drafts, analyses, search results '
    'or navigation artifacts as explicit record sources; describe current draft state in objective or scope_limits '
    'and put section or page locations in item, not source.\n'
    'Consider what could change the result, including unmet prerequisites, silent defaults, failure conditions, '
    'dependencies, conflicting constraints, missing evidence, and alternative explanations. Use relevant domain '
    'knowledge to propose questions whose applicability requires verification.\n'
    'For each material candidate, record the specific question, the conclusion or action it affects, why it matters, '
    'the evidence needed, and the next useful check. Record the material candidates you identify and prioritize them '
    'by consequence. An empty list is valid when accompanied by the basis for that assessment and the limits of '
    'the reviewed material.\n'
    'Separate planned checks into Track A for explicit claims and references, and Track B for potential omissions. '
    'Choose reading, calculation, record inspection, or research according to what would resolve each question. '
    'Track A is recorded in track_a. Track B is the next_action on each material gap.\n'
    'Link selected material questions to the research follow-up record. The initial plan is provisional: later '
    'original reading can reveal another condition or conflict. Reuse a question when it covers that issue; add a '
    'different material question when needed. Save findings with evidence references and their consequence for '
    'the requested result. Do not rewrite the plan or notes after every read. Sources establish the applicability '
    'of a proposed framework.'
)
EXTERNAL_TOOLS = {'lookup_courtlistener_citations', 'lookup_authorities', 'search_legal_sources',
                  'web_search', 'read_authority'}
PLAN_TOOLS = EXTERNAL_TOOLS | {'create_draft', 'revise_draft', 'analyze_material', 'restore_draft'}


class PlanInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    item: str = Field(min_length=1, pattern=r'\S')
    source: str = Field(min_length=1, pattern=r'\S', description='Exactly assignment, user request, an authorized uploaded file ID or filename, or a saved original-read artifact ID returned by a successful read_sources or read_authority call. Do not use current_draft, working_draft, drafts, analyses, search/research/navigation artifacts, or append section/page labels; put locations in item and current draft state in objective or scope_limits.')


class PlanGap(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    gap_id: str | None = Field(description='Keep the returned gap_id on revision. Null creates a stable ID for a new question.')
    question: str = Field(min_length=1, pattern=r'\S')
    consequence: str = Field(min_length=1, pattern=r'\S', description='The conclusion or action this question could change and why.')
    category: str = Field(min_length=1, pattern=r'\S')
    next_action: str = Field(min_length=1, pattern=r'\S', description='The reading, evidence check, calculation or research needed to answer this question.')
    material: bool
    exclusion_reason: str | None = Field(description='Explain a candidate excluded as immaterial. Null for a material question.')

    @model_validator(mode='after')
    def excluded_reason(self):
        if not self.material and not (self.exclusion_reason or '').strip():
            raise ValueError('Explain why an excluded candidate cannot change the requested result.')
        return self


class SaveGapPlan(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    objective: str = Field(min_length=1, pattern=r'\S')
    domain: Literal['general', 'legal']
    framework: str = Field(min_length=1, pattern=r'\S', description='Candidate checks appropriate to the requested decision. Legal applicability still requires original sources.')
    scope_limits: list[str]
    explicit_inputs: list[PlanInput]
    jurisdiction_forum: str | None
    posture: str | None
    requested_relief: str | None
    gaps: list[PlanGap]
    coverage_limits: list[str] = Field(description='What was reviewed, its limitations, and the basis for an empty material-gap list when applicable.')
    track_a: list[str] = Field(description='Useful checks of explicitly stated claims and references. [] when none is needed.')
    supersedes: str | None = Field(description='Latest plan artifact_id for a revision, or null for the first plan.')

    @model_validator(mode='after')
    def coverage(self):
        if not self.gaps and not any(value.strip() for value in self.coverage_limits):
            raise ValueError('An empty issue list needs the basis for the assessment and the reviewed coverage limits.')
        if self.domain == 'legal' and any(not (value or '').strip() for value in (
                self.jurisdiction_forum, self.posture, self.requested_relief)):
            raise ValueError('State the legal jurisdiction/forum, posture and requested relief, including uncertainty.')
        return self


# These expressions classify user instructions. File metadata contributes context,
# while source bodies never decide the requested scope or authorize research.
_LEGAL = re.compile(r'\b(?:legal|law|courts?|motions?|pleadings?|litigation|lawsuits?|contracts?|agreements?|leases?|'
                    r'statutes?|jurisdiction|counsel|attorneys?|plaintiff|defendant|judgments?|injunctions?|'
                    r'appeals?|filings?|dockets?|complaints?|petitions?|case\s+citations?|'
                    r'(?:draft|write|create|prepare|revise|review)\s+(?:(?:a|the|this)\s+)?brief|'
                    r'relief|title\s+vii|u\.s\.c\.)\b', re.I)
_LEGAL_FILE = re.compile(r'(?:\b|[_-])(?:motion|pleading|brief|complaint|petition|statute|'
                         r'contract|agreement|lease|docket|affidavit)(?:\b|[_-])|'
                         r'(?:court|civil|criminal|chancery|superior|district).*(?:order|opinion|rules)', re.I)
_SUBSTANTIVE = re.compile(r'\b(?:assess(?:ment)?|evaluat(?:e|ion)|analy(?:[sz]e|sis)|advise|advice|recommend|recommendations?|'
                         r'enforce(?:able|ability)?|merits|defects?|support(?:ed)?\s+(?:the\s+)?relief|'
                         r'whether|should|draft|redraft|revise|rewrite|write|create|prepare|review|correct|fix|'
                         r'identify|find|check|comply|compliance|sufficiency|entitled|'
                         r'legal\s+(?:risk|effect|consequence)|course\s+of\s+action)\b', re.I)
_NARROW = re.compile(r'\b(?:summari[sz]e|summary|explain|format|formatting|proofread|typos?|'
                    r'citation(?:s)?|quotation(?:s)?|quotes?|cite[- ]?check)\b', re.I)
_ADDITIONAL_JUDGMENT = re.compile(r'\b(?:merits|enforce(?:able|ability)?|advise|advice|recommend|'
                                 r'whether|should|legal\s+(?:risk|effect|consequence)|'
                                 r'adequacy|sufficien(?:t|cy)|requested\s+relief|defects?|'
                                 r'prerequisites?|compliance|comply|legal\s+support|'
                                 r'assess(?:ment)?|evaluat(?:e|ion)|analy(?:[sz]e|sis)|draft|redraft|revise|rewrite|write|create)\b', re.I)
_GENERAL = re.compile(r'\b(?:analy(?:[sz]e|sis)|assess(?:ment)?|evaluat(?:e|ion)|recommend(?:ations?)?|investigate|reconcile|diagnose|'
                     r'decide|decision|strategy|architecture|incident|draft|revise|review)\b', re.I)
_CONTINUATION = re.compile(
    r'^\s*(?:please\s+)?(?:now\s+)?(?:continue|proceed|'
    r'(?:incorporate|apply|include|update|revise|use|draft|write|make|implement|address)\s+'
    r'(?:it|them|(?:this|that|these|those|the\s+same|the\s+above|the\s+previous)'
    r'(?:\s+(?:updates?|changes?|revisions?|corrections?|draft|analysis|instructions?|document))?))'
    r'\s*(?=[.!?\n]|$)', re.I)
_DIRECTIVE = r'(?:^|[.!?;\n]\s*)(?:please\s+)?'
_MATERIAL_REFERENCE = (
    r'(?:(?:the|these|those|this|that|my|our)\s+)?'
    r'(?:(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+)?'
    r'(?:(?:supplied|provided|uploaded|attached)\b|'
    r'(?:(?:exercise|case)\s+)?(?:materials?|documents?|files?|records?|packet)\b)'
)
_PACKET_ONLY = re.compile(_DIRECTIVE + r'(?:'
    r'(?:use|consider|consult|review|rely\s+on)\s+only\s+' + _MATERIAL_REFERENCE + r'|'
    r'only\s+(?:use|consider|consult|review)\s+' + _MATERIAL_REFERENCE + r'|'
    r'(?:use|consider|consult|review|rely\s+on)\s+(?:the\s+)?(?:supplied|provided|uploaded|attached)'
    r'\s+(?:materials|documents|files|record|packet)\s+only|'
    r'(?:supplied|provided|uploaded|attached)\s+(?:materials|documents|files|record|packet)\s+only|'
    r'(?:no\s+(?:outside|external|web|online)\s+(?:research|sources|lookups)|offline\s+only|packet[- ]only)|'
    r'(?:do\s+not|don[’\']t)\s+(?:perform|conduct|do)\s+(?:any\s+)?(?:outside|external|web|online)\s+(?:research|searches|lookups)|'
    r'(?:do\s+not|don[’\']t)\s+(?:browse|search|research|use|look\s+up)\s+(?:the\s+)?(?:web|internet|outside|external|online))', re.I)
_SUPPLIED_CLAUSE = re.compile(
    r'\b(?:using|use|consider|consult|review|relying\s+on|rely\s+on)\s+only\s+' + _MATERIAL_REFERENCE, re.I)
_EXTERNAL_ALLOWED = re.compile(_DIRECTIVE + r'(?:you\s+(?:may|can)|please|also)?\s*'
    r'(?:research|search|look\s+up|use)\s+(?:outside|external|online|web|the\s+web|the\s+internet)', re.I)


def row_data(row):
    return row if isinstance(row, dict) else json.loads(getattr(row, 'data_json', None) or '{}')


def _filenames(data):
    ids = [item['file_id'] for item in data.get('document_snapshot', {}).get('files', [])]
    return [name for name, in UploadedFiles.query.with_entities(UploadedFiles.original_filename)
            .filter(UploadedFiles.unique_id.in_(ids))] if ids else []


def _uploaded_file_choices(data):
    files = data.get('document_snapshot', {}).get('files', [])
    ids = [item['file_id'] for item in files]
    names = {}
    if ids:
        names = dict(UploadedFiles.query.with_entities(UploadedFiles.unique_id, UploadedFiles.original_filename)
                     .filter(UploadedFiles.unique_id.in_(ids)).all())
    return [{'file_id': item['file_id'], 'filename': names.get(item['file_id'])} for item in files]


def _original_read_ids(row):
    return [item['evidence_artifact_id'] for item in research_follow_up.recovery_choices(row, None)['original_reads']]


def source_choices(row):
    """Group authorized explicit-input sources for recovery feedback."""
    data = row_data(row)
    reads = research_follow_up.recovery_choices(row, None)['original_reads']
    return {
        'assignment': ['assignment', 'user request'],
        'uploaded_sources': _uploaded_file_choices(data),
        'original_reads': [{'artifact_id': item['evidence_artifact_id'], 'kind': item['kind']} for item in reads],
    }


def admission(data, prior=None):
    """Compute request scope once from user intent and authorized metadata."""
    override = data.get('gap_plan_scope', 'auto')
    if override not in ('auto', 'substantive', 'narrow'):
        raise ValueError('gap_plan_scope must be auto, substantive or narrow.')
    legal_enabled = bool(current_app.config.get('WORKSPACE_LEGAL_ENABLED', True))
    enabled_setting = bool(current_app.config.get('WORKSPACE_GAP_PLAN'))
    query = data.get('query') or ''
    previous = row_data(prior or {})
    prior_scope = previous.get('_gap_plan') or {}
    continuation = len(query) < 600 and bool(_CONTINUATION.search(query)) and prior_scope.get('scope') == 'substantive'
    has_legal_context = bool(_LEGAL.search(query)) or any(_LEGAL_FILE.search(name or '') for name in _filenames(data))
    domain = 'legal' if legal_enabled and (has_legal_context or (continuation and prior_scope.get('domain') == 'legal')) else 'general'
    if override != 'auto':
        scope, reason = override, 'Explicit user scope override.'
    elif continuation and not _NARROW.search(query):
        scope, reason = 'substantive', 'Continuation of the accepted substantive assignment.'
    elif _NARROW.search(query) and not _ADDITIONAL_JUDGMENT.search(query):
        scope, reason = 'narrow', 'Descriptive, citation, quotation or formatting request.'
    elif domain == 'legal' and _SUBSTANTIVE.search(query):
        scope, reason = 'substantive', 'Legal assessment, recommendation or drafting request.'
    elif domain == 'general' and _GENERAL.search(query):
        scope, reason = 'substantive', 'Substantive general analysis or drafting request.'
    else:
        scope, reason = 'narrow', 'Request lacks a substantive assessment or drafting instruction.'
    return {'_gap_plan': {'enabled': enabled_setting, 'domain': domain, 'scope': scope,
                          'reason': reason, 'version': VERSION, 'override': override,
                          'packet_only': _restricted(query, inherited=bool(continuation and prior_scope.get('packet_only')))}}


def enabled(row):
    return bool(row_data(row).get('_gap_plan', {}).get('enabled'))


def substantive_legal(row):
    policy = row_data(row).get('_gap_plan') or {}
    return bool(policy.get('enabled') and policy.get('domain') == 'legal' and policy.get('scope') == 'substantive')


def general_substantive(row):
    policy = row_data(row).get('_gap_plan') or {}
    return bool(policy.get('enabled') and policy.get('domain') == 'general' and policy.get('scope') == 'substantive')


def _restricted(text, *, inherited=False):
    restrictions = [(match.start(), True) for expression in (_PACKET_ONLY, _SUPPLIED_CLAUSE)
                    for match in expression.finditer(text)]
    permissions = [(match.start(), False) for match in _EXTERNAL_ALLOWED.finditer(text)]
    decisions = restrictions + permissions
    return max(decisions, default=(-1, inherited))[1]


def _answers(row, through=None):
    if isinstance(row, dict):
        return []
    from backend.util.agent_context import clarifications
    return clarifications(row, through if through is not None else 2**31 - 1)


def packet_only(row):
    data = row_data(row)
    restricted = bool(data.get('_gap_plan', {}).get('packet_only'))
    restricted = _restricted(data.get('query') or '', inherited=restricted)
    for item in _answers(row):
        restricted = _restricted(item['answer'], inherited=restricted)
    return restricted


def current(row, through=None):
    query = AgentArtifact.query.join(AgentStep, AgentStep.id == AgentArtifact.step_id).filter(
        AgentArtifact.run_id == row.id, AgentArtifact.kind == KIND,
        AgentStep.run_id == row.id, AgentStep.state == 'ready')
    if through is not None:
        query = query.filter(AgentStep.sequence < through)
    saved = query.order_by(AgentStep.sequence.desc()).first()
    return {'artifact_id': saved.id, **json.loads(saved.content_json)} if saved else None


def state_digests(row, through=None):
    data = row_data(row)
    snapshot = data.get('document_snapshot') or {}
    files = sorted((item['file_id'], item['artifact_id']) for item in snapshot.get('files', []))
    return {'assignment_digest': service.fingerprint(data.get('query') or ''),
            'clarifications_digest': service.fingerprint(_answers(row, through)),
            'source_versions_digest': service.fingerprint(files)}


def plan_digest(plan):
    if plan is None:
        return None
    return service.fingerprint({key: value for key, value in plan.items()
                                if key not in ('artifact_id', 'research_questions')})


def material_gaps(plan):
    return [gap for gap in (plan or {}).get('gaps', []) if gap['material']]


def tool_arguments(value):
    """Keep nullable bookkeeping explicit while accepting concise saved calls."""
    if not isinstance(value, dict):
        return value
    result = {'scope_limits': [], 'explicit_inputs': [], 'gaps': [], 'coverage_limits': [],
              'track_a': [], 'jurisdiction_forum': None, 'posture': None,
              'requested_relief': None, 'supersedes': None, **value}
    if isinstance(result['gaps'], list):
        result['gaps'] = [({'gap_id': None, 'exclusion_reason': None, **gap} if isinstance(gap, dict) else gap)
                          for gap in result['gaps']]
    return result


def context(row):
    if not enabled(row) or row_data(row)['_gap_plan'].get('scope') != 'substantive':
        return None
    plan = current(row)
    policy = row_data(row)['_gap_plan']
    if plan is None:
        return {'scope': policy, 'plan': None, 'message': 'Read supplied material as needed, then save the initial issue plan.'}
    questions = {item['question_id']: item for item in research_follow_up.context(row)}
    return {'scope': policy, 'plan': plan,
            'research_questions': [questions[gap['question_id']] for gap in material_gaps(plan)
                                   if gap.get('question_id') in questions]}


class GapPlanValidationError(ValueError):
    def __init__(self, code, message, *, state=None):
        super().__init__(message)
        self.details = {'code': code, 'rejection_key': service.fingerprint([code, state])}


def require_current(row, through=None):
    plan = current(row, through)
    if plan is None:
        raise GapPlanValidationError('missing_gap_plan', 'Save the initial issue plan with save_gap_plan first.', state=row.id)
    state = state_digests(row, through)
    if any(plan[key] != value for key, value in state.items()):
        raise GapPlanValidationError('stale_gap_plan',
            'The assignment, user clarifications or source versions changed. Revise the issue plan with save_gap_plan.',
            state=[plan_digest(plan), state])
    return plan


def require_plan_for_tool(row, step, name):
    if not enabled(row):
        return None
    if name in EXTERNAL_TOOLS and packet_only(row):
        raise ValueError('The user limited this assignment to supplied materials. Use the available packet sources.')
    if substantive_legal(row) and name in PLAN_TOOLS:
        return require_current(row, step.sequence)
    return None


def _source_error(index, source, issue_code, message, next_action):
    return ToolExecutionError('research_invalid_artifact', message,
        issues=[{'path': ['explicit_inputs', index, 'source'], 'code': issue_code, 'received': source}],
        next_action=next_action)


def _validate_sources(ops, inputs):
    files = ops.snapshot.get('files', [])
    available = {item['file_id'] for item in files}
    available.update(_filenames(ops.data))
    available.update(('assignment', 'user request'))
    read_ids = None
    for index, item in enumerate(inputs):
        source = item.source
        if source in available:
            continue
        normalized = source.strip().casefold()
        if normalized in {'current_draft', 'working_draft', 'current draft', 'working draft', 'draft'}:
            raise _source_error(index, source, 'draft_alias_not_source',
                f'`{source}` refers to the editable working draft, not an original record source. '
                'Describe current draft state in objective or scope_limits; cite assignment, an uploaded filename/file ID, '
                'or an original-read artifact ID as the explicit input source.',
                'Put current draft or analysis state in objective/scope_limits. In explicit_inputs.source use assignment, '
                'an uploaded filename/file ID, or a successful original-read artifact ID from available_choices. '
                'Put section/page locations in item, not source.')
        if read_ids is None:
            read_ids = _original_read_ids(ops.row)
        candidates = [value for value in (*sorted(available), *read_ids) if value]
        if any(source.startswith(value) and len(source) > len(value) and source[len(value)] in {',', ';', ':', ' '}
               for value in candidates):
            raise _source_error(index, source, 'location_in_source',
                'Use the exact assignment, uploaded filename/file ID, or original-read artifact ID in source; '
                'put section/page locations in item, not source.',
                'Copy the exact assignment, uploaded filename/file ID, or original-read artifact ID into source; '
                'put section/page locations in item, not source.')
        try:
            artifact, step, value = research_follow_up._get_artifact(ops.row, source, allow_earlier=True)
        except ToolExecutionError:
            raise _source_error(index, source, 'not_available',
                f'`{source}` is not an available original source/read artifact in this assignment. '
                'Use assignment, an uploaded filename/file ID, or a successful original-read artifact ID from available_choices.',
                'Copy an exact assignment, uploaded filename/file ID, or original-read artifact ID from available_choices; '
                'put section/page locations in item, not source. Describe current draft or generated-analysis state in '
                'objective or scope_limits.') from None
        except ValueError as exc:
            raise _source_error(index, source, 'not_available',
                f'`{source}` is not an available original source/read artifact in this assignment. {exc}',
                'Copy an exact assignment, uploaded filename/file ID, or original-read artifact ID from available_choices; '
                'put section/page locations in item, not source.') from None
        if artifact.kind not in ('source', 'authority_source'):
            raise _source_error(index, source, 'non_original_artifact',
                f'`{source}` is a saved {artifact.kind} artifact, not an original source or original-read passage. '
                'Use assignment, an uploaded filename/file ID, or a successful original-read artifact ID; '
                'describe current draft or analysis state in objective or scope_limits.',
                'Use assignment, an uploaded filename/file ID, or an original-read artifact from available_choices. '
                'Do not put draft, analysis, search or navigation artifacts in explicit_inputs.source.')
        field = 'passage_artifact_id' if artifact.kind == 'authority_source' else 'artifact_id'
        if not research_follow_up._returned_original(step, artifact.id, field):
            raise _source_error(index, source, 'not_original_read',
                f'`{source}` was not returned by a successful original read. Use the artifact ID returned by '
                'read_sources or read_authority, or cite assignment or an uploaded filename/file ID.',
                'Copy the artifact ID returned by read_sources or read_authority from available_choices; '
                'put section/page locations in item, not source.')


def save(ops, args):
    if not enabled(ops.row) or row_data(ops.row)['_gap_plan'].get('scope') != 'substantive':
        raise ValueError('Issue planning is disabled for this run.')
    service.validate_execution(lock=True)
    if substantive_legal(ops.row) and args.domain != 'legal':
        raise ValueError('Use a legal issue plan for this substantive legal assignment.')
    prior = current(ops.row, ops.step.sequence)
    if args.supersedes != (prior['artifact_id'] if prior else None):
        raise ValueError('Supply the latest issue-plan artifact_id in supersedes, or null for the first plan.')
    _validate_sources(ops, args.explicit_inputs)
    prior_gaps = {gap['gap_id']: gap for gap in (prior or {}).get('gaps', [])}
    questions = {item['question_id']: item for item in research_follow_up.context(ops.row)}
    gaps, seen = [], set()
    for candidate in args.gaps:
        value = candidate.model_dump()
        gap_id = candidate.gap_id or str(uuid5(NAMESPACE_URL,
            f'{ops.row.id}:gap-plan:' + ' '.join(candidate.question.casefold().split())))
        if gap_id in seen:
            raise ValueError('Each issue must appear once in the plan.')
        if candidate.gap_id is not None and candidate.gap_id not in prior_gaps:
            raise ValueError('Use a returned gap_id from the previous plan, or null for a new question.')
        seen.add(gap_id)
        previous = prior_gaps.get(gap_id)
        question_id = previous.get('question_id') if previous else None
        if previous and question_id:
            if (candidate.question != previous['question'] or candidate.consequence != previous['consequence']):
                raise ValueError('Preserve a recorded material question and consequence. Add a new question for a different issue.')
            if not candidate.material and questions.get(question_id, {}).get('status') not in ('answered', 'not_needed'):
                raise ValueError('Resolve the linked research question before excluding that material issue.')
        if candidate.material and substantive_legal(ops.row) and not research_follow_up.enabled(ops.row):
            raise ValueError('Substantive legal issue planning requires research follow-up tracking.')
        gaps.append({**value, 'gap_id': gap_id, 'question_id': question_id})
    if any(gap.get('question_id') and gap_id not in seen for gap_id, gap in prior_gaps.items()):
        raise ValueError('Retain previously selected material issues and their stable IDs in the revised plan.')
    # Validate the whole revision before staging questions. Recoverable tool
    # errors are saved as observations, so partial registration would survive.
    for gap in gaps:
        if gap['material'] and gap['question_id'] is None and research_follow_up.enabled(ops.row):
            question = research_follow_up._new_question(ops.row, ops.step, 'gap-plan:' + gap['gap_id'],
                gap['question'], gap['consequence'])
            gap['question_id'] = question['question_id']
    saved = {**args.model_dump(), 'kind': KIND, 'gaps': gaps, 'version': VERSION,
             **state_digests(ops.row, ops.step.sequence)}
    artifact_id = ops.save(KIND, saved)
    return {'kind': KIND, 'artifact_id': artifact_id, 'plan': saved,
            'message': 'Issue plan saved. Use linked question_id values for research follow-up.'}


def preflight(row, step, response, candidate_id):
    if not substantive_legal(row):
        return None
    plan = require_current(row, step.sequence)
    questions = {item['question_id']: item for item in research_follow_up.context(row)}
    missing = [gap for gap in material_gaps(plan)
               if gap.get('question_id') not in questions or questions[gap['question_id']]['status'] == 'open']
    if missing:
        raise GapPlanValidationError('gap_plan_follow_up_pending',
            'Resolve or explain each linked material research question before completing the legal review.',
            state=[plan_digest(plan), [gap['gap_id'] for gap in missing]])
    return {'plan_id': plan['artifact_id'], 'plan_digest': plan_digest(plan)}
