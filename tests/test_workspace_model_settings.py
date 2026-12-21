"""Role-based model settings: one table, no fast/deep mode."""
import json

import pytest

from backend.ai import model_settings
from backend.database import db
from backend.models import WorkspaceRun
from tests.test_workspace_api import client, new_chat


def test_default_settings_assign_research_and_logic_roles_to_sol():
    settings = model_settings.load_model_settings()
    assert settings['model_settings_version'] == 2
    assert settings['roles']['preparation'] == {
        'provider': 'openai', 'model': 'gpt-6-luna', 'effort': 'medium'}
    for role in ('controller', 'analysis', 'writer', 'research'):
        assert settings['roles'][role]['model'] == 'gpt-6.2-sol'
        assert settings['roles'][role]['effort'] == 'medium'
    for role in ('search', 'utility', 'court_format'):
        assert settings['roles'][role]['model'] == 'gpt-6-luna'


def test_role_environment_overrides(monkeypatch):
    monkeypatch.setenv('WORKSPACE_MODEL_CONTROLLER', 'openai:configured-controller')
    monkeypatch.setenv('WORKSPACE_EFFORT_WRITER', 'high')
    settings = model_settings.load_model_settings()
    assert settings['roles']['controller'] == {
        'provider': 'openai', 'model': 'configured-controller', 'effort': 'medium'}
    assert settings['roles']['writer']['effort'] == 'high'
    assert model_settings.default_model_setting('controller')['model'] == 'configured-controller'
    monkeypatch.setenv('WORKSPACE_MODEL_PREPARATION', 'openai:configured-preparation')
    assert model_settings.default_model_setting('preparation')['model'] == 'configured-preparation'


def test_invalid_settings_fail_loudly(monkeypatch):
    monkeypatch.setenv('WORKSPACE_MODEL_CONTROLLER', 'unknown:model')
    with pytest.raises(ValueError, match='Unsupported model provider'):
        model_settings.load_model_settings()
    monkeypatch.delenv('WORKSPACE_MODEL_CONTROLLER')
    monkeypatch.setenv('WORKSPACE_EFFORT_WRITER', 'extreme')
    with pytest.raises(ValueError, match='Unsupported reasoning effort'):
        model_settings.load_model_settings()
    monkeypatch.delenv('WORKSPACE_EFFORT_WRITER')
    monkeypatch.setenv('WORKSPACE_MODEL_SETTINGS_FILE', '/nonexistent/models.json')
    with pytest.raises(ValueError, match='not found'):
        model_settings.load_model_settings()


def test_new_run_saves_one_model_settings_snapshot(client):
    chat = new_chat(client)
    response = client.post(f"/api/workspace/conversations/{chat['id']}/runs",
                           json={'query': 'A role settings request', 'run_id': 'wf_role_settings'})
    assert response.status_code == 202, response.json
    data = json.loads(db.session.get(WorkspaceRun, 'wf_role_settings').data_json)
    assert 'assistant_mode' not in data
    assert data['model_settings']['roles']['controller']['model'] == 'gpt-6.2-sol'
    assert data['model_settings']['roles']['writer']['model'] == 'gpt-6.2-sol'
    assert data['model_settings']['roles']['research'] == {
        'provider': 'openai', 'model': 'gpt-6.2-sol', 'effort': 'medium'}
    assert data['model_settings']['roles']['preparation']['model'] == 'gpt-6-luna'


def test_resubmission_keeps_saved_settings_after_config_change(client, monkeypatch):
    chat = new_chat(client)
    url = f"/api/workspace/conversations/{chat['id']}/runs"
    body = {'query': 'Keep the same settings', 'run_id': 'wf_settings_stable'}
    assert client.post(url, json=body).status_code == 202
    before = json.loads(db.session.get(WorkspaceRun, 'wf_settings_stable').data_json)
    monkeypatch.setenv('WORKSPACE_MODEL_CONTROLLER', 'openai:changed-controller')
    assert client.post(url, json=body).status_code == 202
    db.session.expire_all()
    after = json.loads(db.session.get(WorkspaceRun, 'wf_settings_stable').data_json)
    assert after['model_settings'] == before['model_settings']


def test_different_settings_on_existing_run_are_rejected(client):
    chat = new_chat(client)
    url = f"/api/workspace/conversations/{chat['id']}/runs"
    body = {'query': 'A fixed settings request', 'run_id': 'wf_settings_conflict'}
    assert client.post(url, json=body).status_code == 202
    changed = dict(body)
    changed['model_settings'] = {
        'model_settings_version': 2,
        'roles': {role: {'provider': 'openai', 'model': 'different', 'effort': 'medium'}
                  for role in model_settings.MODEL_ROLES},
    }
    assert client.post(url, json=changed).status_code == 400


