"""Identify a narrow docket follow-up from information the run already saved."""
from __future__ import annotations

import json
import re
from urllib.parse import unquote, urlsplit

from backend.database import db
from backend.domains.legal.authority_research import RESEARCH_KIND, SOURCE_KIND, _justia_docket_document
from backend.models import AgentArtifact, AgentStep


_DOCKET = re.compile(
    r'(?P<office>[0-9]{1,2})[:_](?P<year>[0-9]{4}|[0-9]{2})-?cv-?(?P<case>[0-9]{1,7})'
    r'(?:-[A-Za-z0-9]{1,8}){0,3}', re.IGNORECASE)
_FILING_HEADER = re.compile(
    r'^\s*Case\s+(?P<docket>[0-9]{1,2}:(?:[0-9]{4}|[0-9]{2})-?cv-?[0-9]{1,7}'
    r'(?:-[A-Za-z0-9]{1,8}){0,3})\s+Document\s+(?P<entry>[0-9]{1,7})'
    r'\s+Filed\s+[0-9]{2}/[0-9]{2}/(?:[0-9]{4}|[0-9]{2})\b',
    re.IGNORECASE | re.MULTILINE)
_STAY_REQUEST = r'(?:motion|request|application)\s+for\s+(?:a\s+)?stay\s+pending\s+appeal'
_STAY_RULING = re.compile(
    rf'\b(?:(?:pending\s+before\s+the\s+court\s+is|the\s+court\s+(?:grants|denies))\s+'
    rf'(?:the\s+)?{_STAY_REQUEST}|{_STAY_REQUEST}\s+(?:is|was)\s+(?:granted|denied))\b',
    re.IGNORECASE)


def _public_url(url):
    if not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url)
        expected_port = {'https': 443, 'http': 80}.get(parsed.scheme)
        if (expected_port and parsed.hostname and parsed.port in (None, expected_port)
                and not (parsed.username or parsed.password)):
            return parsed
    except ValueError:
        pass
    return None


def _normalized_docket(value):
    match = _DOCKET.fullmatch(value)
    if match is None:
        return None
    year = int(match['year'])
    # The recognized electronic filing sources use a two-digit short form
    # for modern district court dockets.
    if len(match['year']) == 2:
        year += 2000
    return f"{int(match['office'])}:{year:04d}cv{int(match['case']):05d}"


def docket_identity_for_source(source):
    """Return (court, docket, entry) for a recognized docket-document URL."""
    url = source.get('url')
    parsed = _public_url(url)
    if parsed is None or parsed.hostname != 'law.justia.com':
        return None
    docket_document = _justia_docket_document(url)
    if docket_document is None:
        return None
    court = re.match(r'/cases/federal/district-courts/[a-z]+/([a-z]{2,5}d)ce/', unquote(parsed.path))
    docket = _normalized_docket(docket_document['docket_number'])
    entry_text = docket_document['document_number']
    if not (court and docket and 0 < len(entry_text) <= 7):
        return None
    entry = int(entry_text)
    return (court[1], docket, entry) if entry else None


def _court_for_read_url(url):
    parsed = _public_url(url)
    if parsed is None:
        return None
    if parsed.hostname in {'www.govinfo.gov', 'govinfo.gov'}:
        match = re.fullmatch(
            r'/content/pkg/(USCOURTS-([a-z]{2,5}d)-([0-9]{1,2}_[0-9]{2,4}-cv-[0-9]{1,7}))'
            r'/pdf/\1(?:-[0-9]+)?\.pdf', unquote(parsed.path))
        if match:
            # A GovInfo package suffix identifies a rendition, not a docket entry.
            return match[2], _normalized_docket(match[3])
        return None
    match = re.fullmatch(r'(?:www\.)?([a-z]{2,5}d)\.uscourts\.gov', parsed.hostname)
    return (match[1], None) if match else None


def docket_identity_for_passage(passage, *, allow_url_only=False):
    """Verify a saved passage against its header, or its docket URL when allowed."""
    if passage.get('role') != 'passage' or passage.get('read_status') != 'passage_returned':
        return None
    source_identity = docket_identity_for_source(passage)
    if source_identity:
        court, expected_docket, expected_entry = source_identity
    else:
        attributed = _court_for_read_url(passage.get('url'))
        if not attributed:
            return None
        court, expected_docket = attributed
        expected_entry = None
    headers = {(_normalized_docket(match['docket']), int(match['entry']))
               for match in _FILING_HEADER.finditer(passage.get('text') or '')}
    if not headers and allow_url_only:
        return source_identity
    if len(headers) != 1:
        return None
    docket, entry = next(iter(headers))
    if (not docket or not entry or (expected_docket and docket != expected_docket)
            or (expected_entry is not None and entry != expected_entry)):
        return None
    return court, docket, entry


