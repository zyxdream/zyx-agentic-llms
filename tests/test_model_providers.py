"""Provider transport: one Responses adapter, catalog-resolved clients.

These tests never reach a provider. They assert the request shape each provider
accepts, client construction and the client-side structured-output fallback.
"""
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from backend.ai import base, model_settings
from backend.ai.providers.openai import OpenAIProvider
from backend.agent_tasks import ordered_calls
from backend.ai.token_budget import usable_input_budget, estimate_text_request, estimate_text_tokens


@pytest.mark.parametrize('model', ['gpt-6.1-sol', 'gpt-6.2-sol'])
def test_controller_request_shape_per_provider(model):
    adapter = OpenAIProvider()
    tools = [{'type': 'function', 'name': 'list_documents', 'parameters': {}, 'strict': True}]
    openai = adapter.request(model=model, effort='medium', tools=tools)
    assert openai['model'] == model
    assert openai['reasoning'] == {'effort': 'medium'}
    assert openai['store'] is False
    assert openai['include'] == ['reasoning.encrypted_content']
    assert openai['parallel_tool_calls'] is False
    assert openai['tool_choice'] == 'required'

    for model in ('deepseek-flash', 'subq-savant-1.4'):
        value = adapter.request(model=model, effort='medium', tools=tools)
        # Provider defaults: no reasoning object, and no OpenAI-only fields.
        assert 'reasoning' not in value
        assert 'store' not in value
        assert 'include' not in value
        assert 'parallel_tool_calls' not in value
        assert value['tool_choice'] == 'required'
        assert value['tools'] == tools
        assert 'temperature' not in value


def test_reasoning_effort_is_suppressed_for_catalog_providers():
    assert base._effective_reasoning_effort('gpt-6.1-sol', 'medium') == 'medium'
    assert base._effective_reasoning_effort('gpt-6.2-sol', None) == 'medium'
    assert base._effective_reasoning_effort('gpt-6.2-sol', 'high') == 'high'
    assert base._effective_reasoning_effort('deepseek-flash', 'medium') is None
    assert base._effective_reasoning_effort('subq-savant-1.4', 'high') is None


def test_provider_clients_use_catalog_base_urls_and_are_cached(monkeypatch):
    created = []

    def constructor(**kwargs):
        created.append(kwargs)
        return SimpleNamespace(**kwargs)

    monkeypatch.setattr(base, 'OpenAI', constructor)
    monkeypatch.setattr(base, '_provider_clients', {})
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'offline-deepseek')
    monkeypatch.setenv('ZYX_SUBQ_KEY', 'offline-subq')

    deepseek = base.get_provider_client('deepseek')
    assert base.get_provider_client('deepseek') is deepseek
    assert deepseek.base_url == 'https://api.deepseek.com'
    assert created[0]['api_key'] == 'offline-deepseek'
    assert created[0]['max_retries'] == 0
    assert created[0]['default_headers'] == {'Accept-Encoding': 'gzip, deflate'}

    subq = base.get_provider_client('subq')
    assert subq.base_url == 'https://api.subq.ai/v1'
    assert created[1]['api_key'] == 'offline-subq'
    assert len(created) == 2


def test_missing_provider_credential_fails_before_dispatch(monkeypatch):
    monkeypatch.setattr(base, '_provider_clients', {})
    monkeypatch.delenv('ZYX_SUBQ_KEY', raising=False)
    with pytest.raises(ValueError, match='ZYX_SUBQ_KEY is not configured'):
        base.get_provider_client('subq')


def test_responses_completion_routes_by_model_and_keeps_the_request(monkeypatch):
    calls = {}

    class FakeResponses:
        def __init__(self, provider):
            self.provider = provider

        def create(self, **kwargs):
            calls[self.provider] = kwargs
            return SimpleNamespace(
                id='resp_offline', status='completed',
                output=[{'type': 'function_call', 'call_id': 'call_1',
                         'name': 'list_documents', 'arguments': '{}'}],
                output_text=None,
                usage=SimpleNamespace(total_tokens=12))

    def client(provider):
        return SimpleNamespace(responses=FakeResponses(provider))

    observed = []
    monkeypatch.setattr(base, 'OPENAI_STREAMING', False)
    monkeypatch.setattr(base, 'get_provider_client',
                        lambda provider='openai': observed.append(provider) or client(provider))
    result = base.responses_completion({'model': 'deepseek-flash', 'input': 'Offline'})
    assert result is not None
    assert observed == ['deepseek']
    assert calls['deepseek']['model'] == 'deepseek-flash'


