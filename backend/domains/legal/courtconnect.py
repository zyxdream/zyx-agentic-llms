"""Delaware CourtConnect's public case reports."""

import re
from urllib.parse import parse_qs, urlencode, urlsplit

from bs4 import BeautifulSoup


HOST = 'courtconnect.courts.delaware.gov'
REPORT = 'ck_public_qry_doct.cp_dktrpt_docket_report'
BASE = f'https://{HOST}/cc/cconnect/'
_CIVIL_NUMBER = re.compile(r'([KNS]?)(\d{2}C-\d{2}-\d{3})')
_CASE_NUMBER = re.compile(r'[A-Z]{0,3}\d{2}[A-Z]-\d{2}-\d{3,6}|CPU\d-\d{2}-\d{6}')
_FILED = re.compile(r'\d{2}-[A-Z]{3}-\d{4}\b')
_TRANSACTION = re.compile(r'\bTRANSACTION ID:\s*(\d+)', re.IGNORECASE)


def candidates(query):
    """Return possible reports for one case number without assuming the county."""
    number = query.strip().upper()
    if not _CASE_NUMBER.fullmatch(number):
        raise ValueError('Supply one Delaware CourtConnect case number, such as N10C-02-044.')
    civil = _CIVIL_NUMBER.fullmatch(number)
    numbers = [number] if not civil or civil[1] else [county + number for county in 'NKS']
    return [{
        'type': 'web', 'provider': 'courtconnect', 'docket_number': value,
        'url': BASE + REPORT + '?' + urlencode({'case_id': value}),
        'title': f'Delaware CourtConnect case report candidate: {value}',
    } for value in numbers]


def page_kind(url):
    parsed = urlsplit(url)
    if parsed.hostname != HOST:
        return None
    endpoint = parsed.path.rsplit('/', 1)[-1]
    if endpoint == REPORT:
        return 'report'
    if endpoint in {'ck_public_qry_main.cp_main_idx', 'ck_public_qry_main.cp_main_srch_options',
                    'ck_public_qry_doct.cp_dktrpt_setup_idx'}:
        return 'navigation'
    return None


def extract_report(body, url):
    """Keep each filing row with its own description, even for shared transactions."""
    case = parse_qs(urlsplit(url).query).get('case_id', [''])[0].upper()
    # The portal omits some closing tags. Use HTML recovery before pairing rows.
    soup = BeautifulSoup(body, 'lxml')
    caption = re.compile(r'^Case ID:\s*' + re.escape(case) + r'\s+-\s+(.+)', re.I)
    header = next(
        (value for row in soup.find_all('tr') if not row.find('table')
         and (value := caption.match(' '.join(row.get_text(' ', strip=True).split())))),
        None,
    )
    if not case or not header:
        raise ValueError('CourtConnect did not return a caption for the requested case number.')
    pieces = [f'Case ID: {case} — {header[1]}']
    blocks = [{'start': 0, 'end': len(pieces[0]), 'location': f'Case {case}, case information'}]

    heading = soup.find('th', string=lambda value: value and value.strip() == 'Filing Date')
    if heading is not None:
        table = heading.find_parent('table')
        pending = None

        def append_entry(filing, description=''):
            if filing is None:
                return
            entry = filing + ('\n' + description if description else '')
            start = blocks[-1]['end'] + 2
            transaction = _TRANSACTION.search(description)
            location = f'Case {case}, {filing[:100]}'
            if transaction:
                location += f', transaction {transaction[1]}'
            pieces.append(entry)
            blocks.append({'start': start, 'end': start + len(entry), 'location': location})

        for row in table.find_all('tr'):
            cells = [' '.join(cell.stripped_strings) for cell in row.find_all('td', recursive=False)]
            if cells and _FILED.match(cells[0]):
                append_entry(pending)
                pending = ' | '.join(cell for cell in cells if cell)
            elif cells and cells[0] == 'Entry:' and pending is not None:
                append_entry(pending, ' '.join(cells[1:]))
                pending = None
        append_entry(pending)

    return f'Delaware CourtConnect case report: {case}', '\n\n'.join(pieces), blocks
