"""Deterministic checks for a concise reply accompanying a saved deliverable.

These checks establish where recorded research outcomes appear. They do not
decide whether an excerpt adequately applies the evidence or whether legal
support is sufficient; those remain analysis and saved-review judgments.
"""
from __future__ import annotations

import json
import re

from markdown_it import MarkdownIt

from backend.database import db
from backend.models import AgentStep
from backend.util import research_follow_up
from backend.util.document_drafts import draft_to_markdown
from backend.util import workspace_service as service
from backend.util import passage_references as passages


VERSION = 2
SUPPORTED_VERSIONS = {1, 2}
LARGE_TABLE_ROWS = 6
LARGE_TABLE_WORDS = 200
_WORDS = re.compile(r"\b[\w’'-]+\b")
_SPACE = re.compile(r'\s+')
_HTML_COMMENTS = re.compile(r'<!--[\s\S]*?(?:-->|$)')
_ACTION = r'(?:include|show|repeat|reproduce|copy|put|provide|display|return|present|give|print)'
_FULL_CONTENT = (r'(?:the\s+)?(?:full|complete|entire|whole)\s+'
                 r'(?:(?:requested|saved|final|audit|findings)\s+){0,3}'
                 r'(?:table|audit|analysis|report|content|document|text|findings)')
_RESPONSE = r'(?:the\s+)?(?:chat(?:\s+(?:reply|response|message))?|reply|response|message)'
_OUTPUT = r'(?:(?:the|saved|final)\s+){0,2}(?:output(?:\s+editor)?|draft|document|editor)'
_JOIN = r'\s+(?:and|as\s+well\s+as)\s+(?:(?:in|into|to)\s+)?'
_DESTINATIONS = (r'(?:both\s+)?(?:' + _RESPONSE + _JOIN + _OUTPUT + '|'
                 + _OUTPUT + _JOIN + _RESPONSE + r')\b')
_FULL_REPEAT = re.compile(
    r'\b(?:' + _ACTION + r'\s+' + _FULL_CONTENT + r'\s+(?:in|into|to)\s+' + _DESTINATIONS
    + r'|(?:in|into|to)\s+' + _DESTINATIONS + r'\s*,?\s*' + _ACTION + r'\s+' + _FULL_CONTENT + r')\b', re.I)
_NEGATIVE = re.compile(r"\b(?:do\s+not|don[’']t|not(?!\s+only\b)|never|avoid|without|no\s+need|neither|rather\s+than|instead\s+of)\b", re.I)


def _value(value, name, default=None):
    return value.get(name, default) if isinstance(value, dict) else getattr(value, name, default)


def _data(row):
    if isinstance(row, dict):
        return row
    return json.loads(getattr(row, 'data_json', None) or '{}')


def enabled(row):
    policy = _data(row).get('_handoff_presentation')
    # The frozen run policy enables this behavior; metadata has its own version.
    return (isinstance(policy, dict) and type(policy.get('version')) is int and policy.get('version') == 1
            or type(policy) is int and policy == 1)


class CompletionPresentationError(ValueError):
    """A delivery error the controller can correct without changing Output."""

    def __init__(self, code, message, *, state, **details):
        super().__init__(message)
        self.details = {'code': code, 'rejection_key': service.fingerprint([code, state]), **details}


def _plain(value):
    return _SPACE.sub(' ', value).strip()


def _text_without_hidden_comments(markdown):
    """Ignore actual HTML comments while retaining displayed Markdown/code text."""
    parser = MarkdownIt('commonmark', {'html': True}).enable('table').enable('strikethrough')

    def text(tokens):
        parts = []
        for token in tokens:
            if token.children:
                parts.append(text(token.children))
            elif token.type in ('html_inline', 'html_block'):
                parts.append(_HTML_COMMENTS.sub('', token.content))
            elif token.type in ('text', 'code_inline', 'code_block', 'fence'):
                parts.append(token.content)
            elif token.type in ('softbreak', 'hardbreak'):
                parts.append('\n')
            if token.block:
                parts.append('\n')
        return ''.join(parts)

    return _plain(text(parser.parse(markdown)))


def _contains_delivered_excerpt(markdown, excerpt):
    if excerpt not in markdown:
        return False
    if '<!--' not in markdown:
        return True
    visible_excerpt = _text_without_hidden_comments(excerpt)
    return bool(visible_excerpt and visible_excerpt in _text_without_hidden_comments(markdown))


