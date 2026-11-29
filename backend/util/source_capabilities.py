"""Describe addressable saved structure, without interpreting source wording."""

KINDS = ('pdf_page', 'page_label', 'document_paragraph', 'heading', 'block', 'docx_table')


def location_capabilities(manifest):
    blocks = [b for b in manifest.get('blocks', []) if b.get('end', 0) > b.get('start', 0)]
    structure = manifest.get('structure') or {}
    source_format = manifest.get('source_format')
    # Older inferred headings/extraction paragraph indexes are not native labels.
    known = (manifest.get('parser_version') == 'attachment-blocks-v4' and bool(source_format)) or bool(manifest.get('spreadsheet'))
    partial = (manifest.get('extraction') or {}).get('status') != 'complete'
    numbered = [b.get('numbering') for b in blocks if b.get('numbering')]
    pages = {b['page'] for b in blocks if b.get('page') is not None}
    table_ids = {b.get('table_id') for b in blocks}
    counts = {
        'pdf_page': len(pages),
        'page_label': sum(bool(p.get('page_label')) and p.get('page') in pages
                          for p in structure.get('pages', [])),
        'document_paragraph': sum(n.get('status') == 'resolved' and n.get('label') is not None for n in numbered),
        'heading': sum(bool(b.get('heading')) for b in blocks) if source_format == 'docx' else 0,
        'block': len(blocks),
        'docx_table': len({t['id'] for t in structure.get('tables', [])
                           if t['id'] in table_ids}),
    }
    uncertain_numbering = any(n.get('status') != 'resolved' for n in numbered)
    result = {}
    for kind, count in counts.items():
        uncertain = partial or (kind == 'document_paragraph' and uncertain_numbering)
        if count:
            result[kind] = {'status': 'partial' if uncertain else 'available', 'count': count}
        elif kind == 'document_paragraph' and uncertain_numbering:
            result[kind] = {'status': 'partial', 'count': 0}
        else:
            result[kind] = {'status': 'unavailable' if known else 'unknown'}
    return result