def test_structured_output_falls_back_to_the_final_message():
    class Answer(BaseModel):
        colour: str

    response = SimpleNamespace(output=[
        {'type': 'message', 'content': [{'type': 'output_text', 'text': 'preamble'}]},
        {'type': 'message', 'content': [{'type': 'output_text',
                                         'text': '{"colour": "teal"}'}]},
    ])
    parsed = base._parsed_output(response, Answer)
    assert parsed.colour == 'teal'
    # SDK-parsed output wins when present.
    already = SimpleNamespace(output_parsed=Answer(colour='blue'), output=[])
    assert base._parsed_output(already, Answer).colour == 'blue'
    # No message text returns None so the retry policy reports an empty output.
    assert base._parsed_output(SimpleNamespace(output=[]), Answer) is None


def test_budget_uses_catalog_limits_and_reserves():
    assert usable_input_budget({'model': 'deepseek-flash'}) == 1_000_000 - 65_536 - 2_048
    assert usable_input_budget({'model': 'subq-savant-1.4'}) == 4_000_000 - 32_768 - 2_048
    assert usable_input_budget({'model': 'gpt-6.1-sol'}) == 1_050_000 - 128_000 - 2_048
    assert usable_input_budget({'model': 'gpt-6.2-sol'}) == 1_050_000 - 128_000 - 2_048
    assert usable_input_budget({'model': 'deepseek-flash', 'max_output_tokens': 1_000}) == 1_000_000 - 1_000 - 2_048
    assert usable_input_budget({'model': 'unregistered-model'}) is None


def test_terminal_actions_are_ordered_last():
    calls = [
        {'name': 'complete_task', 'call_id': 'a'},
        {'name': 'list_documents', 'call_id': 'b'},
        {'name': 'request_user_input', 'call_id': 'c'},
        {'name': 'search_sources', 'call_id': 'd'},
    ]
    assert [call['name'] for call in ordered_calls(calls)] == [
        'list_documents', 'search_sources', 'complete_task', 'request_user_input']


def test_selected_roles_leave_other_roles_on_configured_defaults(monkeypatch):
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'offline')
    settings, snapshot = model_settings.selected_model_settings('deepseek-flash')
    assert settings['roles']['controller'] == {
        'provider': 'deepseek', 'model': 'deepseek-flash', 'effort': 'high'}
    for role in ('analysis', 'writer'):
        assert settings['roles'][role]['model'] == 'deepseek-flash'
    for role in ('preparation', 'research', 'search', 'utility', 'court_format'):
        assert settings['roles'][role]['provider'] == 'openai'
    assert snapshot['key'] == 'deepseek-flash'


def test_selected_roles_reject_unavailable_providers(monkeypatch):
    monkeypatch.delenv('ZYX_SUBQ_KEY', raising=False)
    with pytest.raises(ValueError, match='unavailable'):
        model_settings.selected_model_settings('subq-savant')
    with pytest.raises(ValueError, match='Unknown model selection'):
        model_settings.selected_model_settings('unknown-model')


def test_default_selection_keeps_operator_environment_overrides(monkeypatch):
    monkeypatch.setenv('WORKSPACE_MODEL_CONTROLLER', 'openai:configured-controller')
    monkeypatch.setenv('OPENAI_API_KEY', 'offline')
    settings, snapshot = model_settings.selected_model_settings('openai-sol')
    assert settings['roles']['controller']['model'] == 'configured-controller'
    assert snapshot['key'] == 'openai-sol'
    assert snapshot['label'] == 'configured-controller'


def test_sdk_only_fields_are_not_saved_for_replay(monkeypatch):
    """The SDK adds parsed_arguments; providers reject it as an input item."""
    response = SimpleNamespace(
        model_dump=lambda **kwargs: {'output': [
            {'type': 'reasoning', 'encrypted_content': 'cipher', 'summary': []},
            {'type': 'function_call', 'call_id': 'call_1', 'name': 'list_documents',
             'arguments': '{}', 'parsed_arguments': {'secret': 'sdk-only'}},
        ]})
    monkeypatch.setattr(base, 'responses_completion', lambda request: response)
    decision = OpenAIProvider().decide(
        model='gpt-6.1-sol', effort='medium', tools=[],
        prepare_input=lambda request: [{'role': 'user', 'content': 'Offline'}])
    assert decision.tool_calls[0]['name'] == 'list_documents'
    saved = decision.checkpoint['output']
    assert decision.checkpoint['decision_diagnostics']['retry_used'] is False
    assert decision.checkpoint['decision_diagnostics']['first_had_function_call'] is True
    sizing = decision.checkpoint['decision_diagnostics']['context_budget']
    expected = OpenAIProvider().request(model='gpt-6.1-sol', effort='medium', tools=[])
    expected['input'] = [{'role': 'user', 'content': 'Offline'}]
    assert sizing == {'model': 'gpt-6.1-sol', 'usable_input_tokens': usable_input_budget(expected),
                      'estimated_input_tokens': estimate_text_request(expected), 'tool_schema_tokens': estimate_text_tokens([]),
                      'fixed_input_tokens': estimate_text_request(expected)}
    assert 'parsed_arguments' not in saved[1]
    assert saved[0] == {'type': 'reasoning', 'encrypted_content': 'cipher', 'summary': []}
    assert saved[1]['call_id'] == 'call_1'


