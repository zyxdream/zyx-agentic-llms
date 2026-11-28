"""Source fidelity and native structure; no model or OCR provider requests."""
import copy
import io
import json
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from backend.util import attachment_parser as parser, source_context
from tests.test_document_preparation import app, admit, receive, run


@pytest.mark.parametrize('source', [
    ' \tTITLE\r\n\r\n  23. Keep  two spaces.\n\n\t24. café 漢字 😺.\r\rEnd\t \r\n',
    '\n\n\n', '', 'ALL CAPITALS\nNo heading is encoded.\n',
    '1\r\n2\r\n3\r\n', '\t Leading\n \n\nTrailing \t',
])
def test_txt_exact_decoded_text_and_line_ranges(tmp_path, source):
    path = tmp_path / 'source.txt'
    raw = source.encode('utf-8')
    path.write_bytes(raw)
    manifest = parser.parse_attachment(path)
    assert path.read_bytes() == raw
    assert manifest['text'] == source
    assert manifest['serialization']['synthetic_separators'] == []
    assert ''.join(source[b['start']:b['end']] for b in manifest['blocks']) == source
    decoded_lines = source.splitlines(keepends=True)
    for b in manifest['blocks']:
        assert 'paragraph' not in b and 'heading' not in b
        material = source[b['start']:b['end']]
        for line in b['lines']:
            assert material[line['start']:line['end']] == decoded_lines[line['number'] - 1]
    if source.strip():
        rendered = source_context.format_ranges(manifest, [{'start': 0, 'end': len(source)}], 'D1')
        assert 'extraction block' in rendered and '[D1 paragraph' not in rendered


@pytest.mark.parametrize('raw,encoding,expected', [
    (b'\xef\xbb\xbf  23. Text\r\n', 'utf-8-sig', '  23. Text\r\n'),
    ('“Unchanged” £5\r\n'.encode('cp1252'), 'cp1252', '“Unchanged” £5\r\n'),
    ('23. café\r\n'.encode('utf-16'), 'utf-16', '23. café\r\n'),
    ('24. 漢字\n'.encode('utf-32'), 'utf-32', '24. 漢字\n'),
])
def test_txt_encoding_is_explicit(tmp_path, raw, encoding, expected):
    path = tmp_path / 'encoding.txt'
    path.write_bytes(raw)
    manifest = parser.parse_attachment(path)
    assert manifest['text'] == expected
    assert manifest['structure']['encoding'] == encoding
    assert bool(manifest['extraction']['gaps']) == (encoding == 'cp1252')


def word_file(tmp_path, body, *, styles='', numbering='', extras=None):
    path = tmp_path / 'native.docx'
    ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    ns += ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    with ZipFile(path, 'w') as archive:
        archive.writestr('word/document.xml', f'<w:document {ns}><w:body>{body}</w:body></w:document>')
        archive.writestr('word/styles.xml', f'<w:styles {ns}>{styles}</w:styles>')
        archive.writestr('word/numbering.xml', f'<w:numbering {ns}>{numbering}</w:numbering>')
        for name, content in (extras or {}).items():
            archive.writestr(name, content)
    return path


def paragraph(text, properties=''):
    return f'<w:p><w:pPr>{properties}</w:pPr><w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>'


def numbered(text, num='1', level='0'):
    return paragraph(text, f'<w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="{num}"/></w:numPr>')


def test_docx_native_style_inheritance_and_numbering_without_text_rewriting(tmp_path):
    styles = '''<w:style w:styleId="Base"><w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style>
      <w:style w:styleId="Custom"><w:basedOn w:val="Base"/></w:style>'''
    numbering = '''<w:abstractNum w:abstractNumId="4">
      <w:lvl w:ilvl="0"><w:start w:val="23"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/></w:lvl>
      <w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2"/></w:lvl>
      </w:abstractNum><w:num w:numId="1"><w:abstractNumId w:val="4"/></w:num>
      <w:num w:numId="2"><w:abstractNumId w:val="4"/>
        <w:lvlOverride w:ilvl="0"><w:startOverride w:val="7"/></w:lvlOverride></w:num>'''
    body = (paragraph('Native heading', '<w:pStyle w:val="Custom"/>') + numbered('First')
            + numbered('Second') + numbered('Restart', '2') + numbered('Nested', '1', '1')
            + paragraph('ALL CAPS IS NOT A HEADING'))
    path = word_file(tmp_path, body, styles=styles, numbering=numbering)
    original = path.read_bytes()
    manifest = parser.parse_attachment(path)
    blocks = manifest['blocks']
    assert manifest['text'] == 'Native heading\n\nFirst\n\nSecond\n\nRestart\n\nNested\n\nALL CAPS IS NOT A HEADING'
    assert blocks[0]['style_chain'] == ['Custom', 'Base']
    assert blocks[0]['heading_path'] == ['Native heading']
    assert [b['numbering']['label'] for b in blocks[1:4]] == ['23.', '24.', '7.']
    assert blocks[4]['numbering']['status'] == 'unresolved'
    assert 'heading' not in blocks[5]
    assert all('paragraph' not in b for b in blocks)
    assert path.read_bytes() == original
    assert '4' in manifest['structure']['numbering']['definitions']
    for separator in manifest['serialization']['synthetic_separators']:
        assert manifest['text'][separator['start']:separator['end']] == '\n\n'


