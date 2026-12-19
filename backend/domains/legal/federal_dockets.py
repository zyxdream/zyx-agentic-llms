"""Read-only, bounded lookups of existing CourtListener federal archive records.

Entry metadata is navigation, not the contents of a filing. All document reading
continues through read_authority and its existing saved-passage infrastructure.
"""
from __future__ import annotations

import copy
import hashlib
import re
from urllib.parse import parse_qs, urljoin, urlsplit

import requests

from backend.domains.legal import authority_sources as client


SOURCE_TYPE = 'courtlistener_docket_document'
PAGE_SIZE = 20


def _resource_id(value, collection):
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    if isinstance(value, str):
        if value.isdigit() and int(value) > 0:
            return int(value)
        parsed = urlsplit(value)
        match = re.fullmatch(rf'/api/rest/v4/{re.escape(collection)}/([1-9][0-9]*)/', parsed.path)
        if (parsed.scheme == 'https' and parsed.netloc == 'www.courtlistener.com'
                and not parsed.query and not parsed.fragment and match):
            return int(match[1])
    raise client.SourceUnavailable(f'CourtListener returned an invalid {collection} reference.')


def _court_id(value):
    if isinstance(value, str) and re.fullmatch(r'[a-z0-9][a-z0-9-]{0,31}', value):
        return value
    parsed = urlsplit(value if isinstance(value, str) else '')
    match = re.fullmatch(r'/api/rest/v4/courts/([a-z0-9-]+)/', parsed.path)
    if parsed.scheme == 'https' and parsed.netloc == 'www.courtlistener.com' and match:
        return match[1]
    raise client.SourceUnavailable('CourtListener returned an invalid court reference.')


def _public_link(value, fallback):
    url = urljoin(client.PUBLIC_BASE, value or fallback)
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or parsed.netloc != 'www.courtlistener.com'
            or parsed.username or parsed.password):
        raise client.SourceUnavailable('CourtListener returned a record link outside its site.')
    return url


def _page(payload):
    if (not isinstance(payload, dict) or not isinstance(payload.get('results'), list)
            or any(not isinstance(row, dict) for row in payload['results'])):
        raise client.SourceUnavailable('CourtListener returned an unreadable archive page.')
    if len(payload['results']) > PAGE_SIZE:
        raise client.SourceUnavailable('CourtListener exceeded the requested archive page size.')
    return payload['results']


def _next_target(payload, path, target):
    if not payload.get('next'):
        return None
    if not isinstance(payload['next'], str):
        raise client.SourceUnavailable('CourtListener returned an invalid archive continuation.')
    parsed = urlsplit(urljoin(client.API_BASE, payload['next']))
    values = parse_qs(parsed.query)
    cursor = values.get('cursor', [])
    pages = values.get('page', [])
    if (parsed.scheme != 'https' or parsed.netloc != 'www.courtlistener.com'
            or parsed.path != '/api/rest/v4/' + path or parsed.fragment
            or not ((len(cursor) == 1 and cursor[0] and not pages)
                    or (len(pages) == 1 and pages[0].isdigit() and int(pages[0]) > 1 and not cursor))):
        raise client.SourceUnavailable('CourtListener returned an unsupported archive continuation.')
    # Rebuild requests on fixed endpoints. Never follow a next URL with our token.
    return {**target, 'cursor': cursor[0] if cursor else 'page:' + pages[0]}


def _continuation_params(token):
    # Date-based sorting uses numbered pages; the tool still exposes one opaque
    # continuation field rather than confusing this with opinion-search page.
    if token is None:
        return {}
    if token.startswith('page:'):
        if not re.fullmatch(r'page:[1-9][0-9]*', token):
            raise ValueError('Copy the returned continuation rather than constructing a page token.')
        return {'page': int(token[5:])}
    return {'cursor': token}


def _case(row):
    if not isinstance(row, dict):
        raise client.SourceUnavailable('CourtListener returned unreadable docket metadata.')
    identifier = client._identifier(row.get('id'))
    return {'docket_id': identifier, 'court_id': _court_id(row.get('court')),
            'docket_number': row.get('docket_number'),
            'case_name': row.get('case_name') or row.get('case_name_full') or '',
            'date_filed': row.get('date_filed'),
            'url': _public_link(row.get('absolute_url'), f'/docket/{identifier}/')}