def test_subq_decisions_client_validates_and_maps_errors(monkeypatch):
    from backend.ai.providers import subq_decisions

    monkeypatch.setenv('ZYX_SUBQ_KEY', 'offline-subq')
    seen = {}

    class Response:
        status_code = 200

        def json(self):
            return {'model': 'subq-snap-1.3',
                    'answers': {'ok': {'type': 'noul', 'noul': 0.9}},
                    'usage': {'input_tokens': 10, 'output_tokens': 0}}

    def post(url, **kwargs):
        seen.update(url=url, kwargs=kwargs)
        return Response()

    questions = {'ok': {'type': 'noul', 'instructions': 'Is it signed?',
                        'criteria': {'true': 'Signed.', 'false': 'Not signed.'}}}
    payload = subq_decisions.decide('The agreement is signed.', questions, post=post)
    assert payload['answers']['ok']['noul'] == 0.9
    assert seen['url'] == 'https://api.subq.ai/v1/systemone'
    assert seen['kwargs']['json']['model'] == 'subq-snap-1.3'
    assert seen['kwargs']['headers']['Authorization'] == 'Bearer offline-subq'

    class BadResponse:
        status_code = 422

        def json(self):
            return {'detail': {'error_type': 'validation_error', 'message': 'bad question'}}

    with pytest.raises(subq_decisions.DecisionsError) as error:
        subq_decisions.decide('state', questions, post=lambda *a, **kw: BadResponse())
    assert error.value.status == 422
    assert error.value.error_type == 'validation_error'
    assert 'offline-subq' not in str(error.value)

    with pytest.raises(ValueError, match='at most 256'):
        subq_decisions.decide('state', {
            f'q{index}': {'type': 'noul', 'instructions': 'Is it signed?', 'criteria': {}}
            for index in range(257)})
    with pytest.raises(ValueError, match='must use type'):
        subq_decisions.decide('state', {'q': {}})
    with pytest.raises(ValueError, match='nonempty state'):
        subq_decisions.decide('  ', questions)


def test_decide_retries_once_when_a_provider_answers_without_a_tool(monkeypatch):
    text = SimpleNamespace(model_dump=lambda **kwargs: {'output': [
        {'type': 'message', 'role': 'assistant',
         'content': [{'type': 'output_text', 'text': 'DEEPSEEK_OK'}]}]})
    tool = SimpleNamespace(model_dump=lambda **kwargs: {'output': [
        {'type': 'function_call', 'call_id': 'call_1', 'name': 'list_documents',
         'arguments': '{}'}]})
    seen = []

    def completion(request):
        seen.append(request)
        return text if len(seen) == 1 else tool

    monkeypatch.setattr(base, 'responses_completion', completion)
    decision = OpenAIProvider().decide(
        model='deepseek-flash', effort='medium', tools=[],
        prepare_input=lambda request: [{'role': 'user', 'content': 'Offline'}])
    assert decision.tool_calls[0]['name'] == 'list_documents'
    assert len(seen) == 2
    assert seen[1]['input'][-1]['role'] == 'user'
    assert 'exactly one' in seen[1]['input'][-1]['content']
    assert decision.checkpoint['decision_diagnostics'] == {
        'attempts': 2,
        'first_output_types': ['message'],
        'first_had_function_call': False,
        'retry_used': True,
        'retry_succeeded': True,
        'context_budget': {'model': 'deepseek-flash', 'usable_input_tokens': usable_input_budget(seen[-1]),
                           'estimated_input_tokens': estimate_text_request(seen[-1]),
                           'tool_schema_tokens': estimate_text_tokens([]),
                           'fixed_input_tokens': estimate_text_request(seen[-1])},
    }