def test_docx_nested_tables_notes_links_and_revisions_are_separate_metadata(tmp_path):
    body = '''<w:tbl><w:tblGrid><w:gridCol w:w="100"/><w:gridCol w:w="100"/></w:tblGrid>
      <w:tr><w:tc><w:tcPr><w:gridSpan w:val="2"/><w:vMerge w:val="restart"/></w:tcPr>
      <w:p><w:r><w:t>Outer</w:t></w:r></w:p>
      <w:tbl><w:tr><w:tc><w:p><w:r><w:t>Nested</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
      </w:tc></w:tr><w:tr><w:tc><w:tcPr><w:vMerge/></w:tcPr><w:p/></w:tc></w:tr></w:tbl>
      <w:p><w:r><w:rPr><w:b/></w:rPr><w:t xml:space="preserve">Keep  spaces</w:t><w:tab/></w:r>
      <w:del w:id="1" w:author="Editor"><w:r><w:delText>old</w:delText></w:r></w:del>
      <w:ins w:id="2"><w:r><w:t>new</w:t></w:r></w:ins>
      <w:hyperlink r:id="rId9"><w:r><w:t>Link</w:t></w:r></w:hyperlink>
      <w:r><w:footnoteReference w:id="4"/><w:br w:type="page"/></w:r></w:p>'''
    extras = {
        'word/footnotes.xml': '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:footnote w:id="4">'
                              + paragraph('Footnote condition') + '</w:footnote></w:footnotes>',
        'word/_rels/document.xml.rels': '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId9" Target="https://example.test/policy" TargetMode="External" Type="hyperlink"/></Relationships>',
    }
    manifest = parser.parse_attachment(word_file(tmp_path, body, extras=extras))
    blocks = manifest['blocks']
    assert manifest['text'].count('Nested') == 1
    assert blocks[0]['grid_span'] == 2 and blocks[1]['grid_span'] == 1
    tables, cells = manifest['structure']['tables'], manifest['structure']['cells']
    assert tables[1]['parent_table_id'] == tables[0]['id']
    assert {c['vertical_merge'] for c in cells} >= {'restart', 'continue'}
    block = next(b for b in blocks if b.get('revision') == 'contains_tracked_changes')
    text = manifest['text'][block['start']:block['end']]
    assert text == 'Keep  spaces\toldnewLink\n'
    assert [text[r['start']:r['end']] for r in block['runs'] if r['revisions']] == ['old', 'new']
    link = next(r['hyperlink'] for r in block['runs'] if r['hyperlink'])
    assert link['relationship']['Target'] == 'https://example.test/policy'
    assert any(r['kind'] == 'footnoteReference' and r['id'] == '4' for r in block['references'])
    assert any(b.get('note_id') == '4' for b in blocks)
    assert 'tracked_changes' in {g['code'] for g in manifest['extraction']['gaps']}


def test_docx_field_instructions_and_symbols_are_not_presented_as_visible_words(tmp_path):
    body = '''<w:p><w:r><w:instrText>HYPERLINK "https://example.test"</w:instrText></w:r>
      <w:r><w:t>Visible result</w:t><w:noBreakHyphen/><w:t>unchanged</w:t><w:softHyphen/></w:r>
      <w:r><w:sym w:font="Wingdings" w:char="F0FC"/></w:r></w:p>'''
    manifest = parser.parse_attachment(word_file(tmp_path, body))
    assert manifest['text'] == 'Visible result\u2011unchanged\u00ad'
    references = manifest['blocks'][0]['references']
    assert references[0]['instruction'] == 'HYPERLINK "https://example.test"'
    assert next(r for r in references if r['kind'] == 'sym')['char'] == 'F0FC'
    assert any(g['code'] == 'symbol_font' for g in manifest['extraction']['gaps'])


def test_heading_hierarchy_follows_native_levels_without_inventing_parents(tmp_path):
    body = ''.join(paragraph(title, f'<w:outlineLvl w:val="{level}"/>')
                   for title, level in [('Deep', 8), ('Shallow', 1), ('Child', 3), ('Peer', 1)])
    manifest = parser.parse_attachment(word_file(tmp_path, body))
    assert [b['heading_path'] for b in manifest['blocks']] == [
        ['Deep'], ['Shallow'], ['Shallow', 'Child'], ['Peer']]