def normalize_document(docket, entry, document, *, collection='pacer'):
    """Preserve source-specific IDs, including future mixed non-PACER results."""
    uid = document.get('uid')
    native_id = document.get('id')
    if uid is not None:
        if not isinstance(uid, str) or not re.fullmatch(r'[a-z][a-z0-9_]*_[1-9][0-9]*', uid):
            raise client.SourceUnavailable('CourtListener returned an invalid document uid.')
        collection, _, identifier = uid.rpartition('_')
        native_id = int(identifier)
        if document.get('id') is not None and document['id'] != native_id:
            raise client.SourceUnavailable('CourtListener returned conflicting document identifiers.')
    else:
        native_id = client._identifier(native_id)
    endpoint = {'pacer': 'recap-documents', 'scotus': 'scotus-documents'}.get(collection)
    resource = f'{client.API_BASE}{endpoint}/{native_id}/' if endpoint else None
    entry_id = (entry.get('id') or document.get('docket_entry_id')) if collection == 'pacer' else document.get('docket_entry_id')
    entry_uid = document.get('docket_entry_uid') or entry.get('uid')
    if collection == 'pacer':
        entry_id = client._identifier(entry_id)
        if document.get('docket_entry') is not None and _resource_id(
                document['docket_entry'], 'docket-entries') != entry_id:
            raise client.SourceUnavailable('The document belongs to another docket entry.')
    reference = {
        'collection': collection, 'document_id': native_id, 'uid': uid,
        'docket_entry_uid': entry_uid, 'docket_id': docket['docket_id'],
        'docket_entry_id': entry_id, 'entry_number': entry.get('entry_number'),
        'document_number': document.get('document_number'),
        'attachment_number': document.get('attachment_number'),
        'date_filed': entry.get('date_filed'), 'description': entry.get('description') or '',
        'document_description': document.get('description') or '',
        'pacer_doc_id': document.get('pacer_doc_id'), 'resource_uri': resource,
    }
    url = _public_link(document.get('absolute_url'), resource or docket['url'])
    supported = collection == 'pacer'
    return {'type': SOURCE_TYPE, 'provider': 'recap', 'url': url, 'viewer_url': url,
            'title': (f"{docket['case_name']} — {docket['docket_number']} — entry "
                      f"{reference['entry_number']}, attachment {reference['attachment_number']} "
                      f"({reference['document_description'] or 'document'})"),
            'case_name': docket['case_name'], 'court': docket['court_id'],
            'docket_number': docket['docket_number'], 'date': entry.get('date_filed'),
            'docket_document': reference, 'is_available': document.get('is_available'),
            'reader_supported': supported,
            **({'limitation': 'This source collection has no enabled reader; do not use PACER endpoints.'}
               if not supported else {})}


def lookup(target, *, check_execution=None):
    """Return one metadata page. Never purchase PACER data or read filing bodies."""
    target = target.model_dump() if hasattr(target, 'model_dump') else copy.deepcopy(target)
    result = {'results': [], 'entries': [], 'docket_candidates': [], 'unsupported_sources': [],
              'archive_responses': [], 'docket_target': target, 'next_docket_target': None,
              'has_more': False, 'error': None, 'retrieved_at': client._now()}

    def finish(outcome, message):
        result.update(outcome=outcome, message=message)
        return result

    def get(path, params=None):
        payload, digest = client._api_json('GET', path, params=params, check_execution=check_execution)
        result['archive_responses'].append({'path': path, 'params': params,
                                            'sha256': digest, 'payload': copy.deepcopy(payload)})
        return payload

    try:
        client._check(check_execution)
        if target['court_id'] == 'scotus':
            return finish('unsupported_source', 'Supreme Court retrieval is deferred; use a permitted official web source.')
        court = get(f"courts/{target['court_id']}/")
        if not isinstance(court, dict) or court.get('id') != target['court_id']:
            raise client.SourceUnavailable('CourtListener returned another court.')
        if not str(court.get('jurisdiction') or '').startswith('F'):
            return finish('unsupported_source', 'State-court retrieval uses separate existing routes.')
        docket_id = target.get('docket_id')
        if docket_id is not None:
            payload = get(f'dockets/{docket_id}/')
            rows = [payload]
        else:
            params = {'court': target['court_id'], 'docket_number': target['docket_number'], 'page_size': PAGE_SIZE}
            params.update(_continuation_params(target.get('cursor')))
            payload = get('dockets/', params)
            rows = _page(payload)
            result['next_docket_target'] = _next_target(payload, 'dockets/', target)
            result['has_more'] = result['next_docket_target'] is not None
        cases = [_case(row) for row in rows]
        result['docket_candidates'] = cases
        number = target['docket_number'].strip().casefold()
        matches = [case for case in cases if case['court_id'] == target['court_id']
                   and str(case['docket_number'] or '').strip().casefold() == number
                   and (docket_id is None or case['docket_id'] == docket_id)]
        if len(matches) != 1 or result['has_more']:
            return finish('selection_required' if cases else 'not_found_in_archive',
                          'Select a matching returned docket or continue the bounded lookup; no case was silently selected.'
                          if cases else 'No matching case was returned in this archive page; this does not establish absence.')
        docket = matches[0]
        result['selected_docket'] = docket
        selected = {**target, 'docket_id': docket['docket_id']}
        params = {'docket': docket['docket_id'], 'page_size': PAGE_SIZE, 'order_by': '-date_filed,-entry_number',
                  'omit': 'recap_documents__plain_text'}
        if target.get('entry_number') is not None:
            params['entry_number'] = target['entry_number']
        if docket_id is not None and target.get('cursor'):
            params.update(_continuation_params(target['cursor']))
        payload = get('docket-entries/', params)
        rows = _page(payload)
        result['next_docket_target'] = _next_target(payload, 'docket-entries/', selected)
        result['has_more'] = result['next_docket_target'] is not None
        for entry in rows:
            if _resource_id(entry.get('docket'), 'dockets') != docket['docket_id']:
                raise client.SourceUnavailable('CourtListener returned an entry from another docket.')
            if target.get('entry_number') is not None and entry.get('entry_number') != target['entry_number']:
                continue
            result['entries'].append({key: entry.get(key) for key in ('id', 'entry_number', 'date_filed', 'description')})
            for key, collection in (('recap_documents', 'pacer'), ('scotus_documents', 'scotus')):
                documents = entry.get(key) or []
                if not isinstance(documents, list):
                    raise client.SourceUnavailable('CourtListener returned unreadable document choices.')
                for document in documents:
                    if not isinstance(document, dict):
                        raise client.SourceUnavailable('CourtListener returned an unreadable document choice.')
                    if (target.get('attachment_number') is not None
                            and document.get('attachment_number') != target['attachment_number']):
                        continue
                    source = normalize_document(docket, entry, document, collection=collection)
                    result['results' if source['reader_supported'] else 'unsupported_sources'].append(source)
        if not result['entries']:
            return finish('not_found_in_archive', 'No matching entry was returned in this archive page; this does not establish absence.')
        if not result['results']:
            return finish('unsupported_source' if result['unsupported_sources'] else 'metadata_only',
                          'Entry metadata was returned, but no supported document choice was available.')
        return finish('entry_found' if any(row.get('is_available') for row in result['results']) else 'metadata_only',
                      'Entry metadata and document choices were returned; filing contents remain unread.')
    except (requests.RequestException, client.SourceUnavailable) as exc:
        result.update(error=str(exc), http_status=getattr(exc, 'http_status', None),
                      retry_after=getattr(exc, 'retry_after', None),
                      error_code=getattr(exc, 'error_code', None) or 'archive_retrieval_failed',
                      retryable=isinstance(exc, (requests.Timeout, requests.ConnectionError))
                      or getattr(exc, 'http_status', None) in {429, 500, 502, 503, 504})
        # Partial metadata remains saved, but a failed lookup cannot advertise
        # document choices as a completed successful operation.
        result['results'] = []
        return finish('retrieval_failed', 'Archive retrieval failed; inspect the retained status before retrying or using another permitted source.')


