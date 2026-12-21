"""Chronological judging must swap histories and never include later turns."""
import importlib.util
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location('products_replay', Path(__file__).parent / 'live/model-benchmark/products_replay.py')
replay = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(replay)


@pytest.mark.parametrize('index', range(4))
def test_current_turn_context_and_complete_swap(index):
    pairs = [{'turn': turn, 'user_request': 'request ' + turn,
              'workspace': {'response': 'workspace ' + turn},
              'chatgpt': {'response': 'chatgpt ' + turn}}
             for turn in replay.TURNS[:index+1]]
    original = replay.context_for_turn(pairs, [{'text':'original upload'}], replay.TURNS[index])
    swapped = replay.context_for_turn(pairs, [{'text':'original upload'}], replay.TURNS[index], swapped=True)
    assert original['current_turn']['id'] == replay.TURNS[index]
    assert [t['turn'] for t in original['prior_user_turns']] == list(replay.TURNS[:index])
    for first, second in zip(original['candidates'], reversed(swapped['candidates'])):
        assert {k:v for k,v in first.items() if k!='label'} == {k:v for k,v in second.items() if k!='label'}
        assert [t['turn'] for t in first['prior_delivered_results']] == list(replay.TURNS[:index])
    original['candidates'][0]['current_deliverable']['response']='mutated'
    assert pairs[index]['workspace']['response'] == 'workspace ' + replay.TURNS[index]


def test_rejects_future_and_missing_turns():
    with pytest.raises(AssertionError):
        replay.context_for_turn([{'turn':t} for t in replay.TURNS], [], 'U1')
    with pytest.raises(AssertionError):
        replay.context_for_turn([{'turn':'U2'}], [], 'U2')
    assert len(replay.TURNS) * len(replay.ORDERS) == 8
