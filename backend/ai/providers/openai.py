"""Responses API adapter shared by OpenAI, DeepSeek and SubQ Savant.

Provider-specific wire facts stay here: base URL and credential live in the
catalog/providers module, while each provider's accepted request fields are
shaped below. Tool semantics, authorization, compaction and publication remain
application-owned.
"""
import copy

from backend.ai import model_catalog

from . import ModelCapabilities, ModelDecision


class OpenAIProvider:
    capabilities = ModelCapabilities()

    def structured(self, prompt, schema, **options):
        from backend.ai.base import chat_completion_parse
        return chat_completion_parse(prompt, schema, **options)

    def request(self, *, model, effort, tools):
        """Build the controller request without dispatching it.

        The same payload is either sent by ``decide`` or measured by context
        compaction, so the token budget always matches the eventual call.
        """
        from backend.ai.base import _effective_reasoning_effort
        provider = model_catalog.provider_for_model(model)
        value = dict(model=model, tools=tools, tool_choice='required',
                     parallel_tool_calls=False, store=False,
                     include=['reasoning.encrypted_content'])
        if provider != 'openai':
            # Minimal provider-native payload. SubQ rejects unknown Responses
            # fields, and store/include/parallel control add nothing off OpenAI.
            # DeepSeek ignores parallel_tool_calls and may return several calls;
            # the runtime orders terminal calls last.
            for name in ('store', 'include', 'parallel_tool_calls'):
                value.pop(name, None)
        effort = _effective_reasoning_effort(model, effort)
        if effort:
            value['reasoning'] = {'effort': effort}
        return value

    def decide(self, *, model, effort, tools, prepare_input, capture_completion_prompt=False):
        from backend.ai.base import responses_completion
        request = self.request(model=model, effort=effort, tools=tools)
        request['input'] = prepare_input(request)
        dispatched = request
        sent = copy.deepcopy(request) if capture_completion_prompt else None
        response = responses_completion(request)
        if response is None: raise ValueError('The controller provider returned no response.')
        output = _replayable_output(_raw_output(response))
        calls = _function_calls(output)
        diagnostics = {
            'attempts': 1,
            'first_output_types': [item.get('type') for item in output],
            'first_had_function_call': bool(calls),
            'retry_used': False,
            'retry_succeeded': False,
        }
        if not calls:
            # Some providers occasionally answer in text even when a tool is
            # required. The controller cannot act without a tool call, so ask
            # once more with an explicit correction before failing the step.
            diagnostics['attempts'] = 2
            diagnostics['retry_used'] = True
            corrected = {**request, 'input': [*request['input'], {
                'role': 'user',
                'content': ('Your previous reply contained no tool call. Call exactly one '
                            'available tool now and do not answer in text.'),
            }]}
            if capture_completion_prompt:
                sent = copy.deepcopy(corrected)
            dispatched = corrected
            response = responses_completion(corrected)
            if response is None: raise ValueError('The controller provider returned no response.')
            output = _replayable_output(_raw_output(response))
            calls = _function_calls(output)
            diagnostics['retry_succeeded'] = bool(calls)
        if not calls: raise ValueError('The controller returned no application action.')
        from backend.ai.token_budget import usable_input_budget, estimate_text_request, estimate_text_tokens
        allowance = usable_input_budget(dispatched)
        prefix = dispatched['input']
        if isinstance(prefix, list):
            prefix = []
            for item in dispatched['input']:
                if isinstance(item, dict) and item.get('type') in {'reasoning', 'function_call', 'function_call_output'}:
                    break
                prefix.append(item)
        diagnostics['context_budget'] = {
            'model': model, 'usable_input_tokens': allowance,
            'estimated_input_tokens': estimate_text_request(dispatched) if allowance is not None else None,
            'tool_schema_tokens': estimate_text_tokens(dispatched.get('tools', [])) if allowance is not None else None,
            'fixed_input_tokens': estimate_text_request({**dispatched, 'input': prefix}) if allowance is not None else None,
        }
        return ModelDecision(
            checkpoint={'output': output, 'decision_diagnostics': diagnostics},
            tool_calls=calls,
            completion_prompt=sent if any(c['name'] == 'complete_task' for c in calls) else None)


def _raw_output(response):
    return (response.model_dump(mode='json', exclude_none=True)
            if hasattr(response, 'model_dump') else response).get('output', [])


def _function_calls(output):
    return [item for item in output if item.get('type') == 'function_call']


def _replayable_output(output):
    """Drop SDK-only fields before the output items are saved and replayed.

    The SDK adds ``parsed_arguments`` to function-call items when a tool schema
    can be parsed. Providers reject it on replay as an unknown parameter, so the
    saved checkpoint keeps only what the Responses input format accepts.
    """
    items = []
    for item in output if isinstance(output, list) else []:
        if not isinstance(item, dict):
            continue
        value = dict(item)
        for key in [name for name in value if name.startswith('parsed_')]:
            value.pop(key, None)
        items.append(value)
    return items