def fetch_document(source, *, check_execution=None):
    """Read one selected archived filing with no PACER purchase or refresh."""
    reference = source.get('docket_document') or {}
    if reference.get('collection') != 'pacer':
        raise client.SourceUnavailable('This source collection has no enabled reader; do not use PACER endpoints.',
                                       error_code='unsupported_source_type')
    identifier = client._identifier(reference.get('document_id'))
    entry_id = client._identifier(reference.get('docket_entry_id'))
    path = f'recap-documents/{identifier}/'
    payload, digest = client._api_json('GET', path, check_execution=check_execution)
    # The actual RECAP serializer omits docket_entry. The saved original lookup
    # established membership through entry.recap_documents; fetching that exact
    # document ID preserves it. If a parent is returned, it must also agree.
    if (not isinstance(payload, dict) or payload.get('id') != identifier
            or (payload.get('docket_entry') is not None
                and _resource_id(payload['docket_entry'], 'docket-entries') != entry_id)):
        raise client.SourceUnavailable('The selected document does not match its saved entry identity.')
    result = {'status': 'read', 'url': source['url'], 'requested_url': source['url'],
              'retrieval_url': client.API_BASE + path, 'title': source.get('title') or '',
              'docket_document': copy.deepcopy(reference), 'document_metadata_sha256': digest,
              'opinion_id': None, 'opinion_type': None, 'retrieved_at': client._now(), 'error': None}
    local = payload.get('filepath_local')
    if payload.get('is_available') and isinstance(local, str) and local.strip():
        download_url = urljoin('https://storage.courtlistener.com/', local)
        parsed = urlsplit(download_url)
        if parsed.scheme != 'https' or parsed.netloc != 'storage.courtlistener.com':
            raise client.SourceUnavailable('The archive file path is outside CourtListener storage.')
        url, body, content_type = client._download(download_url, check_execution)
        if content_type != 'application/pdf' and not body.startswith(b'%PDF-'):
            raise client.SourceUnavailable('The archived filing did not return a PDF.')
        text, blocks, empty = client._pdf_text(body, check_execution)
        result.update(text=text, blocks=blocks, content_type='application/pdf', download_url=url,
                      sha256=hashlib.sha256(body).hexdigest(), unreadable_pages=empty, extraction_complete=not empty)
    else:
        text = payload.get('plain_text')
        if not isinstance(text, str) or not text.strip():
            raise client.SourceUnavailable('Only docket metadata is available; no original document text was returned.',
                                           error_code='archive_metadata_only')
        result.update(text=text, blocks=[{'start': 0, 'end': len(text),
                      'location': 'CourtListener extracted document text; PDF pages unavailable'}],
                      content_type='text/plain', sha256=digest, extraction_complete=None,
                      text_field='plain_text')
    client._check(check_execution)
    return client.reject_blocked_source(result)