def test_docx_deleted_paragraph_mark_is_reported_without_deleting_text(tmp_path):
    body = paragraph('Retained condition', '<w:rPr><w:del w:id="7"/></w:rPr>')
    manifest = parser.parse_attachment(word_file(tmp_path, body))
    assert manifest['text'] == 'Retained condition'
    assert manifest['blocks'][0]['revision'] == 'contains_tracked_changes'
    assert manifest['blocks'][0]['change_markers'] == [{'kind': 'del', 'id': '7'}]
    assert manifest['extraction']['status'] == 'partial'


def pdf_file(tmp_path, *, mixed=False, scanned=False):
    import fitz
    from PIL import Image
    path = tmp_path / 'source.pdf'
    with fitz.open() as pdf:
        page = pdf.new_page()
        if not scanned:
            page.insert_text((300, 100), 'RIGHT 24. Except $5,000.')
            page.insert_text((30, 40), 'LEFT 23. Keep  spaces.')
            pdf.set_page_labels([{'startpage': 0, 'prefix': 'Exhibit-', 'style': 'D', 'firstpagenum': 10}])
        if mixed or scanned:
            data = io.BytesIO()
            Image.new('RGB', (30, 30), 'white').save(data, format='PNG')
            page.insert_image(fitz.Rect(30, 150, 90, 210), stream=data.getvalue())
        pdf.save(path)
    return path


def test_pdf_layout_and_native_order_are_retained_without_heading_inference(tmp_path):
    path = pdf_file(tmp_path)
    raw = path.read_bytes()
    manifest = parser.parse_attachment(path)
    assert 'LEFT 23. Keep  spaces.' in manifest['text']
    assert 'RIGHT 24. Except $5,000.' in manifest['text']
    blocks = manifest['blocks']
    assert [b['extractor_block_index'] for b in blocks] == [1, 0]
    page = manifest['structure']['pages'][0]
    assert page['page_label'] == 'Exhibit-10' and not page['reading_order_verified']
    for block in blocks:
        assert 'heading' not in block and 'paragraph' not in block
        assert len(block['bbox']) == 4
        text = manifest['text'][block['start']:block['end']]
        for line in block['lines']:
            for span in line['spans']:
                assert text[span['start']:span['end']]
                assert span['font'] and len(span['bbox']) == 4
    assert path.read_bytes() == raw


@pytest.mark.parametrize('scanned', [False, True])
def test_ocr_coordinates_retained_and_mixed_native_text_not_duplicated(tmp_path, monkeypatch, scanned):
    path = pdf_file(tmp_path, mixed=not scanned, scanned=scanned)
    recognized = {'text': '23. OCR condition\n24. Exception', 'method': 'mock',
                  'blocks': [{'bbox': [0, 0, 10, 10], 'confidence': 87}],
                  'coordinate_space': 'image_pixels'}
    monkeypatch.setattr(parser, '_ocr', lambda data: copy.deepcopy(recognized))
    manifest = parser.parse_attachment(path)
    page = manifest['structure']['pages'][0]
    if scanned:
        assert manifest['text'] == recognized['text']
        assert page['ocr']['blocks'] == recognized['blocks']
    else:
        assert 'OCR condition' not in manifest['text']
        assert manifest['text'].count('LEFT 23.') == 1
        assert page['ocr_alternative'] == recognized
        assert 'mixed_ocr_unmerged' in {g['code'] for g in manifest['extraction']['gaps']}
        assert manifest['extraction']['outcomes'][0]['status'] == 'partial'
    json.dumps(manifest)


def test_legacy_doc_keeps_antiword_output_and_explicit_limits(tmp_path, monkeypatch):
    source = '\tLegacy\r\n\r\n23. Condition\n '
    monkeypatch.setattr(parser.subprocess, 'run', lambda *a, **kw: SimpleNamespace(stdout=source.encode()))
    manifest = parser.parse_attachment(tmp_path / 'legacy.doc')
    assert manifest['text'] == source
    assert manifest['extraction']['status'] == 'unverified'
    assert manifest['structure']['method'] == 'antiword'


