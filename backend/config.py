"""Project-owned local configuration; no settings are read from another project."""
import json
import os
from pathlib import Path
from urllib.parse import urlparse
from dotenv import load_dotenv
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = ROOT / '.private'
load_dotenv(ROOT / '.env', override=os.getenv('ZYX_E2E') != '1')
os.environ['AWS_SHARED_CREDENTIALS_FILE'] = str(PRIVATE / 'aws/credentials')
os.environ['AWS_CONFIG_FILE'] = str(PRIVATE / 'aws/config')
os.environ['AWS_PROFILE'] = 'workspace'
os.environ['AWS_EC2_METADATA_DISABLED'] = 'true'
for _legacy_celery_setting in ('CELERY_BROKER_URL','CELERY_RESULT_BACKEND','CELERY_CONFIG_MODULE'):
    os.environ.pop(_legacy_celery_setting,None)
os.environ['TIKTOKEN_CACHE_DIR'] = str(ROOT / 'instance/cache/tiktoken')
PUBLIC = json.loads((ROOT / 'config' / 'dev-monica.json').read_text())
ENVIRONMENT = os.getenv('ENVIRONMENT', 'dev-monica')
if ENVIRONMENT != 'dev-monica':
    raise ValueError('Only ENVIRONMENT=dev-monica is supported')
E2E_MODE = os.getenv('ZYX_E2E') == '1'

