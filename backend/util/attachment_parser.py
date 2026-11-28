"""Loss-preserving attachment text and explicit extraction coverage.

This deliberately does not use the complaint parser's header/number cleanup.
All offsets refer to the exact canonical text returned here, not rendered pages.
"""
from __future__ import annotations

import hashlib
from io import BytesIO
from pathlib import Path
import re
import subprocess
from zipfile import ZipFile

PARSER_VERSION = 'attachment-blocks-v4'


class WorkPending(Exception):
    """A bounded unit finished; continue from durable checkpoints in another task."""


def fingerprint(value):
    import json
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def normalized_extraction(extraction):
    """Read historical vector warnings without rewriting published artifacts.

    A PDF drawing can be a border or rule beside perfectly readable text.
    Only this old, specific warning is discarded; OCR failures and unknown
    original coverage still qualify what the assistant can claim.
    """
    extraction = dict(extraction or {})
    gaps, vector_pages = [], set()
    for gap in extraction.get('gaps', []):
        if (gap.get('code') == 'visual_content'
                and gap.get('message') == 'Vector graphics are not interpreted; native text is retained.'):
            vector_pages.add(gap.get('page'))
        else:
            gaps.append(gap)
    if not vector_pages:
        return extraction
    remaining_pages = {gap.get('page') for gap in gaps}
    extraction['outcomes'] = [
        {**outcome, 'status': 'native'}
        if outcome.get('status') == 'partial' and outcome.get('page') in vector_pages - remaining_pages
        else outcome for outcome in extraction.get('outcomes', [])]
    extraction['gaps'] = gaps
    if not gaps and extraction.get('status') == 'partial':
        extraction['status'] = 'complete'
    extraction.pop('gap_fingerprint', None)
    extraction['gap_fingerprint'] = fingerprint(extraction) if gaps else None
    return extraction


def normalized_coverage(coverage):
    return {**coverage, 'extraction': normalized_extraction(coverage.get('extraction'))}


def extraction_warning(extraction):
    extraction = normalized_extraction(extraction)
    if extraction.get('status') in {'partial', 'unverified'}:
        return 'Some original content could not be read or its extraction could not be verified. Available text will be used.'
    return None


def manifest_from_blocks(items, *, outcomes=None, gaps=None, verified=True,
                         separator='\n\n', preserve_empty=False):
    blocks, parts, separators, offset, heading_stack, previous_part = [], [], [], 0, [], None
    for item in items:
        material = item.get('text', '')
        if not preserve_empty and not material.strip():
            continue
        if item.get('part') != previous_part:
            heading_stack = []
            previous_part = item.get('part')
        before = item.get('separator_before', separator)
        if blocks and before:
            separators.append({'start': offset, 'end': offset + len(before)})
            parts.append(before)
            offset += len(before)
        heading = item.get('heading')
        if heading:
            level = max(1, min(9, item.get('level', 1)))
            heading_stack = [(rank, title) for rank, title in heading_stack if rank < level]
            heading_stack.append((level, heading))
        block = {k: v for k, v in item.items() if k != 'text'}
        block.update(id=f'b{len(blocks) + 1:06d}', start=offset, end=offset + len(material),
                     heading_path=[title for _, title in heading_stack])
        blocks.append(block)
        parts.append(material)
        offset += len(material)
    text = ''.join(parts)
    gaps = list(gaps or [])
    if not verified:
        gaps.append({'code': 'original_coverage_unverified',
                     'message': 'Original extraction completeness cannot be verified.'})
    extraction = {'status': 'partial' if gaps and verified else 'unverified' if not verified else 'complete',
                  'outcomes': outcomes or [], 'gaps': gaps}
    extraction['gap_fingerprint'] = fingerprint(extraction) if gaps else None
    manifest = {'parser_version': PARSER_VERSION, 'text': text, 'blocks': blocks,
                'parsed_hash': hashlib.sha256(text.encode()).hexdigest(), 'extraction': extraction}
    if preserve_empty or separator != '\n\n':
        manifest['serialization'] = {'separator': separator, 'synthetic_separators': separators}
    return manifest