def test_unmeasured_controller_input_keeps_explicit_unknown_sizing(monkeypatch):
    from backend.ai import token_budget
    monkeypatch.setattr(token_budget, 'usable_input_budget', lambda request: None)
    monkeypatch.setattr(token_budget, 'estimate_text_request', lambda request: pytest.fail('Unmeasured input was estimated'))
    monkeypatch.setattr(base, 'responses_completion', lambda request: {'output': [
        {'type': 'function_call', 'call_id': 'call-1', 'name': 'list_documents', 'arguments': '{}'}]})
    result = OpenAIProvider().decide(model='gpt-6.2-sol', effort='medium', tools=[],
        prepare_input=lambda request: [{'role': 'user', 'content': 'Offline'}])
    assert result.checkpoint['decision_diagnostics']['context_budget'] == {
        'model': 'gpt-6.2-sol', 'usable_input_tokens': None, 'estimated_input_tokens': None,
        'tool_schema_tokens': None, 'fixed_input_tokens': None}


def test_controller_sizing_distinguishes_pinned_prefix_from_compactable_tool_history(monkeypatch):
    fixed = [{'role': 'system', 'content': 'Keep these instructions.'}, {'role': 'user', 'content': 'Original assignment.'}]
    history = [{'type': 'function_call', 'call_id': 'old', 'name': 'list_documents', 'arguments': '{}'},
               {'type': 'function_call_output', 'call_id': 'old', 'output': 'Old context. ' * 1000}]
    monkeypatch.setattr(base, 'responses_completion', lambda request: {'output': [
        {'type': 'function_call', 'call_id': 'next', 'name': 'read_authority', 'arguments': '{}'}]})
    adapter = OpenAIProvider()
    result = adapter.decide(model='gpt-6.2-sol', effort='medium', tools=[], prepare_input=lambda request: fixed + history)
    expected = adapter.request(model='gpt-6.2-sol', effort='medium', tools=[])
    sizing = result.checkpoint['decision_diagnostics']['context_budget']
    assert sizing['fixed_input_tokens'] == estimate_text_request({**expected, 'input': fixed})
    assert sizing['estimated_input_tokens'] == estimate_text_request({**expected, 'input': fixed + history})
    assert sizing['fixed_input_tokens'] < sizing['estimated_input_tokens']


@pytest.mark.parametrize('correction', [False, True])
def test_completion_prompt_capture_uses_actual_successful_request(monkeypatch, correction):
    import copy
    seen = []
    def completion(request):
        seen.append(copy.deepcopy(request))
        output = ([{'type': 'message', 'role': 'assistant', 'content': []}]
                  if correction and len(seen) == 1 else
                  [{'type': 'function_call', 'call_id': 'complete', 'name': 'complete_task', 'arguments': '{}'}])
        return SimpleNamespace(model_dump=lambda **kwargs: {'output': output})
    monkeypatch.setattr(base, 'responses_completion', completion)
    decision = OpenAIProvider().decide(model='deepseek-flash', effort='medium', tools=[],
        prepare_input=lambda _: [{'role': 'user', 'content': 'Final actual input'}],
        capture_completion_prompt=True)
    assert len(seen) == (2 if correction else 1)
    assert decision.completion_prompt == seen[-1]
    seen[-1]['input'][0]['content'] = 'Changed later'
    assert decision.completion_prompt['input'][0]['content'] == 'Final actual input'


@pytest.mark.parametrize('capture,tool', [(False, 'complete_task'), (True, 'list_documents')])
def test_completion_capture_is_opt_in_and_not_saved_for_other_decisions(monkeypatch, capture, tool):
    monkeypatch.setattr(base, 'responses_completion', lambda _: SimpleNamespace(
        model_dump=lambda **kw: {'output': [{'type': 'function_call', 'name': tool,
                                              'call_id': 'one', 'arguments': '{}'}]}))
    decision = OpenAIProvider().decide(model='deepseek-flash', effort='medium', tools=[],
        prepare_input=lambda _: [], capture_completion_prompt=capture)
    assert decision.completion_prompt is None
    assert set(decision.checkpoint) == {'output', 'decision_diagnostics'}


def test_decide_fails_after_one_corrective_retry(monkeypatch):
    text = SimpleNamespace(model_dump=lambda **kwargs: {'output': [
        {'type': 'message', 'role': 'assistant',
         'content': [{'type': 'output_text', 'text': 'still text'}]}]})
    seen = []

    def completion(request):
        seen.append(request)
        return text

    monkeypatch.setattr(base, 'responses_completion', completion)
    with pytest.raises(ValueError, match='no application action'):
        OpenAIProvider().decide(
            model='deepseek-flash', effort='medium', tools=[],
            prepare_input=lambda request: [{'role': 'user', 'content': 'Offline'}])
    assert len(seen) == 2