def test_textract_structured_and_legacy_interfaces_share_one_request(monkeypatch):
    from backend.util import aws_textract
    calls = []
    def detect(**kwargs):
        calls.append(kwargs)
        return {'Blocks': [{'Id': 'line1', 'BlockType': 'LINE', 'Text': ' Keep  spaces ',
                            'Confidence': 94, 'Geometry': {'BoundingBox': {'Left': .1}}}]}
    monkeypatch.setattr(aws_textract, 'textract_client', lambda: SimpleNamespace(detect_document_text=detect))
    result = aws_textract.detect_text_structure_from_image_bytes(b'image')
    assert len(calls) == 1 and result['blocks'][0]['Confidence'] == 94
    assert result['text'] == ' Keep  spaces '
    assert aws_textract.detect_text_from_image_bytes(b'image') == result['text']
    assert len(calls) == 2


def test_local_ocr_retains_word_geometry_and_available_confidence(monkeypatch):
    from PIL import Image
    import pytesseract
    from backend import constants
    monkeypatch.setattr(constants, 'PDF_OCR_BACKEND', 'local')
    image = io.BytesIO()
    Image.new('RGB', (100, 100), 'white').save(image, format='PNG')
    data = {'text': ['', '23.', 'Condition', 'Exception'], 'conf': [-1, 90, 85, -1],
            'page_num': [1] * 4, 'block_num': [0, 1, 1, 1], 'par_num': [0, 1, 1, 1],
            'line_num': [0, 1, 1, 2], 'left': [0, 10, 30, 10], 'top': [0, 10, 10, 20],
            'width': [100, 15, 40, 50], 'height': [100, 5, 5, 5]}
    calls = []
    def recognize(*args, **kwargs):
        calls.append(kwargs)
        return data
    monkeypatch.setattr(pytesseract, 'image_to_data', recognize)
    result = parser._ocr(image.getvalue())
    assert result['text'] == '23. Condition\nException'
    assert result['coordinate_space'] == 'image_pixels'
    assert result['lines'][0]['words'][1]['bbox'] == [30, 10, 70, 15]
    assert result['lines'][1]['words'][0]['confidence'] is None
    assert len(calls) == 1 and calls[0]['timeout'] == 60


def test_new_manifest_survives_preparation_and_readback_without_layout_in_summary(app, monkeypatch):
    from backend import document_preparation_tasks as tasks
    from backend.database import db
    from backend.models import DocumentPreparation, DocumentPreparedArtifact
    from backend.util import document_preparation as prep, preparation_summary as summaries
    from tests.test_document_preparation import prepared_provider

    source = b'  TITLE\r\n\r\n23. Keep  spaces.\n24. Exception.\t\n'
    entry = receive(admit('native', size=len(source)), data=source)
    monkeypatch.setattr(tasks, 'parse_attachment', parser.parse_attachment)
    def summarize(prompt, schema, **options):
        assert 'synthetic_separators' not in prompt
        assert 'offset_basis' not in prompt
        return prepared_provider(prompt, schema, **options)
    monkeypatch.setattr(summaries, '_call', summarize)
    assert run(entry)['ok']
    doc = db.session.get(DocumentPreparation, entry['document_id'])
    artifact = db.session.get(DocumentPreparedArtifact, doc.artifact_id)
    saved = artifact.manifest_json
    db.session.expire_all()
    snapshot = prep.build_snapshot(1, 'draft-1', {'promptAttachments': [{'file_id': doc.id}]})
    document = source_context.document(snapshot, doc.id)
    manifest = document['manifest']
    assert manifest['parser_version'] == parser.PARSER_VERSION
    assert manifest['text'] == source.decode()
    assert manifest['structure']['encoding'] == 'utf-8'
    assert manifest['blocks'][0]['lines'][0]['number'] == 1
    rendered = source_context.format_document(document, [{'start': 0, 'end': len(source)}], 'D1')
    assert 'extraction block' in rendered and '[D1 paragraph' not in rendered
    assert run(entry) == {'ok': False, 'reason': 'already_claimed_or_stale'}
    db.session.refresh(artifact)
    assert artifact.manifest_json == saved


def test_pdf_resume_retains_identical_structure_and_versioned_checkpoints(tmp_path):
    import fitz
    path = tmp_path / 'resume.pdf'
    with fitz.open() as pdf:
        for number in range(3):
            page = pdf.new_page()
            page.insert_text((30, 40), f'Page {number + 1}. Condition.')
        pdf.save(path)
    cache = {}
    def checkpoint(key, result=None):
        if result is not None:
            assert key not in cache and parser.PARSER_VERSION in key
            cache[key] = result
        return cache.get(key)
    with pytest.raises(parser.WorkPending):
        parser.parse_attachment(path, checkpoint=checkpoint, max_units=1)
    resumed = parser.parse_attachment(path, checkpoint=checkpoint, max_units=2)
    assert resumed == parser.parse_attachment(path)
    assert len(cache) == 3
    for page in resumed['structure']['pages']:
        assert page['block_ids']
        assert f"Page {page['page']}." in resumed['text'][page['start']:page['end']]
