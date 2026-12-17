"""Draft review provenance across revisions and saved source versions."""

import json

import pytest

from backend.ai import base
from backend.database import db
from backend.models import AgentStep
from backend.util import document_drafts, draft_history, draft_review_evidence
from backend.util import document_preparation as preparation
from backend.util import workspace_service as service
from tests.test_agent_controller import agent, last_result, operation
from tests.test_agent_spreadsheets import add_input
from tests.test_document_preparation import app


def original(row, monkeypatch, filename, text, *, start=0, end=None):
    file_id = add_input(row, monkeypatch, filename, text.encode())
    result = read(row, monkeypatch, file_id, start, len(text) if end is None else end)
    return file_id, result['artifact_id']


def read(row, monkeypatch, file_id, start, end):
    assert operation(row, monkeypatch, 'read_sources', {
        'artifact_id': None, 'ranges': [{'file_id': file_id, 'start': start, 'end': end}],
        'start': 0, 'end': None,
    }) == {'continued': True}
    return last_result(row)


def draft(row, monkeypatch, wording, *, materials=(), publish=False):
    monkeypatch.setattr(document_drafts, 'write_document', lambda **kwargs:
        document_drafts.MarkdownDraftResult(title='Report', markdown=wording, update_court_format=False))
    assert operation(row, monkeypatch, 'create_draft', {'instructions': 'Draft the report.',
        'material_ids': list(materials), 'domain': 'general'}) == {'continued': True}
    candidate = last_result(row)['artifact_id']
    if publish:
        assert operation(row, monkeypatch, 'complete_task', {'response': 'Saved the report.',
            'candidate_id': candidate}) == {'completed': True}
    return candidate


def scope(row, candidate, **options):
    through = db.session.query(db.func.max(AgentStep.sequence)).filter_by(run_id=row.id).scalar() + 1
    return draft_review_evidence.collect(row, candidate, through=through, **options)


def test_original_ranges_are_merged_and_duplicate_reads_do_not_invalidate_review(agent, monkeypatch):
    text = 'Confirmed start and finish times.'
    file_id, _ = original(agent, monkeypatch, 'timeline.txt', text, end=19)
    read(agent, monkeypatch, file_id, 12, len(text))
    candidate = draft(agent, monkeypatch, text)
    first = scope(agent, candidate)
    assert first['required']
    material, = first['materials']
    assert material['text'] == text
    assert len(material['original_artifact_ids']) == 2
    read(agent, monkeypatch, file_id, 0, len(text))
    final = scope(agent, candidate, include_text=False)
    assert final['manifest'] == first['manifest']
    assert final['materials'] == []


@pytest.mark.parametrize('include_selected_source', [True, False])
def test_restore_uses_original_evidence_from_selected_version(agent, monkeypatch, include_selected_source):
    first, second = 'First verified incident chronology.', 'Later unrelated operational details.'
    first_file, first_source = original(agent, monkeypatch, 'first.txt', first)
    monkeypatch.setattr(base, 'chat_completion', lambda *args, **kwargs: 'The source supports the first chronology.')
    assert operation(agent, monkeypatch, 'analyze_material', {'target_ids': [first_source], 'material_ids': [],
        'instructions': 'Analyze this incident chronology.', 'domain': 'general'}) == {'continued': True}
    earlier_analysis = last_result(agent)['artifact_id']
    first_candidate = draft(agent, monkeypatch, first, materials=[earlier_analysis], publish=True)
    snapshot = json.loads(agent.data_json)['document_snapshot']
    second_run = service.submit(1, {'conversation_id': 'draft-1', 'query': 'Draft another report.',
                                    'document_snapshot': snapshot})
    second_file, second_source = original(second_run, monkeypatch, 'second.txt', second)
    draft(second_run, monkeypatch, second, materials=[second_source], publish=True)
    document = service.validate_document_target(second_run)
    version_id, = [version['version_id'] for version in draft_history.entries(document)
                   if version.get('candidate_id') == first_candidate]
    selected = [first_file, second_file] if include_selected_source else [second_file]
    restore_snapshot = preparation.build_snapshot(1, 'draft-1', {
        'promptAttachments': [{'file_id': identifier} for identifier in selected],
        'excludedDocumentIds': [] if include_selected_source else [first_file],
    })
    restored = service.submit(1, {'conversation_id': 'draft-1', 'query': 'Restore the earlier report.',
                                  'document_snapshot': restore_snapshot})
    assert operation(restored, monkeypatch, 'restore_draft', {'version_id': version_id}) == {'continued': True}
    candidate = last_result(restored)['artifact_id']
    evidence = scope(restored, candidate)
    assert evidence['required']
    if include_selected_source:
        material, = evidence['materials']
        assert material['text'] == first
        assert not evidence['unavailable']
    else:
        assert not evidence['materials']
        assert evidence['unavailable']
        with pytest.raises(ValueError, match='outside the current source scope'):
            scope(restored, candidate, additional_ids=[first_source])


def test_export_only_edit_of_a_previously_imported_draft_skips_review(agent, monkeypatch):
    wording = 'The record confirms the start time.'
    file_id, _ = original(agent, monkeypatch, 'incident-original.txt', wording)

    def imported(**kwargs):
        return document_drafts.MarkdownDraftResult(title='Incident record', markdown=wording,
                                                   update_court_format=False)

    monkeypatch.setattr(document_drafts, 'write_document', imported)
    assert operation(agent, monkeypatch, 'revise_draft', {'target': file_id, 'revision_mode': 'preserve_original',
        'instructions': 'Save the original as a working draft.', 'material_ids': [],
        'domain': 'general'}) == {'continued': True}
    candidate = last_result(agent)['artifact_id']
    assert operation(agent, monkeypatch, 'complete_task', {'response': 'Saved draft.',
        'candidate_id': candidate}) == {'completed': True}
    next_run = service.submit(1, {'conversation_id': 'draft-1', 'query': 'Change export formatting only.',
                                   'document_snapshot': json.loads(agent.data_json)['document_snapshot']})

    def with_formatting(**kwargs):
        return document_drafts.MarkdownDraftResult(title='Incident record', markdown=wording,
                                                   update_court_format=True)

    monkeypatch.setattr(document_drafts, 'write_document', with_formatting)
    assert operation(next_run, monkeypatch, 'revise_draft', {'target': 'working_draft',
        'revision_mode': 'general_revision', 'instructions': 'Change only export formatting.',
        'material_ids': [], 'domain': 'legal'}) == {'continued': True}
    formatted = scope(next_run, last_result(next_run)['artifact_id'])
    available, = formatted['materials']
    assert available['text'] == wording
    assert not formatted['required']
