"""Safe, user-facing previews of the step currently executing.

The preview is derived from saved tool arguments and the request's accepted
source snapshot. Raw arguments, code, absolute paths and credentials are never
returned.
"""
import json


def _arguments(step):
    try:
        value = json.loads(step.arguments_json or '{}')
    except (TypeError, ValueError):
        return {}
    if isinstance(value, dict) and isinstance(value.get('raw'), str):
        try:
            value = json.loads(value['raw'])
        except (TypeError, ValueError):
            return {}
    return value if isinstance(value, dict) else {}


def _line(value, limit=240):
    if not isinstance(value, str):
        return ''
    text = ' '.join(value.replace('\x00', ' ').split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def _filenames(row):
    try:
        files = json.loads(row.data_json).get('document_snapshot', {}).get('files', [])
    except (TypeError, ValueError):
        return {}
    files = [item for item in files if isinstance(item, dict) and item.get('file_id')]
    names = {item['file_id']: item['filename'] for item in files if item.get('filename')}
    missing = [item['file_id'] for item in files if item['file_id'] not in names]
    if missing:
        from backend.models import DocumentPreparation
        names.update({value.id: value.filename for value in
                      DocumentPreparation.query.filter(DocumentPreparation.id.in_(missing)).all()})
    return names


def _resolved(values, names):
    result = []
    for value in values if isinstance(values, list) else []:
        filename = names.get(value)
        if filename and filename not in result:
            result.append(filename)
    return result


def preview(row, step):
    """Return a small per-tool preview; never the raw argument body."""
    if step.kind != 'tool':
        return {}
    args = _arguments(step)
    names = _filenames(row)
    name = step.name
    if name == 'analyze_material':
        targets = args.get('target_ids') or []
        return {k: v for k, v in {
            'purpose': _line(args.get('purpose') or args.get('instructions')),
            'targets': _resolved(targets, names),
            'target_count': len(targets) if isinstance(targets, list) else 0,
            'material_count': len(args.get('material_ids') or []),
        }.items() if v not in ('', None, 0, [])}
    if name in {'create_draft', 'revise_draft'}:
        target = args.get('target')
        label = ('current draft' if target in {'current_draft', 'working_draft'} else
                 names.get(target) or _line(target, 80))
        return {k: v for k, v in {
            'purpose': _line(args.get('instructions')),
            'targets': [label] if label else [],
            'material_count': len(args.get('material_ids') or []),
        }.items() if v not in ('', None, 0, [])}
    if name == 'read_documents':
        documents = args.get('documents') or []
        file_ids = [item.get('file_id') for item in documents if isinstance(item, dict)]
        coverages = sorted({item.get('coverage') for item in documents
                            if isinstance(item, dict) and item.get('coverage')})
        return {k: v for k, v in {
            'purpose': _line(args.get('purpose')),
            'targets': _resolved(file_ids, names),
            'target_count': len(file_ids),
            'coverage': ', '.join(coverages),
        }.items() if v not in ('', None, 0, [])}
    if name == 'search_sources':
        requests = args.get('requests') or []
        questions = [_line(item.get('question')) for item in requests
                     if isinstance(item, dict) and item.get('question')]
        file_ids = args.get('file_ids') or []
        return {k: v for k, v in {
            'questions': questions[:2],
            'targets': _resolved(file_ids, names),
            'target_count': len(file_ids),
        }.items() if v not in ('', None, 0, [])}
    if name == 'read_sources':
        items = args.get('items') or []
        return {'target_count': len(items)} if items else {}
    if name in {'lookup_authorities', 'lookup_courtlistener_citations',
                'search_legal_sources', 'read_authority'}:
        query = args.get('citation') or args.get('case_name') or args.get('query') or args.get('authority_id')
        return {'purpose': _line(query)} if _line(query) else {}
    if name == 'python_run':
        return {'label': 'Running Python analysis'}
    if name == 'load_skill':
        skills = args.get('skill_ids') or []
        return {'label': 'Loading procedure', 'target_count': len(skills)} if skills else {'label': 'Loading procedure'}
    if name == 'complete_task':
        return {'label': 'Publishing result'}
    return {}