def _inline(tokens):
    """Canonical visible cell content with links retained as content.

    Emphasis and table alignment are formatting. Deleted text and link/image
    destinations remain part of the signature so a material change does not
    become an apparent exact copy.
    """
    text, links, images, deleted = [], [], [], []
    link_stack, strike_stack = [], []
    for token in tokens or []:
        if token.type == 'link_open':
            link_stack.append((len(text), token.attrGet('href') or '', token.attrGet('title') or ''))
        elif token.type == 'link_close':
            if link_stack:
                start, href, title = link_stack.pop()
                links.append((href, title, _plain(''.join(text[start:]))))
        elif token.type == 's_open':
            strike_stack.append(len(text))
        elif token.type == 's_close':
            if strike_stack:
                deleted.append(_plain(''.join(text[strike_stack.pop():])))
        elif token.type == 'image':
            alt = _inline(token.children)[0] if token.children else token.content
            text.append(alt)
            images.append((token.attrGet('src') or '', token.attrGet('title') or '', _plain(alt)))
        elif token.type in ('softbreak', 'hardbreak'):
            text.append(' ')
        elif token.type in ('text', 'code_inline', 'html_inline'):
            text.append(token.content)
    return _plain(''.join(text)), tuple(links), tuple(images), tuple(deleted)


def tables(markdown):
    """Extract whole CommonMark tables without modifying the document."""
    tokens = MarkdownIt('commonmark', {'html': False}).enable('table').enable('strikethrough').parse(markdown)
    found, current, row, cell = [], None, None, None
    in_header, heading = False, ''
    for index, token in enumerate(tokens):
        if token.type == 'heading_open' and index + 1 < len(tokens):
            heading = tokens[index + 1].content
        elif token.type == 'table_open':
            current = {'heading': heading, 'rows': [], 'body_rows': 0, 'visible_words': 0}
        elif current is not None:
            if token.type == 'thead_open':
                in_header = True
            elif token.type == 'thead_close':
                in_header = False
            elif token.type == 'tr_open':
                row = []
            elif token.type in ('th_open', 'td_open'):
                cell = []
            elif token.type == 'inline' and cell is not None:
                cell.extend(token.children or [])
            elif token.type in ('th_close', 'td_close') and row is not None:
                signature = _inline(cell)
                row.append(signature)
                current['visible_words'] += len(_WORDS.findall(signature[0]))
                cell = None
            elif token.type == 'tr_close' and row is not None:
                current['rows'].append((in_header, tuple(row)))
                if not in_header:
                    current['body_rows'] += 1
                row = None
            elif token.type == 'table_close':
                current['signature'] = tuple(current.pop('rows'))
                current['index'] = len(found) + 1
                found.append(current)
                current = None
    return found


def duplicate_large_tables(response, draft_markdown):
    originals = {}
    for table in tables(draft_markdown):
        originals.setdefault(table['signature'], table)
    duplicates = []
    for table in tables(response):
        if (table['body_rows'] < LARGE_TABLE_ROWS and table['visible_words'] < LARGE_TABLE_WORDS
                or table['signature'] not in originals):
            continue
        source = originals[table['signature']]
        duplicates.append({'response_table': table['index'], 'draft_table': source['index'],
                           'heading': _plain(table['heading'] or source['heading'])[:160],
                           'body_rows': table['body_rows'], 'visible_words': table['visible_words']})
    return duplicates


def _positive_repeat_instruction(original, quote):
    if not quote or not quote.strip():
        return False
    # The same complete deliverable must be the object of the instruction for
    # both destinations. Merely mentioning a chat summary and a full Output is
    # insufficient; ambiguous wording remains a recoverable validation error.
    if not _FULL_REPEAT.search(quote):
        return False
    for match in re.finditer(re.escape(quote), original):
        # A model cannot evade "Do not repeat ..." by quoting just "repeat ...".
        before = original[:match.start()]
        start = max((before.rfind(char) for char in '.!?;\n'), default=-1) + 1
        after = original[match.end():]
        ends = [after.find(char) for char in '.!?;\n' if after.find(char) >= 0]
        end = match.end() + min(ends) if ends else len(original)
        if not _NEGATIVE.search(original[start:end]):
            return True
    return False


