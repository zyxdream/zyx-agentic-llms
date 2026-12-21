"""Selectable model catalog: one committed list, no credentials in payloads."""
import json

import pytest

from backend.ai import model_catalog


def test_catalog_lists_the_supported_models():
    catalog = model_catalog.load_catalog()
    assert catalog['default'] == 'openai-sol'
    keys = [entry['key'] for entry in catalog['models']]
    assert keys == ['openai-sol', 'deepseek-flash', 'subq-savant']
    for entry in catalog['models']:
        assert entry['provider'] in model_catalog.SUPPORTED_PROVIDERS
        assert entry['output_reserve'] < entry['context_limit']
    assert model_catalog.entry('deepseek-flash')['model'] == 'deepseek-flash'
    assert model_catalog.entry('openai-sol')['model'] == 'gpt-6.2-sol'
    assert model_catalog.entry('openai-sol')['effort'] == 'medium'
    assert model_catalog.entry('subq-savant')['provider'] == 'subq'


def test_provider_resolution_and_reasoning_defaults():
    assert model_catalog.provider_for_model('deepseek-flash') == 'deepseek'
    assert model_catalog.provider_for_model('subq-savant-1.4') == 'subq'
    # Unlisted models, including historical OpenAI role models, stay OpenAI.
    assert model_catalog.provider_for_model('gpt-6-luna') == 'openai'
    assert model_catalog.provider_for_model('unregistered-model') == 'openai'
    assert model_catalog.sends_reasoning('gpt-6.1-sol') is True
    # New providers keep their own default reasoning behavior.
    assert model_catalog.sends_reasoning('deepseek-flash') is False
    assert model_catalog.sends_reasoning('subq-savant-1.4') is False


def test_availability_reads_the_environment_without_returning_keys(monkeypatch):
    monkeypatch.setenv('ZYX_SUBQ_KEY', 'offline-placeholder')
    monkeypatch.delenv('DEEPSEEK_API_KEY', raising=False)
    public = model_catalog.public_catalog()
    by_key = {entry['key']: entry for entry in public['models']}
    assert by_key['subq-savant']['available'] is True
    assert by_key['deepseek-flash']['available'] is False
    serialized = json.dumps(public)
    assert 'offline-placeholder' not in serialized
    assert 'api_key' not in serialized
    assert 'DEEPSEEK_API_KEY' not in serialized


def test_missing_credential_is_a_clear_error_without_the_value(monkeypatch):
    monkeypatch.delenv('ZYX_SUBQ_KEY', raising=False)
    with pytest.raises(ValueError, match='ZYX_SUBQ_KEY is not configured'):
        model_catalog.api_key('subq')


def test_selection_roles_cover_only_primary_roles():
    roles = model_catalog.selection_roles('subq-savant')
    assert set(roles) == {'controller', 'analysis', 'writer'}
    assert roles['controller'] == {'provider': 'subq', 'model': 'subq-savant-1.4', 'effort': 'high'}
    snapshot = model_catalog.selection_snapshot('deepseek-flash')
    assert snapshot == {'key': 'deepseek-flash', 'label': 'DeepSeek V4.1 Flash',
                        'provider': 'deepseek', 'model': 'deepseek-flash', 'effort': 'high'}


def test_unknown_and_malformed_selections_fail_loudly():
    for value in ('nope', {'key': 'nope'}, 3):
        with pytest.raises(ValueError):
            model_catalog.normalize_selection(value)
    assert model_catalog.normalize_selection(None) == 'openai-sol'
    assert model_catalog.normalize_selection('') == 'openai-sol'
    assert model_catalog.normalize_selection({'key': 'subq-savant'}) == 'subq-savant'


def test_catalog_file_override_and_validation(monkeypatch, tmp_path):
    path = tmp_path / 'catalog.json'
    path.write_text(json.dumps({'default': 'x', 'models': [
        {'key': 'x', 'label': 'X', 'provider': 'openai', 'model': 'x-model',
         'context_limit': 1000, 'output_reserve': 100}]}))
    monkeypatch.setenv('WORKSPACE_MODEL_CATALOG_FILE', str(path))
    assert model_catalog.load_catalog()['default'] == 'x'
    path.write_text(json.dumps({'default': 'x', 'models': [
        {'key': 'x', 'label': 'X', 'provider': 'unknown', 'model': 'x-model',
         'context_limit': 1000, 'output_reserve': 100}]}))
    with pytest.raises(ValueError, match='Unsupported model provider'):
        model_catalog.load_catalog()