def unverified_manifest(text):
    return manifest_from_blocks([{'text': text, 'location': 'Previously extracted text'}], verified=False)


def search_chunks(text, target_tokens=800):
    """Index exact contiguous source ranges without tokenizing a giant paragraph."""
    import tiktoken
    if not text or not text.strip():
        return []
    encoder = tiktoken.get_encoding('cl100k_base')
    result, start = [], 0
    while start < len(text):
        probe_end = min(len(text), start + target_tokens * 4)
        while True:
            tokens = encoder.encode(text[start:probe_end])
            if len(tokens) >= target_tokens or probe_end == len(text):
                break
            probe_end = min(len(text), start + 2 * (probe_end - start))
        take = min(target_tokens, len(tokens))
        while take:
            try:
                material = encoder.decode_bytes(tokens[:take]).decode('utf-8')
                break
            except UnicodeDecodeError:
                take -= 1
        if not take:
            raise ValueError('Cannot find a complete Unicode indexing boundary')
        end = start + len(material)
        if end < len(text):
            lower = len(material) * 3 // 4
            for pattern in (r'\n\s*\n', r'\n', r'(?<=[.;])\s+'):
                boundaries = list(re.finditer(pattern, material[lower:]))
                if boundaries:
                    end = start + lower + boundaries[-1].end()
                    break
        content = text[start:end]
        result.append({'chunk_index': len(result), 'content': content,
                       'token_count': len(encoder.encode(content)), 'char_count': len(content)})
        start = end
    return result


def _paragraphs(text, **location):
    """Partition decoded text without changing a single character.

    These are extraction blocks, not the document's numbered paragraphs. Line
    and nested run offsets are relative to their enclosing block throughout v4.
    """
    result, cursor, line_number = [], 0, 1
    newline = r'(?:\r\n|\r(?!\n)|(?<!\r)\n)'
    for match in re.finditer(newline + r'[\t ]*' + newline, text):
        end = match.end()
        material = text[cursor:end]
        count = len(material.splitlines(keepends=True))
        result.append({'text': material, 'extraction_index': len(result) + 1,
                       'line_start': line_number, 'line_end': line_number + count - 1, **location})
        cursor, line_number = end, line_number + count
    if cursor < len(text):
        material = text[cursor:]
        result.append({'text': material, 'extraction_index': len(result) + 1,
                       'line_start': line_number,
                       'line_end': line_number + len(material.splitlines(keepends=True)) - 1, **location})
    for item in result:
        start = 0
        item['lines'] = []
        for number, line in enumerate(item['text'].splitlines(keepends=True), item['line_start']):
            item['lines'].append({'number': number, 'start': start, 'end': start + len(line)})
            start += len(line)
    return result


def _ocr(image_bytes):
    from backend.constants import PDF_OCR_BACKEND
    if PDF_OCR_BACKEND == 'cloud':
        from backend.util.aws_textract import detect_text_structure_from_image_bytes
        return detect_text_structure_from_image_bytes(image_bytes)
    from PIL import Image
    import pytesseract
    image = Image.open(BytesIO(image_bytes))
    data = pytesseract.image_to_data(image, output_type=pytesseract.Output.DICT, timeout=60)
    lines = []
    for i, word in enumerate(data['text']):
        if not word.strip():
            continue
        key = [data[k][i] for k in ('page_num', 'block_num', 'par_num', 'line_num')]
        if not lines or lines[-1]['key'] != key:
            lines.append({'key': key, 'words': []})
        confidence = float(data['conf'][i])
        lines[-1]['words'].append({'text': word,
            'bbox': [data['left'][i], data['top'][i],
                     data['left'][i] + data['width'][i], data['top'][i] + data['height'][i]],
            'confidence': confidence if confidence >= 0 else None})
    for line in lines:
        line['text'] = ' '.join(word['text'] for word in line['words'])
    return {'text': '\n'.join(line['text'] for line in lines), 'lines': lines,
            'method': 'tesseract', 'coordinate_space': 'image_pixels',
            'width': image.width, 'height': image.height, 'synthetic_word_separator': ' '}