def app_settings():
    prefix = 'zyx-agentic-llms.e2e' if E2E_MODE else 'zyx-agentic-llms.dev'
    redis_url = os.getenv('E2E_REDIS_URL' if E2E_MODE else 'ZYX_REDIS_URL',
        'redis://127.0.0.1:6390/15' if E2E_MODE else 'redis://127.0.0.1:6390/0')
    if not E2E_MODE:
        address=urlparse(redis_url)
        if address.hostname not in {'localhost','127.0.0.1'} or address.port != PUBLIC['redisPort']:
            raise ValueError('Workspace must use its own local Redis port from config/dev-monica.json')
    queue = os.getenv('E2E_CELERY_QUEUE' if E2E_MODE else 'ZYX_CELERY_QUEUE', prefix)
    if not queue.startswith(prefix):
        raise ValueError('Celery queue must use the application namespace: ' + prefix)
    database_url = os.getenv('E2E_DATABASE_URL' if E2E_MODE else 'ZYX_DATABASE_URL',
        'sqlite:///' + str(ROOT / 'instance' / ('zyx-agentic-llms-e2e.db' if E2E_MODE else 'zyx-agentic-llms.db')))
    if not E2E_MODE:
        url=make_url(database_url)
        if url.drivername != 'sqlite' or not url.database or not Path(url.database).is_absolute() or not Path(url.database).resolve().is_relative_to((ROOT/'instance').resolve()):
            raise ValueError('Local Workspace database must be a SQLite file inside this project instance directory')
    instance_dir = (ROOT / 'instance').resolve()
    storage_dir = instance_dir / 'workspace'
    if not E2E_MODE and (storage_override := os.getenv('ZYX_WORKSPACE_STORAGE_DIR')):
        storage_dir = Path(storage_override)
        if not storage_dir.is_absolute() or instance_dir not in storage_dir.resolve().parents:
            raise ValueError('Local Workspace storage must be inside this project instance directory')
        storage_dir = storage_dir.resolve()
    secret = os.getenv('ZYX_FLASK_SECRET_KEY')
    from backend.ai import model_settings
    model_settings.load_model_settings()
    app_url=PUBLIC['appUrl']
    frontend_port=PUBLIC['frontendPort']
    settings = {
        'SECRET_KEY': secret,
        'SQLALCHEMY_DATABASE_URI': database_url, 'SQLALCHEMY_TRACK_MODIFICATIONS': False,
        'WORKSPACE_LEGAL_ENABLED': os.getenv('WORKSPACE_LEGAL_ENABLED','1') != '0',
        'WORKSPACE_SAVED_DRAFT_REVIEW': os.getenv('WORKSPACE_SAVED_DRAFT_REVIEW') == '1',
        'WORKSPACE_RESEARCH_FOLLOW_UP': os.getenv('WORKSPACE_RESEARCH_FOLLOW_UP') == '1',
        'WORKSPACE_GAP_PLAN': os.getenv('WORKSPACE_GAP_PLAN') == '1',
        'WORKSPACE_HANDOFF_PRESENTATION': os.getenv('WORKSPACE_HANDOFF_PRESENTATION') == '1',
        'LEGAL_API_TIMEOUT_SECONDS': int(os.getenv('LEGAL_API_TIMEOUT_SECONDS', '20')),
        'LEGAL_SOURCE_TIMEOUT_SECONDS': int(os.getenv('LEGAL_SOURCE_TIMEOUT_SECONDS', '45')),
        'SOURCE_SEARCH_RESPONSE_TOKENS': int(os.getenv('SOURCE_SEARCH_RESPONSE_TOKENS', '8000')),
        'DOCUMENT_READING_INPUT_TOKENS': int(os.getenv('DOCUMENT_READING_INPUT_TOKENS', '128000')),
        'READING_NOTES_BRIEF_TOKENS': int(os.getenv('READING_NOTES_BRIEF_TOKENS', '8000')),
        'WORKSPACE_STORAGE_DIR':str(storage_dir),
        'DOCUMENT_PREPARATION_SOURCE_DIR':str(storage_dir / 'sources'),
        'AGENT_PYTHON_STORAGE_DIR':str(storage_dir / 'python'),
        'DOCUMENT_EXPORT_STORAGE_DIR':str(storage_dir / 'exports'),
        'CHATGPT_BROWSER_CDP_URL': os.getenv('CHATGPT_BROWSER_CDP_URL') or 'http://127.0.0.1:9333',
        'CHATGPT_CHROME_PROFILE_DIR': os.getenv('CHATGPT_CHROME_PROFILE_DIR')
            or str(ROOT/'instance/chatgpt_chrome_profile'),
        'CHATGPT_BROWSER_TIMEOUT_SECONDS': float(os.getenv('CHATGPT_BROWSER_TIMEOUT_SECONDS') or '600'),
        'CHATGPT_BROWSER_ACTION_TIMEOUT_SECONDS': float(os.getenv('CHATGPT_BROWSER_ACTION_TIMEOUT_SECONDS') or '15'),
        'CHATGPT_BROWSER_LOCK_WAIT_SECONDS': float(os.getenv('CHATGPT_BROWSER_LOCK_WAIT_SECONDS') or '5'),
        'CHATGPT_BROWSER_LOCK_PATH': os.getenv('CHATGPT_BROWSER_LOCK_PATH')
            or str(ROOT/'instance/workspace/chatgpt-browser.lock'),
        'PROMPT_LAYOUT_BENCHMARK': os.environ.get('ZYX_PROMPT_LAYOUT_BENCHMARK') == '1',
        'WORKSPACE_DOCUMENT_EXPORT_DIR':str(storage_dir / 'exports'),
        'PUBLIC_APP_URL':app_url,'MAX_CONTENT_LENGTH':None,
        'CORS_ALLOWED_ORIGINS':[app_url,f'http://127.0.0.1:{frontend_port}'],
        'SESSION_COOKIE_NAME':'zyx_workspace_session', 'SESSION_COOKIE_HTTPONLY':True,
        'SESSION_COOKIE_SAMESITE':'Lax','SESSION_COOKIE_PATH':'/api',
        'SESSION_COOKIE_SECURE':False,
        'CELERY':{
            'broker_url':redis_url,'result_backend':redis_url,
            'task_default_queue':queue,'task_default_exchange':queue,'task_default_routing_key':queue,
            'task_ignore_result':True,'result_expires':25200,
            'broker_transport_options':{'global_keyprefix':prefix+':'},
            'result_backend_transport_options':{'global_keyprefix':prefix+':'},
            'include':['backend.agent_tasks','backend.workspace.execution','backend.workspace.comparisons','backend.workspace.comparison_judges','backend.workspace.external_generators','backend.document_preparation_tasks','backend.workspace.state','backend.workspace.project_context'],
        },
    }
    if E2E_MODE:settings.update(TESTING=True,E2E_CELERY_QUEUE=queue,E2E_REDIS_URL=redis_url)
    return settings
