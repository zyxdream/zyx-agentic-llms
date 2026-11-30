"""Diagnostic reconstruction reports its limits and never chooses a duplicate."""
import importlib.util
from pathlib import Path


def replay_module():
    path = Path(__file__).parent / 'live/document-reading/replay_citation_locations.py'
    spec = importlib.util.spec_from_file_location('citation_location_replay', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def item(text, citation):
    return {'review_item_id': citation, 'citation': citation, 'case_name': None,
            'source_location': {'start': 0, 'end': len(text)}}


def test_unique_tolerant_match_and_unresolved_duplicates():
    module = replay_module()
    text = 'section \n362(b)(4) of the Bankruptcy Code'
    found = module.reconstruct([item(text, 'section 362(b)(4) of the Bankruptcy Code')], text, [])[0]
    assert found['status'] == 'resolved' and found['method'] == 'formatting_tolerant'
    assert found['reconstructed_locator'] and found['canonical_wording'] == text
    repeated = 'Id. and Id.'
    found = module.reconstruct([item(repeated, 'Id.')], repeated, [])[0]
    assert found['status'] == 'ambiguous' and found['candidate_count'] == 2
    found = module.reconstruct([item(text, 'invented citation')], text, [])[0]
    assert found['status'] == 'no_match'


def test_interruption_candidate_preserves_gap_and_is_not_counted_as_resolved():
    module = replay_module()
    text = 'section 1515 of the\nDOCUMENT STAMP\nBankruptcy Code'
    boundary = text.index('DOCUMENT')
    blocks = [{'start': 0, 'end': boundary, 'page': 1}, {'start': boundary, 'end': len(text), 'page': 2}]
    result = module.reconstruct([item(text, 'section 1515 of the Bankruptcy Code')], text, blocks)[0]
    assert result['status'] == 'interruption_candidates'
    assert result['contiguous_match'] is False and result['occurrence_index_applied'] is False
    assert result['header_classification'] == 'not_performed'
    assert result['example']['interruption']['text'] == '\nDOCUMENT STAMP\n'
    assert result['example']['all_query_wording_represented']
