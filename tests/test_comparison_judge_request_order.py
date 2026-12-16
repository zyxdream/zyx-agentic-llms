"""Assert judge reading order in HTTP bytes emitted by the real Python library."""
import copy
import json

import httpx2
import pytest

from backend.ai import base, comparison_judge
from tests.util import sse


@pytest.mark.parametrize('streaming', [False, True])
@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('scope', ['combined', 'response', 'output'])
def test_actual_provider_request_preserves_agreed_section_order(monkeypatch, streaming, reverse, scope):
    results = [{'generator_run_id': name,
                'last_prompt': {'input': [{'role': 'user', 'content': name + ' last prompt'}]},
                'final_response': name + ' final response',
                'output': {'markdown': name + ' complete Output'},
                'generated_files': [{'filename': name + '.csv', 'text': name + ' file text'}]}
               for name in ('generator-one', 'generator-two')]
    evidence = {'format_version': 3, 'user_request': 'Original user request',
                'user_uploaded_documents': [{'text': 'Original uploaded text'}],
                'results': results, 'shared_materials': []}
    before = copy.deepcopy(evidence)
    selection = comparison_judge.judge_entry('subq-savant')
    prepared = comparison_judge.prepare(evidence, selection, scope=scope, reverse=reverse)
    verdict = {'choice': 'A', 'difference_tier': 'moderately_different',
               'explanation': 'Offline verdict.', 'consistent_findings': [],
               'inconsistent_or_misaligned': [], 'remaining_issues': []}
    output = [sse.message_item(json.dumps(verdict))]
    requests = []

    def provider(request):
        requests.append(json.loads(request.content))
        if streaming:
            return sse.response(sse.completed(output))
        return httpx2.Response(200, json=sse.payload(output))

    with sse.client(provider) as client:
        monkeypatch.setattr(base, 'get_provider_client', lambda provider: client)
        monkeypatch.setattr(base, 'OPENAI_STREAMING', streaming)
        assert comparison_judge.invoke(prepared, selection)['choice'] == 'A'

    assert len(requests) == 1
    wire = requests[0]
    assert [message['role'] for message in wire['input']] == ['system', 'user']
    assert wire['input'][0]['content'] == comparison_judge.LAST_PROMPT_INSTRUCTIONS
    state = wire['input'][1]['content']
    sections = state.split('\n\n')
    assert sections[0] == 'EVALUATION SCOPE: ' + scope
    assert sections[1].split('\n', 1) == ['USER REQUEST', json.dumps(evidence['user_request'])]
    assert sections[2].startswith('SHARED USER-UPLOADED DOCUMENTS — user-provided source material\n')
    assert sections[3].startswith('CANDIDATE A\n')
    assert sections[4].startswith('CANDIDATE B\n')
    assert sections[5].startswith('SHARED MATERIALS — exact contents referenced from candidate prompts; origins are labeled\n')
    assert state.count('Original uploaded text') == 1
    ordered = list(reversed(results)) if reverse else results
    for index, expected in enumerate(ordered):
        candidate = json.loads(sections[index + 3].split('\n', 1)[1])
        keys = ['LAST PROMPT BEFORE SUCCESSFUL COMPLETION — quoted context with origin labels']
        if scope != 'output':
            keys.append('FINAL RESPONSE — evaluated result')
        if scope != 'response':
            keys += ['OUTPUT SNAPSHOT — evaluated result',
                     'GENERATED FILES — evaluated results and recorded checks']
        assert list(candidate) == keys
        assert candidate[keys[0]] == expected['last_prompt']
        if scope != 'output':
            assert candidate['FINAL RESPONSE — evaluated result'] == expected['final_response']
        if scope != 'response':
            assert candidate['OUTPUT SNAPSHOT — evaluated result'] == expected['output']
            assert candidate['GENERATED FILES — evaluated results and recorded checks'] == expected['generated_files']
    assert wire['input'] == prepared['prompt']['input']
    assert evidence == before
