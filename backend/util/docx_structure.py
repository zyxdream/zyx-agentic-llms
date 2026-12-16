"""Native Word structure for attachment preparation, without semantic inference.

Text ranges inside runs are relative to their containing block. Native XML is
retained only for compact structural definitions, never whole document bodies.
"""
import re

from lxml import etree as ET

W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
R = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
NS = {'w': W}


def xml_root(archive, name):
    if name not in archive.namelist():
        return None
    return ET.fromstring(archive.read(name), ET.XMLParser(resolve_entities=False, no_network=True))


def value(node, path, default=None):
    child = node.find(path, NS) if node is not None else None
    return child.get(f'{{{W}}}val', default) if child is not None else default


def attributes(node):
    return {ET.QName(k).localname: v for k, v in node.attrib.items()}


def xml_string(node):
    return ET.tostring(node, encoding='unicode', with_tail=False)


class WordStructure:
    def __init__(self, archive):
        self.archive = archive
        root = xml_root(archive, 'word/styles.xml')
        self.styles = {s.get(f'{{{W}}}styleId'): s for s in root.findall('w:style', NS)} if root is not None else {}
        self.defaults = root.find('w:docDefaults', NS) if root is not None else None
        self.default_style = next((k for k, s in self.styles.items()
            if s.get(f'{{{W}}}type') == 'paragraph' and s.get(f'{{{W}}}default') in {'1', 'true'}), None)
        numbering = xml_root(archive, 'word/numbering.xml')
        self.nums = {n.get(f'{{{W}}}numId'): n for n in numbering.findall('w:num', NS)} if numbering is not None else {}
        self.abstracts = {n.get(f'{{{W}}}abstractNumId'): n for n in numbering.findall('w:abstractNum', NS)} if numbering is not None else {}
        self.counters = {}
        self.tables, self.cells, self.parts = [], [], []
        self.cell_records = {}
        self.uncertain_numbering = set()

    def metadata(self):
        return {'styles': {k: xml_string(s) for k, s in self.styles.items()},
                'document_defaults_xml': xml_string(self.defaults) if self.defaults is not None else None,
                'numbering': {'instances': {k: xml_string(n) for k, n in self.nums.items()},
                              'definitions': {k: xml_string(n) for k, n in self.abstracts.items()}},
                'tables': self.tables, 'cells': self.cells, 'parts': self.parts,
                'offset_basis': 'runs and lines are relative to their containing block',
                'revision_policy': 'retain inserted and deleted text; no changes accepted or rejected'}

    def properties(self, paragraph):
        direct = paragraph.find('w:pPr', NS)
        style_id = value(direct, 'w:pStyle', self.default_style)
        chain, seen = [], set()
        current = style_id
        while current in self.styles and current not in seen:
            seen.add(current)
            style = self.styles[current]
            chain.append(style)
            current = value(style, 'w:basedOn')
        # Most-specific property wins. Inherit numId and ilvl independently.
        props = [direct] + [s.find('w:pPr', NS) for s in chain]
        if self.defaults is not None:
            props.append(self.defaults.find('w:pPrDefault/w:pPr', NS))
        def effective(path):
            return next((v for p in props if (v := value(p, path)) is not None), None)
        return style_id, [s.get(f'{{{W}}}styleId') for s in chain], effective

    def numbering(self, effective, part):
        num_id, level = effective('w:numPr/w:numId'), effective('w:numPr/w:ilvl')
        if num_id is None or num_id == '0':
            return None
        level = level or '0'
        result = {'num_id': num_id, 'level': level, 'status': 'unresolved'}
        if (part, num_id) in self.uncertain_numbering:
            return result
        instance = self.nums.get(num_id)
        abstract = self.abstracts.get(value(instance, 'w:abstractNumId'))
        if abstract is None:
            return result
        levels = {n.get(f'{{{W}}}ilvl'): n for n in abstract.findall('w:lvl', NS)}
        override = instance.find(f'w:lvlOverride[@w:ilvl="{level}"]', NS)
        definition = override.find('w:lvl', NS) if override is not None else None
        if definition is None:
            definition = levels.get(level)
        if definition is None:
            return result
        fmt, template = value(definition, 'w:numFmt'), value(definition, 'w:lvlText')
        result.update(format=fmt, template=template)
        # Deliberately narrow: no guessing hierarchical, style-linked or custom
        # numbering. Preserve the native definitions for later interpretation.
        if (level != '0' or fmt != 'decimal' or template is None
                or re.fullmatch(r'[^%]*%1[^%]*', template) is None
                or abstract.find('w:numStyleLink', NS) is not None
                or abstract.find('w:styleLink', NS) is not None
                or attributes(abstract).get('restartNumberingAfterBreak') not in {None, '0', 'false'}
                or definition.find('w:isLgl', NS) is not None):
            return result
        start = value(override, 'w:startOverride', value(definition, 'w:start', '1'))
        try:
            key = (part, num_id)
            number = self.counters.get(key, int(start) - 1) + 1
            self.counters[key] = number
        except ValueError:
            return result
        result.update(status='resolved', label=template.replace('%1', str(number)))
        return result

    def parse_part(self, name, gaps):
        root = xml_root(self.archive, name)
        if root is None:
            return []
        tree = root.getroottree()
        relationships = {}
        directory, basename = name.rsplit('/', 1)
        relroot = xml_root(self.archive, f'{directory}/_rels/{basename}.rels')
        if relroot is not None:
            relationships = {r.get('Id'): attributes(r) for r in relroot}
        self.parts.append({'name': name, 'relationships': relationships,
            'sections': [{'xml_path': tree.getpath(section), 'properties_xml': xml_string(section)}
                         for section in root.iter(f'{{{W}}}sectPr')]})
        table_ids, cell_ids = {}, {}
        for table in root.iter(f'{{{W}}}tbl'):
            uid = f'{name}:table:{len(self.tables) + 1}'
            table_ids[table] = uid
            parent = next((table_ids[a] for a in table.iterancestors() if a in table_ids), None)
            self.tables.append({'id': uid, 'part': name, 'xml_path': tree.getpath(table),
                'parent_table_id': parent,
                'grid_widths': [c.get(f'{{{W}}}w') for c in table.findall('w:tblGrid/w:gridCol', NS)]})
            for ri, row in enumerate(table.findall('w:tr', NS), 1):
                column = int(value(row.find('w:trPr', NS), 'w:gridBefore', '0')) + 1
                for ci, cell in enumerate(row.findall('w:tc', NS), 1):
                    cell_uid = f'{uid}:row:{ri}:cell:{ci}'
                    cell_ids[cell] = cell_uid
                    props = cell.find('w:tcPr', NS)
                    span = int(value(props, 'w:gridSpan', '1'))
                    vertical = props.find('w:vMerge', NS) if props is not None else None
                    horizontal = props.find('w:hMerge', NS) if props is not None else None
                    record = {'id': cell_uid, 'table_id': uid, 'row': ri, 'cell': ci,
                        'grid_column': column, 'grid_span': span,
                        'vertical_merge': vertical.get(f'{{{W}}}val', 'continue') if vertical is not None else None,
                        'horizontal_merge': horizontal.get(f'{{{W}}}val', 'continue') if horizontal is not None else None}
                    self.cells.append(record)
                    self.cell_records[cell_uid] = record
                    column += span
        items = []
        for index, paragraph in enumerate(root.iter(f'{{{W}}}p'), 1):
            text, runs, references = [], [], []
            hyperlinks = {}
            offset = 0
            for run in paragraph.iter(f'{{{W}}}r'):
                # A text-box paragraph is parsed independently, not also as part
                # of its containing drawing's run.
                if next(run.iterancestors(f'{{{W}}}p'), None) is not paragraph:
                    continue
                start = offset
                for node in run.iter():
                    if next(node.iterancestors(f'{{{W}}}r'), None) is not run:
                        continue
                    kind = ET.QName(node).localname
                    material = (node.text or '') if kind in {'t', 'delText'} else (
                        '\t' if kind in {'tab', 'ptab'} else '\n' if kind in {'br', 'cr'} else '')
                    text.append(material)
                    offset += len(material)
                    if kind == 'sym':
                        gaps.append({'code': 'symbol_font', 'part': name, 'extraction_index': index,
                                     'message': 'A font-encoded symbol is retained as metadata; its Unicode text is unresolved.'})
                    if kind in {'footnoteReference', 'endnoteReference', 'commentReference', 'br', 'sym',
                                'fldChar', 'instrText', 'delInstrText', 'noBreakHyphen', 'softHyphen'}:
                        references.append({'kind': kind, 'start': offset - len(material), 'end': offset,
                                           **attributes(node)})
                        if kind in {'instrText', 'delInstrText'}:
                            references[-1]['instruction'] = node.text or ''
                        if kind in {'noBreakHyphen', 'softHyphen'}:
                            character = '\u2011' if kind == 'noBreakHyphen' else '\u00ad'
                            text.append(character)
                            references[-1]['end'] = offset + 1
                            offset += 1
                revisions = [{'kind': ET.QName(a).localname, **attributes(a)} for a in run.iterancestors()
                             if a.tag in {f'{{{W}}}{k}' for k in ('ins', 'del', 'moveFrom', 'moveTo')}]
                hyperlink = next(run.iterancestors(f'{{{W}}}hyperlink'), None)
                link = None
                if hyperlink is not None:
                    link = attributes(hyperlink)
                    # Distinct adjacent links can reuse the same relationship.
                    link['index'] = hyperlinks.setdefault(hyperlink, len(hyperlinks))
                    link['relationship'] = relationships.get(hyperlink.get(f'{{{R}}}id'))
                props = run.find('w:rPr', NS)
                runs.append({'start': start, 'end': offset, 'revisions': revisions,
                             'hyperlink': link, 'properties_xml': xml_string(props) if props is not None else None})
            material = ''.join(text)
            for field in paragraph.iter(f'{{{W}}}fldSimple'):
                references.append({'kind': 'fldSimple', **attributes(field)})
            change_tags = {f'{{{W}}}{kind}' for kind in
                           ('ins', 'del', 'moveFrom', 'moveTo', 'pPrChange', 'rPrChange')}
            property_changes = [node for node in paragraph.iter() if node.tag in change_tags
                                and next(node.iterancestors(f'{{{W}}}p'), None) is paragraph]
            has_changes = bool(property_changes) or any(r['revisions'] for r in runs)
            style, chain, effective = self.properties(paragraph)
            outline = effective('w:outlineLvl')
            location = {'part': name, 'extraction_index': index, 'xml_path': tree.getpath(paragraph),
                        'style_id': style, 'style_chain': chain, 'runs': runs, 'references': references,
                        'properties_xml': xml_string(paragraph.find('w:pPr', NS))
                            if paragraph.find('w:pPr', NS) is not None else None}
            cell = next((a for a in paragraph.iterancestors() if a in cell_ids), None)
            if cell is not None:
                record = self.cell_records[cell_ids[cell]]
                location.update({k: record[k] for k in ('table_id', 'row', 'cell', 'grid_column', 'grid_span')})
                location['cell_id'] = record['id']
            note = next((a for a in paragraph.iterancestors()
                         if a.tag in {f'{{{W}}}footnote', f'{{{W}}}endnote'}), None)
            if note is not None:
                location['note_id'] = note.get(f'{{{W}}}id')
                location['note_properties'] = attributes(note)
            if has_changes:
                self.uncertain_numbering.add((name, effective('w:numPr/w:numId')))
            numbered = self.numbering(effective, name)
            if numbered:
                location['numbering'] = numbered
            if has_changes:
                location['revision'] = 'contains_tracked_changes'
                location['change_markers'] = [{'kind': ET.QName(node).localname, **attributes(node)}
                                              for node in property_changes]
                gaps.append({'code': 'tracked_changes', 'part': name, 'extraction_index': index,
                             'message': 'Tracked text is retained without accepting or rejecting changes.'})
            if outline is not None and outline.isdigit() and 0 <= int(outline) < 9:
                location.update(heading=material, level=int(outline) + 1, outline_level=int(outline))
            items.append({'text': material, **location})
        return items
