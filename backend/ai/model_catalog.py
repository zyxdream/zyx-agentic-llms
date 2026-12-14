"""Selectable models and their provider transport facts.

The catalog is the only committed list of models a user may choose in the
composer. ``config/models.json`` still owns role defaults; a selected catalog
entry overrides only the primary reasoning roles (controller, analysis and
writer), leaving preparation, search, utility and court formatting on their
configured defaults.

Functions here never read credentials into a returned value. Availability is a
boolean derived from whether the provider's environment variable is set.
"""
import copy
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CATALOG_FILE = ROOT / 'config' / 'model_catalog.json'
CATALOG_VERSION = 1
SUPPORTED_PROVIDERS = frozenset({'openai', 'deepseek', 'subq'})
# Roles that follow the user's model selection. Everything else stays on
# config/models.json so infrastructure calls keep the configured defaults.
PRIMARY_ROLES = ('controller', 'analysis', 'writer')
PROVIDER_BASE_URLS = {
    'deepseek': 'https://api.deepseek.com',
    'subq': 'https://api.subq.ai/v1',
}
PROVIDER_KEY_ENVS = {
    'openai': 'OPENAI_API_KEY',
    'deepseek': 'DEEPSEEK_API_KEY',
    'subq': 'ZYX_SUBQ_KEY',
}


def catalog_path():
    return Path(os.getenv('WORKSPACE_MODEL_CATALOG_FILE', str(CATALOG_FILE)))


def load_catalog():
    """Return the validated catalog as ``{'default', 'models'}``."""
    path = catalog_path()
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError as exc:
        raise ValueError(f'Model catalog file not found: {path}') from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f'Model catalog is not valid JSON: {path}') from exc
    if not isinstance(raw, dict) or not isinstance(raw.get('models'), list):
        raise ValueError('Model catalog must contain a models list.')
    models, keys = [], set()
    for value in raw['models']:
        entry = _validated_entry(value)
        if entry['key'] in keys:
            raise ValueError(f"Duplicate model catalog key: {entry['key']}")
        keys.add(entry['key'])
        models.append(entry)
    default = raw.get('default')
    if default not in keys:
        raise ValueError('Model catalog default must name a catalog key.')
    return {'catalog_version': raw.get('catalog_version', CATALOG_VERSION),
            'default': default, 'models': models}


def _validated_entry(value):
    if not isinstance(value, dict):
        raise ValueError('Each model catalog entry must be an object.')
    entry = {
        'key': str(value.get('key') or '').strip(),
        'label': str(value.get('label') or '').strip(),
        'provider': str(value.get('provider') or '').strip(),
        'model': str(value.get('model') or '').strip(),
        'effort': str(value.get('effort') or 'medium').strip(),
        'context_limit': value.get('context_limit'),
        'output_reserve': value.get('output_reserve'),
        'api_key_env': str(value.get('api_key_env') or '').strip(),
        'send_reasoning': bool(value.get('send_reasoning', True)),
    }
    if not entry['key'] or not entry['label'] or not entry['model']:
        raise ValueError('Model catalog entries require key, label and model.')
    if entry['provider'] not in SUPPORTED_PROVIDERS:
        raise ValueError(f"Unsupported model provider: {entry['provider']}")
    if not entry['api_key_env']:
        entry['api_key_env'] = PROVIDER_KEY_ENVS[entry['provider']]
    for field in ('context_limit', 'output_reserve'):
        value = entry[field]
        if not isinstance(value, int) or value <= 0:
            raise ValueError(f"Model catalog entry {entry['key']} requires a positive {field}.")
    if entry['output_reserve'] >= entry['context_limit']:
        raise ValueError(f"Model catalog entry {entry['key']} reserve must be below its context limit.")
    return entry


def models():
    return load_catalog()['models']


def default_key():
    return load_catalog()['default']


def entry(key):
    for value in models():
        if value['key'] == key:
            return copy.deepcopy(value)
    raise ValueError(f'Unknown model selection: {key}')


def entry_for_model(model):
    """Match one configured model ID; unlisted IDs keep the OpenAI defaults."""
    if not isinstance(model, str):
        return None
    for value in models():
        if value['model'] == model.strip():
            return copy.deepcopy(value)
    return None


def provider_for_model(model):
    value = entry_for_model(model)
    return value['provider'] if value else 'openai'


def sends_reasoning(model):
    value = entry_for_model(model)
    return True if value is None else value['send_reasoning']


def context_limit(model):
    value = entry_for_model(model)
    return value['context_limit'] if value else None


def output_reserve(model):
    value = entry_for_model(model)
    return value['output_reserve'] if value else None


def api_key(provider):
    """Read one provider credential without ever returning it in a payload."""
    variable = PROVIDER_KEY_ENVS.get(provider)
    if variable is None:
        raise ValueError(f'Unsupported model provider: {provider}')
    value = (os.environ.get(variable) or '').strip()
    if not value:
        raise ValueError(f'{variable} is not configured for provider {provider}.')
    return value


def available(value):
    variable = value.get('api_key_env') or PROVIDER_KEY_ENVS[value['provider']]
    return bool((os.environ.get(variable) or '').strip())


def normalize_selection(value):
    """Accept a catalog key or a stored snapshot and return its key."""
    if value is None:
        return default_key()
    if isinstance(value, str):
        key = value.strip()
    elif isinstance(value, dict):
        key = str(value.get('key') or '').strip()
    else:
        raise ValueError('model_selection must be a catalog key or selection object.')
    if not key:
        return default_key()
    entry(key)
    return key


def selection_roles(key):
    """Role overrides for one selection; the default key keeps the loaded table."""
    value = entry(key)
    return {role: {'provider': value['provider'], 'model': value['model'],
                   'effort': value['effort']} for role in PRIMARY_ROLES}


def selection_snapshot(key, roles=None):
    """Record what a run actually resolves, including catalog labels.

    ``roles`` is the final role table after environment overrides. The primary
    role's provider/model is authoritative; the catalog label is shown only when
    it still matches the configured model.
    """
    value = entry(key)
    resolved = (roles or {}).get('controller') or {
        'provider': value['provider'], 'model': value['model'], 'effort': value['effort']}
    label = value['label'] if resolved['model'] == value['model'] else resolved['model']
    return {'key': key, 'label': label, 'provider': resolved['provider'],
            'model': resolved['model'], 'effort': resolved.get('effort', value['effort'])}


def public_catalog():
    """Browser-safe catalog: no credentials and no environment variable names."""
    catalog = load_catalog()
    return {
        'default': catalog['default'],
        'models': [{'key': value['key'], 'label': value['label'],
                    'provider': value['provider'], 'model': value['model'],
                    'available': available(value)}
                   for value in catalog['models']],
    }