def _repeat_instruction(row, instruction, state):
    if instruction is None:
        return None
    reference, quote = _value(instruction, 'reference'), _value(instruction, 'quote')
    selections = _value(instruction, 'assignment_selections', []) or []
    if selections:
        if quote is not None or reference is not None:
            raise CompletionPresentationError('invalid_repeat_output_instruction',
                'Use assignment_selections or reference plus quote, not both.', state=state)
        texts = passages.instruction_texts(row, 2**63 - 1)
        try:
            selected = passages.select_instructions(texts, selections)
        except ValueError as exc:
            raise CompletionPresentationError('invalid_repeat_output_instruction', str(exc), state=state) from exc
        # Only genuinely contiguous original selections may be checked together.
        # Disconnected user statements must never be stitched into a permission.
        groups = []
        for ref in dict.fromkeys(p['reference'] for p in selected):
            for p in sorted((p for p in selected if p['reference'] == ref), key=lambda p: p['start']):
                if groups and groups[-1][0] == ref and not texts[ref][groups[-1][2]:p['start']].strip():
                    groups[-1] = (ref, groups[-1][1], max(groups[-1][2], p['end']))
                else:
                    groups.append((ref, p['start'], p['end']))
        if not any(_positive_repeat_instruction(texts[ref], texts[ref][lo:hi]) for ref, lo, hi in groups):
            raise CompletionPresentationError('invalid_repeat_output_instruction',
                'Selected actual user wording must explicitly request full repetition; a prohibition does not authorize it.', state=state)
        return {'assignment_excerpts': selected,
                'source_digests': {p['reference']: service.fingerprint(texts[p['reference']]) for p in selected}}
    data = _data(row)
    original = data.get('query') or ''
    if reference != 'assignment':
        step = db.session.get(AgentStep, reference) if isinstance(reference, str) and reference else None
        original = ''
        if (step is not None and step.run_id == getattr(row, 'id', None)
                and step.name == 'request_user_input' and step.state == 'ready'):
            answer = json.loads(step.result_json or '{}').get('answer')
            original = answer if isinstance(answer, str) else ''
    if (not isinstance(quote, str) or not _positive_repeat_instruction(original, quote)):
        raise CompletionPresentationError('invalid_repeat_output_instruction',
            'Quote an actual user instruction explicitly requesting the full content in both the response and saved Output.',
            state=[state, reference, quote])
    return {'reference': reference, 'quote': quote,
            'source_digest': service.fingerprint(original)}


