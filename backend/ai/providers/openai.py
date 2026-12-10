"""Responses API adapter shared by OpenAI, DeepSeek and SubQ Savant.

Provider-specific wire facts stay here: base URL and credential live in the
catalog/providers module, while each provider's accepted request fields are
shaped below. Tool semantics, authorization, compaction and publication remain
application-owned.
"""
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

    def decide(self, *, model, effort, tools, prepare_input):
        from backend.ai.base import responses_completion
        request = self.request(model=model, effort=effort, tools=tools)
        request['input'] = prepare_input(request)
        response = responses_completion(request)
        if response is None: raise ValueError('The controller provider returned no response.')
        raw = response.model_dump(mode='json', exclude_none=True) if hasattr(response, 'model_dump') else response
        output = _replayable_output(raw.get('output', []))
        calls = [item for item in output if item.get('type') == 'function_call']
        if not calls: raise ValueError('The controller returned no application action.')
        return ModelDecision(checkpoint={'output': output}, tool_calls=calls)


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
