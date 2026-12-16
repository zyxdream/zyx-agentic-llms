"""Local-only text extraction for generated/downloaded deliverables.

Never invokes configured OCR or paid providers. Unsupported or partially
readable formats keep explicit extraction gaps instead of claiming complete text.
"""
import copy
from pathlib import Path
from zipfile import ZipFile

from backend.util.python_execution import MAX_OUTPUT_BYTES


def _pick(value, fields):
    return {key: copy.deepcopy(value[key]) for key in fields if key in value}


def extract_generated_file(path, filename, *, max_bytes=MAX_OUTPUT_BYTES):
    """Return readable fields for local bytes under an explicit size bound."""
    from backend.util.attachment_parser import manifest_from_blocks, parse_attachment, _pdf_native
    from backend.util.spreadsheet_ingestion import parse_spreadsheet

    path = Path(path)
    suffix = Path(filename).suffix.lower()
    if path.stat().st_size > max_bytes:
        raise ValueError('Generated file exceeds the local output-size limit.')
    if suffix in ('.xlsx', '.docx'):
        with ZipFile(path) as archive:
            if sum(item.file_size for item in archive.infolist()) > max_bytes:
                raise ValueError('Generated archive exceeds the expanded output-size limit.')
    if suffix in ('.xlsx', '.csv'):
        items, profile, outcomes, gaps = parse_spreadsheet(path, filename)
        manifest = manifest_from_blocks(items, outcomes=outcomes, gaps=gaps)
        manifest['spreadsheet'] = profile
    elif suffix in ('.docx', '.txt'):
        # These parser branches are local and do not invoke OCR or a provider.
        manifest = parse_attachment(path, filename)
    elif suffix in ('.json', '.md', '.tsv'):
        text = path.read_bytes().decode('utf-8-sig')
        manifest = manifest_from_blocks([{'text': text}], separator='', preserve_empty=True)
    elif suffix == '.pdf':
        import fitz
        items, outcomes, gaps, pages = [], [], [], []
        size = 0
        with fitz.open(path) as pdf:
            if pdf.is_encrypted:
                raise ValueError('Encrypted PDF has no authorized readable text.')
            for index, page in enumerate(pdf):
                page_items = _pdf_native(page)
                size += sum(len(item['text'].encode('utf-8')) for item in page_items)
                if size > max_bytes:
                    raise ValueError('Extracted PDF text exceeds the local output-size limit.')
                native = ''.join(item['text'] for item in page_items)
                visual = bool(page.get_images(full=True)) or bool(page.get_drawings())
                if visual:
                    gaps.append({'code': 'visual_content_not_read', 'page': index + 1,
                                 'message': 'Images/drawings were not interpreted; no OCR was performed.'})
                if not native.strip() and visual:
                    gaps.append({'code': 'no_native_text', 'page': index + 1,
                                 'message': 'No native text; this page requires a separate visual review.'})
                items.extend(page_items)
                outcomes.append({'page': index + 1, 'status': 'partial' if visual else 'native'})
                pages.append({'page': index + 1, 'page_label': page.get_label()})
        manifest = manifest_from_blocks(items, outcomes=outcomes, gaps=gaps)
        manifest['structure'] = {'pages': pages}
    else:
        return {'text': None, 'extraction': {'status': 'unavailable', 'gaps': [{
            'code': 'unsupported_generated_file',
            'message': 'No local readable-text extractor is available for this format.'}]}}
    if len(manifest['text'].encode('utf-8')) > max_bytes:
        raise ValueError('Extracted text exceeds the local output-size limit.')
    return _pick(manifest, ('text', 'blocks', 'structure', 'extraction', 'spreadsheet',
                            'source_format', 'parsed_hash', 'serialization'))