def test_historical_row_without_snapshot_uses_current_table():
    settings = model_settings.run_model_settings({'assistant_mode': 'fast', 'model': 'gpt-6.1-sol'})
    assert settings['roles']['controller']['model'] == 'gpt-6.2-sol'
    assert settings['roles']['writer']['model'] == 'gpt-6.2-sol'
    assert settings['roles']['preparation']['model'] == 'gpt-6-luna'
    assert 'legacy_mode' not in settings


def test_attach_strips_obsolete_selectors_and_freezes_the_table():
    data = model_settings.attach_model_settings({'query': 'Old client', 'assistant_mode': 'deep'})
    assert 'assistant_mode' not in data
    assert data['model_settings']['roles']['controller']['model'] == 'gpt-6.2-sol'


def test_saved_sol61_settings_remain_frozen_after_sol62_upgrade():
    previous = model_settings.attach_model_settings({'query': 'An older saved run.'})
    for role in ('controller', 'analysis', 'writer'):
        previous['model_settings']['roles'][role]['model'] = 'gpt-6.1-sol'
    previous['model_settings']['roles']['research']['model'] = 'gpt-6-luna'
    previous['model_selection'].update(model='gpt-6.1-sol', label='OpenAI GPT-6.1 Sol')
    resumed = model_settings.attach_model_settings({'query': 'An older saved run.'}, previous=previous)
    assert resumed['model_settings'] == previous['model_settings']
    assert resumed['model_selection'] == previous['model_selection']
    assert model_settings.load_model_settings()['roles']['controller']['model'] == 'gpt-6.2-sol'


def test_new_run_freezes_the_selected_model_roles(client, monkeypatch):
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'offline-placeholder')
    chat = new_chat(client)
    response = client.post(f"/api/workspace/conversations/{chat['id']}/runs",
                           json={'query': 'Compare legal theories', 'run_id': 'wf_selected_model',
                                 'model_selection': 'deepseek-flash'})
    assert response.status_code == 202, response.json
    data = json.loads(db.session.get(WorkspaceRun, 'wf_selected_model').data_json)
    for role in ('controller', 'analysis', 'writer'):
        assert data['model_settings']['roles'][role] == {
            'provider': 'deepseek', 'model': 'deepseek-flash', 'effort': 'high'}
    for role in ('preparation', 'research', 'search', 'utility', 'court_format'):
        assert data['model_settings']['roles'][role]['provider'] == 'openai'
    assert data['model_selection'] == {'key': 'deepseek-flash', 'label': 'DeepSeek V4.1 Flash',
                                       'provider': 'deepseek', 'model': 'deepseek-flash',
                                       'effort': 'high'}
    assert response.get_json()['model']['key'] == 'deepseek-flash'


def test_selection_rejects_unknown_or_unconfigured_models(client, monkeypatch):
    chat = new_chat(client)
    url = f"/api/workspace/conversations/{chat['id']}/runs"
    unknown = client.post(url, json={'query': 'Unknown model', 'run_id': 'wf_unknown_model',
                                     'model_selection': 'not-a-model'})
    assert unknown.status_code == 400
    assert 'Unknown model selection' in unknown.json['msg']
    monkeypatch.delenv('ZYX_SUBQ_KEY', raising=False)
    unavailable = client.post(url, json={'query': 'No SubQ key', 'run_id': 'wf_no_subq_key',
                                         'model_selection': 'subq-savant'})
    assert unavailable.status_code == 400
    assert 'unavailable' in unavailable.json['msg']


def test_resubmission_with_a_different_selection_is_rejected(client, monkeypatch):
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'offline-placeholder')
    chat = new_chat(client)
    url = f"/api/workspace/conversations/{chat['id']}/runs"
    body = {'query': 'A fixed model request', 'run_id': 'wf_model_conflict'}
    assert client.post(url, json=body).status_code == 202
    changed = dict(body, model_selection='deepseek-flash')
    assert client.post(url, json=changed).status_code == 400


def test_models_route_lists_choices_without_credentials(client, monkeypatch):
    monkeypatch.setenv('ZYX_SUBQ_KEY', 'offline-placeholder')
    monkeypatch.delenv('DEEPSEEK_API_KEY', raising=False)
    response = client.get('/api/workspace/models')
    assert response.status_code == 200
    payload = response.get_json()
    assert payload['default'] == 'openai-sol'
    assert [entry['key'] for entry in payload['models']] == [
        'openai-sol', 'deepseek-flash', 'subq-savant']
    by_key = {entry['key']: entry for entry in payload['models']}
    assert by_key['subq-savant']['available'] is True
    assert by_key['deepseek-flash']['available'] is False
    assert 'offline-placeholder' not in response.get_data(as_text=True)
    assert 'api_key' not in response.get_data(as_text=True)