def prepare(row, args, cleaned_response, selected_candidate_id, candidate_draft, *, withheld=False):
    """Validate research treatment and duplicate tables; perform no writes/calls."""
    if not enabled(row):
        return {}
    outcomes = research_follow_up.outcomes(row)
    expected = {item['question_id']: item for item in outcomes}
    draft = candidate_draft.get('draft', candidate_draft) if isinstance(candidate_draft, dict) else None
    candidate_digest = service.fingerprint(draft) if draft is not None and selected_candidate_id else None
    response_digest, outcomes_digest = service.fingerprint(cleaned_response), service.fingerprint(outcomes)
    state = [response_digest, selected_candidate_id, candidate_digest, outcomes_digest, bool(withheld)]
    applications = _value(args, 'research_application', []) or []
    issues, seen, accepted = [], set(), []
    if not isinstance(applications, list):
        raise CompletionPresentationError('invalid_research_application',
            'Supply one research_application entry for every current answered or unresolved question.', state=state)
    application_state = [{key: _value(application, key) for key in
                          ('question_id', 'question_revision', 'target', 'excerpt', 'draft_passage_ids', 'response_part_ids')}
                         for application in applications]
    supplied_repeat = _value(args, 'repeat_output_instruction')
    repeat_state = ({key: _value(supplied_repeat, key) for key in ('reference', 'quote')}
                    if supplied_repeat is not None else None)
    if repeat_state is not None:
        repeat_state['assignment_selections'] = [s.model_dump() if hasattr(s, 'model_dump') else s
            for s in (_value(supplied_repeat, 'assignment_selections', []) or [])]
    parts = _value(args, 'response_parts', []) or []
    part_texts = {_value(p, 'key'): _value(p, 'text') for p in parts}
    state.append(part_texts)
    state.append({'research_application': application_state, 'repeat_output_instruction': repeat_state})
    draft_markdown = draft_to_markdown(draft) if draft is not None else ''
    for application in applications:
        identifier = _value(application, 'question_id')
        if identifier not in expected:
            issues.append({'question_id': identifier, 'reason': 'Unknown or non-current answered/unresolved question.'})
            continue
        if identifier in seen:
            issues.append({'question_id': identifier, 'reason': 'Each research question must appear exactly once.'})
            continue
        seen.add(identifier)
        item = expected[identifier]
        revision, target, excerpt = (_value(application, name) for name in ('question_revision', 'target', 'excerpt'))
        draft_ids = _value(application, 'draft_passage_ids', []) or []
        part_ids = _value(application, 'response_part_ids', []) or []
        selected_excerpts = []
        selection_error = None
        try:
            if (draft_ids or part_ids) and excerpt is not None:
                raise ValueError('Use selected passages/parts or excerpt, not both.')
            if draft_ids:
                if target != 'draft' or not draft or not selected_candidate_id or withheld:
                    raise ValueError('Draft passage selections require the selected delivered candidate.')
                selected_excerpts = passages.select_draft(draft, selected_candidate_id, draft_ids)
            if part_ids:
                if target != 'response' or draft_ids or len(part_texts) != len(parts):
                    raise ValueError('Response part selections require unique keys and target=response.')
                from backend.workspace.state import _clean_llm_response
                for key in dict.fromkeys(part_ids):
                    if key not in part_texts:
                        raise ValueError('Unknown response part key: ' + str(key))
                    selected_excerpts.append({'response_part_id': key, 'text': _clean_llm_response(part_texts[key])})
        except ValueError as exc:
            selection_error = str(exc)
        excerpts = [p['text'] for p in selected_excerpts] if (draft_ids or part_ids) else [excerpt]
        reason = None
        if type(revision) is not int or revision != item['revision']:
            reason = 'Use the current question_revision.'
        elif target not in ('response', 'draft'):
            reason = 'Choose response or draft as the treatment target.'
        elif item['status'] == 'unresolved' and target != 'response':
            reason = 'An unresolved limitation must be stated in the main final response.'
        elif selection_error:
            reason = selection_error
        elif not excerpts or any(not isinstance(e, str) or not e.strip() for e in excerpts):
            reason = 'Quote the exact sentence or paragraph that applies or qualifies this finding.'
        elif target == 'response' and not all(_contains_delivered_excerpt(cleaned_response, e) for e in excerpts):
            reason = 'The excerpt is absent from the cleaned final response or occurs only in a hidden HTML comment.'
        elif target == 'draft':
            if withheld or not selected_candidate_id or draft is None:
                reason = 'A withheld or unselected draft cannot satisfy research application.'
            elif draft.get('revision_id') not in (None, selected_candidate_id):
                reason = 'Use the actual current selected saved candidate.'
            elif not all(_contains_delivered_excerpt(draft_markdown, e)
                         or e in str(draft.get('title') or '') for e in excerpts):
                reason = 'The excerpt is absent from the selected saved draft or occurs only in a hidden HTML comment.'
        if reason:
            issues.append({'question_id': identifier, 'reason': reason})
            continue
        evidence = research_follow_up.evidence_items(item)
        accepted.append({'question_id': identifier, 'question_revision': revision,
                         'target': target, 'excerpt': excerpt,
                         **({'excerpts': selected_excerpts, 'draft_passage_ids': draft_ids,
                             'response_part_ids': part_ids} if selected_excerpts else {}),
                         'outcome': item['status'],
                         'evidence_artifact_id': evidence[0]['artifact_id'] if len(evidence) == 1 else None,
                         **({'evidence_artifact_ids': list(dict.fromkeys(e['artifact_id'] for e in evidence))}
                            if len(evidence) > 1 else {})})
    missing = sorted(set(expected) - seen)
    if issues or missing:
        raise CompletionPresentationError('invalid_research_application',
            'Apply every current research finding in the selected Output or reply; state unresolved limitations in the main reply. '
            'Resubmit the complete research_application list with exact excerpts.',
            state=state, missing_question_ids=missing, issues=issues)
    repeat = _repeat_instruction(row, _value(args, 'repeat_output_instruction'), state)
    duplicates = (duplicate_large_tables(cleaned_response, draft_markdown)
                  if selected_candidate_id and draft is not None and not withheld else [])
    if duplicates and repeat is None:
        raise CompletionPresentationError('duplicate_output_table',
            'The response repeats a large table already saved in Output. Shorten the response and keep the full saved Output unchanged. '
            'Use repeat_output_instruction only for an actual user request for the full content in both places.',
            state=state, candidate_id=selected_candidate_id, duplicate_tables=duplicates)
    return {'version': VERSION, 'research_application': accepted,
            'question_outcomes_digest': outcomes_digest, 'response_digest': response_digest,
            'candidate_id': selected_candidate_id, 'candidate_digest': candidate_digest,
            'repeat_output_instruction': repeat}


def validate_saved(row, metadata, response, candidate_id, candidate_draft):
    """Check a generator's frozen presentation before adopting its result."""
    if not enabled(row):
        return None
    draft = candidate_draft.get('draft', candidate_draft) if isinstance(candidate_draft, dict) else None
    candidate_digest = service.fingerprint(draft) if draft is not None and candidate_id else None
    state = [service.fingerprint(response), candidate_id, candidate_digest,
             service.fingerprint(research_follow_up.outcomes(row))]
    if (not isinstance(metadata, dict) or metadata.get('version') not in SUPPORTED_VERSIONS
            or metadata.get('published_response_digest') != state[0]
            or metadata.get('candidate_id') != candidate_id
            or metadata.get('candidate_digest') != candidate_digest
            or metadata.get('question_outcomes_digest') != state[3]):
        raise CompletionPresentationError('invalid_completion_presentation',
            'The saved response, Output or research outcomes no longer match the accepted handoff.', state=state)
    return metadata
