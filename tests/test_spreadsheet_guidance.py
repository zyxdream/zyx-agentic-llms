"""Spreadsheet state, CSV typing and comparison guidance reaches each prompt."""
import json

import pytest

from backend import agent_tasks as tasks
from backend.ai import base, agent_tools
from backend.util import document_drafts as documents


STATE_RULES = (
    'label original and revised states',
    'A CSV has no cell types',
    'informational, subtotal or non-additive rows',
    'state the order',
)


def test_controller_guidance_covers_state_labels_csv_typing_and_comparison_rows():
    for phrase in STATE_RULES:
        assert phrase in tasks.SYSTEM
    assert 'cached-value and formatting observations' in tasks.SYSTEM
    assert 'use a full rewrite or consistency pass' in tasks.SYSTEM


def test_analysis_guidance_covers_state_labels_csv_typing_and_comparison_rows():
    for phrase in STATE_RULES:
        assert phrase in agent_tools.GENERAL_ANALYSIS_GUIDANCE
    assert 'update or qualify invalidated statements' in agent_tools.GENERAL_ANALYSIS_GUIDANCE


@pytest.mark.parametrize('target', [None, {'markdown': '# Original\n\n| Value |\n| --- |\n| 10% |\n'}])
def test_actual_writer_request_receives_tabular_state_guidance(monkeypatch, target):
    captured = []

    def provider(prompt, schema, **kwargs):
        captured.append(kwargs['sys_prompt'])
        if target is None:
            return documents.MarkdownDraftResult(title='Review', markdown='# Review\n', update_court_format=False)
        return documents.MarkdownRevisionResult(mode='patch', title=None, markdown=None,
            replacements=[], update_court_format=False)

    monkeypatch.setattr(base, 'chat_completion_parse', provider)
    documents.write_document(assignment='Update the workbook summary.', instructions='Set the rate to 8%.',
        conversation={}, materials=[], target=target, answers=[], model='offline', reasoning_effort='high')
    assert len(captured) == 1
    assert documents.TABULAR_STATE_GUIDANCE in captured[0]
    assert 'A CSV has no cell types' in captured[0]
    if target is not None:
        assert 'do not leave original and revised states mixed' in captured[0]