def _pdf_native(page):
    """Serialize native spans; retain layout without interpreting its meaning."""
    items = []
    # PyMuPDF's sort is geometric, not a claim about semantic reading order.
    import fitz
    for block in page.get_text('dict', sort=True, flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)['blocks']:
        if block['type'] != 0:
            continue  # Never retain embedded image bytes in a JSON manifest.
        parts, lines, offset = [], [], 0
        for line in block['lines']:
            spans, start = [], offset
            for span in line['spans']:
                text = span['text']
                spans.append({k: span[k] for k in ('bbox', 'font', 'size', 'flags', 'color') if k in span} |
                             {'start': offset, 'end': offset + len(text)})
                parts.append(text)
                offset += len(text)
            parts.append('\n')
            lines.append({'start': start, 'end': offset, 'bbox': line['bbox'],
                          'direction': line['dir'], 'writing_mode': line['wmode'], 'spans': spans})
            offset += 1
        items.append({'text': ''.join(parts), 'page': page.number + 1, 'origin': 'native',
                      'extraction_index': len(items) + 1, 'extractor_block_index': block['number'],
                      'bbox': block['bbox'], 'lines': lines, 'synthetic_line_separator': '\n'})
    return items


def parse_attachment(path, filename=None, checkpoint=None, *, max_units=None):
    filename = filename or Path(path).name
    suffix = Path(filename).suffix.lower()
    outcomes, gaps, items = [], [], []
    structure = {'offset_basis': 'nested ranges are relative to their containing block'}
    separator, preserve_empty = '', True
    units = 0

    def unit(key, work):
        nonlocal units
        saved = checkpoint(key) if checkpoint else None
        if saved is not None:
            return saved
        if max_units is not None and units >= max_units:
            raise WorkPending()
        result = work()
        if checkpoint:
            checkpoint(key, {**result, '_kind': 'parse'})
        units += 1
        return result

    if suffix in {'.xlsx', '.csv'}:
        from backend.util.spreadsheet_ingestion import parse_spreadsheet, VERSION as SPREADSHEET_VERSION
        saved = unit(f'parse:{SPREADSHEET_VERSION}',
                     lambda: dict(zip(('items', 'spreadsheet', 'outcomes', 'gaps'),
                                      parse_spreadsheet(path, filename))))
        manifest = manifest_from_blocks(saved['items'], outcomes=saved['outcomes'], gaps=saved['gaps'])
        manifest['parser_version'] = SPREADSHEET_VERSION
        manifest['spreadsheet'] = saved['spreadsheet']
        return manifest
    if suffix == '.pdf':
        import fitz
        with fitz.open(path) as pdf:
            if not pdf.page_count:
                raise ValueError('PDF has no pages')
            for number in range(pdf.page_count):
                def read_page():
                    page = pdf[number]
                    page_items = _pdf_native(page)
                    native = ''.join(item['text'] for item in page_items)
                    page_structure = {'page': number + 1, 'width': page.rect.width,
                        'height': page.rect.height, 'rotation': page.rotation,
                        'page_label': page.get_label(), 'coordinate_space': 'unrotated_page_points',
                        'canonical_order': 'extractor_geometric_sort',
                        'reading_order_verified': False}
                    images = bool(page.get_images(full=True))
                    drawings = bool(page.get_drawings())
                    page_gaps = []
                    status = 'native'
                    if not native.strip() and not images and not drawings:
                        status = 'verified_blank'
                    elif images or not native.strip():
                        try:
                            data = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False).tobytes('png')
                            ocr = _ocr(data)
                            if isinstance(ocr, str):
                                ocr = {'text': ocr, 'method': 'configured_ocr',
                                       'limitations': ['Coordinates and confidence unavailable.']}
                            if not ocr.get('text', '').strip():
                                raise ValueError('OCR produced no readable text')
                            if native.strip():
                                page_structure['ocr_alternative'] = ocr
                                status = 'partial'
                                page_gaps.append({'code': 'mixed_ocr_unmerged', 'page': number + 1,
                                    'message': 'Native text is canonical; OCR is retained separately. Additional image text has not been merged or reviewed.'})
                            else:
                                page_items = _paragraphs(ocr['text'], page=number + 1, origin='ocr')
                                page_structure['ocr'] = {k: v for k, v in ocr.items() if k != 'text'}
                                status = 'ocr'
                            if images:
                                page_gaps.append({'code': 'visual_content', 'page': number + 1,
                                    'message': 'Image text was OCR processed; non-text visual content is not interpreted.'})
                        except Exception:
                            status = 'unreadable' if not native.strip() else 'partial'
                            page_gaps.append({'code': 'ocr_unreadable', 'page': number + 1,
                                              'message': 'Some content on this page could not be read.'})
                    return {'items': page_items, 'outcome': {'page': number + 1, 'status': status},
                            'structure': page_structure, 'gaps': page_gaps}
                saved = unit(f'parse:{PARSER_VERSION}:page:{number}', read_page)
                page_items = [dict(item) for item in saved['items']]
                if page_items and items:
                    page_items[0]['separator_before'] = '\n\n'
                items.extend(page_items); outcomes.append(saved['outcome']); gaps.extend(saved['gaps'])
                structure.setdefault('pages', []).append(saved['structure'])
    elif suffix == '.docx':
        from backend.util.docx_structure import WordStructure
        separator = '\n\n'
        with ZipFile(path) as archive:
            names = archive.namelist()
            parts = ['word/document.xml'] + sorted(name for name in names if re.match(
                r'word/(?:footnotes|endnotes|comments|header\d*|footer\d*)\.xml$', name))
            reader = WordStructure(archive)
            for name in parts:
                items.extend(reader.parse_part(name, gaps))
            structure.update(reader.metadata())
            for name in names:
                if name.startswith(('word/media/', 'word/embeddings/')):
                    gaps.append({'code': 'embedded_content', 'part': name,
                                 'message': 'Embedded visual/object content needs review.'})
        outcomes = [{'part': name, 'status': 'native'} for name in parts]
    elif suffix == '.doc':
        result = subprocess.run(['antiword', str(path)], capture_output=True, check=True, timeout=120)
        items = _paragraphs(result.stdout.decode('utf-8'), origin='antiword')
        manifest = manifest_from_blocks(items, verified=False, separator='', preserve_empty=True)
        manifest.update(source_format='doc', structure={**structure, 'method': 'antiword',
            'limitations': ['Legacy DOC layout and structural fidelity are unverified.']})
        return manifest
    elif suffix == '.txt':
        raw = Path(path).read_bytes()
        try:
            import codecs
            # BOMs are encoded evidence, not a guess based on text appearance.
            encoding = next((name for marker, name in (
                (codecs.BOM_UTF32_LE, 'utf-32'), (codecs.BOM_UTF32_BE, 'utf-32'),
                (codecs.BOM_UTF16_LE, 'utf-16'), (codecs.BOM_UTF16_BE, 'utf-16'),
                (codecs.BOM_UTF8, 'utf-8-sig')) if raw.startswith(marker)), 'utf-8')
            text = raw.decode(encoding)
            structure.update(encoding=encoding, byte_order_mark=encoding != 'utf-8')
        except UnicodeDecodeError:
            text = raw.decode('cp1252')
            structure.update(encoding='cp1252', encoding_assumed=True)
            gaps.append({'code': 'encoding_assumed', 'message': 'Text encoding was inferred as Windows-1252.'})
        items = _paragraphs(text, origin='text')
    else:
        raise ValueError('Unsupported attachment format')
    manifest = manifest_from_blocks(items, outcomes=outcomes, gaps=gaps,
                                    separator=separator, preserve_empty=preserve_empty)
    manifest.update(source_format=suffix[1:], structure=structure)
    if suffix == '.pdf':
        for page in structure['pages']:
            blocks = [b for b in manifest['blocks'] if b['page'] == page['page']]
            page['block_ids'] = [b['id'] for b in blocks]
            if blocks:
                page['start'], page['end'] = blocks[0]['start'], blocks[-1]['end']
    return manifest