def _recorded_audit(row, record):
    sequences = {scope.get('sequence') for scope in record.get('review_scopes', {}).values()
                 if scope.get('run_id') == row.id}
    if not sequences:
        return False
    audits = AgentStep.query.filter(AgentStep.run_id == row.id, AgentStep.kind == 'tool',
        AgentStep.state == 'ready', AgentStep.sequence.in_(sequences),
        AgentStep.name.in_(('lookup_courtlistener_citations', 'lookup_authorities')))
    return any(not json.loads(step.result_json or '{}').get('error') for step in audits)


def _read_entries(row, sources):
    passage_ids = {artifact_id for source in sources for artifact_id in source.get('passage_artifact_ids') or ()}
    if not passage_ids:
        return {}, set()
    saved = db.session.query(AgentArtifact, AgentStep).join(AgentStep, AgentArtifact.step_id == AgentStep.id).filter(
        AgentArtifact.run_id == row.id, AgentArtifact.kind == SOURCE_KIND, AgentArtifact.id.in_(passage_ids),
        AgentStep.run_id == row.id, AgentStep.kind == 'tool', AgentStep.state == 'ready',
        AgentStep.name.in_(('read_authority', 'read_sources')))
    highest_read, stay_dockets = {}, set()
    for artifact, step in saved:
        from backend.util.research_follow_up import returned_authority
        if not returned_authority(step, json.loads(step.result_json or '{}')):
            continue
        if not _returned_passage(json.loads(step.result_json or '{}'), artifact.id):
            continue
        passage = json.loads(artifact.content_json)
        identity = docket_identity_for_passage(passage)
        if identity and passage.get('start') == 0 and _STAY_RULING.search(passage['text'][:4000]):
            stay_dockets.add(identity[:2])
        read_entry = identity or docket_identity_for_passage(passage, allow_url_only=True)
        if read_entry is not None:
            court, docket, entry = read_entry
            group = (court, docket)
            highest_read[group] = max(entry, highest_read.get(group, 0))
    return highest_read, stay_dockets


def _returned_passage(result, artifact_id):
    return (artifact_id and result.get('read_status') == 'passage_returned'
            and result.get('passage_artifact_id') == artifact_id and not result.get('error'))


def observe(row, step):
    """Open one narrowly linked docket question once both tool results exist."""
    if step.name not in {'search_legal_sources', 'read_authority', 'read_sources'} or step.state != 'ready':
        return
    result = json.loads(step.result_json or '{}')
    if step.name == 'read_sources':
        from backend.util.research_follow_up import returned_authority
        if not returned_authority(step, result):
            return
    if (result.get('error') or not result.get('research_id')
            or (step.name == 'read_authority' and not _returned_passage(result, result.get('passage_artifact_id')))):
        return
    saved = AgentArtifact.query.filter_by(id=result['research_id'], run_id=row.id, step_id=step.id,
                                          kind=RESEARCH_KIND).first()
    if saved is None:
        return
    record = json.loads(saved.content_json)
    sources = record.get('sources') or []
    candidates = [(identity, source) for source in sources
                  if (identity := docket_identity_for_source(source)) and source.get('id')]
    if not candidates or not _recorded_audit(row, record):
        return
    highest_read, stay_dockets = _read_entries(row, sources)
    if not stay_dockets:
        return

    from backend.util import research_follow_up

    # Search observations keep the concrete source IDs tied to this research.
    observed = {source_id for query in record.get('queries') or []
                for source_id in query.get('source_ids') or []}
    leads = {}
    for (court, docket, entry), source in candidates:
        group = (court, docket)
        group_key = f'federal-docket:{court}:{docket}'
        if (group not in stay_dockets or source['id'] not in observed
                or entry <= highest_read[group]):
            continue
        previous = leads.get(group_key)
        if previous is None or entry > previous[0]:
            leads[group_key] = (entry, source, docket)
    for group_key, (entry, source, docket) in leads.items():
        research_follow_up.open_automatic(
            row, step, key=f'{group_key}:{entry}', group_key=group_key, order=entry,
            question=f'What does Document {entry} in docket {docket} establish about the appeal?',
            consequence='This filing may change how the deliverable describes the appellate disposition after the stay ruling.',
            source_artifact_id=saved.id, source_id=source['id'])
