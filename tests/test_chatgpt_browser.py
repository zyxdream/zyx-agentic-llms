"""Offline tests for the dedicated ChatGPT browser driver and session helper."""
from contextlib import contextmanager
import hashlib
import importlib.util
import json
from pathlib import Path
import time

from flask import Flask
import pytest

from backend.workspace import chatgpt_browser as browser


@pytest.fixture
def browser_app(tmp_path):
    app = Flask(__name__)
    app.config.update(
        TESTING=True,
        CHATGPT_BROWSER_CDP_URL='http://127.0.0.1:9333',
        CHATGPT_CHROME_PROFILE_DIR=str(tmp_path / 'profile'),
        CHATGPT_BROWSER_TIMEOUT_SECONDS=2,
        CHATGPT_BROWSER_ACTION_TIMEOUT_SECONDS=0.2,
        CHATGPT_BROWSER_LOCK_WAIT_SECONDS=0,
        CHATGPT_BROWSER_LOCK_PATH=str(tmp_path / 'chatgpt-browser.lock'),
    )
    with app.app_context():
        yield app


def staged(tmp_path, filename='Contract.pdf', data=b'oracle contract bytes'):
    path = tmp_path / f'stage-{filename}'
    path.write_bytes(data)
    return {
        'file_id': 'doc-1',
        'filename': filename,
        'relative_path': None,
        'staged_path': str(path),
        'file_size': len(data),
        'source_hash': hashlib.sha256(data).hexdigest(),
        'prepared_artifact_id': 'prep-1',
    }


@pytest.mark.parametrize('raw,expected', [
    ('https://chatgpt.com/c/abc-123', 'https://chatgpt.com/c/abc-123'),
    ('https://www.chatgpt.com/c/abc-123/?model=x#top', 'https://chatgpt.com/c/abc-123'),
    ('https://chatgpt.com/g/g-legal/c/abc-123', 'https://chatgpt.com/g/g-legal/c/abc-123'),
])
def test_validate_conversation_url_accepts_chatgpt_conversations(raw, expected):
    assert browser.validate_conversation_url(raw) == expected


@pytest.mark.parametrize('raw', [
    '', 'http://chatgpt.com/c/abc', 'https://example.com/c/abc',
    'https://chatgpt.com/', 'https://chatgpt.com/c/../abc', 'https://chatgpt.com/share/abc',
    'https://auth.openai.com/c/abc',
])
def test_validate_conversation_url_rejects_other_urls(raw):
    with pytest.raises(browser.ChatGPTBrowserError) as exc:
        browser.validate_conversation_url(raw)
    assert exc.value.code == 'navigation_failed'


def test_download_candidates_and_filename_sanitization(tmp_path):
    assert browser.is_download_candidate('sandbox:/mnt/data/report.docx', None, 'report.docx')
    assert browser.is_download_candidate('/backend-api/estuary/content?id=file-1', None, 'data.csv')
    assert browser.is_download_candidate('https://chatgpt.com/backend-api/files/file-1', None, 'x')
    assert browser.is_download_candidate('https://chatgpt.com/c/foo', 'contract.pdf', 'contract.pdf')
    assert not browser.is_download_candidate('https://example.com/citation.pdf', None, 'citation.pdf')
    assert not browser.is_download_candidate('https://chatgpt.com/c/abc', None, 'conversation')
    assert browser._safe_name('../../evil.docx') == 'evil.docx'
    assert browser._safe_name('..') == 'download'
    directory = tmp_path / 'downloads'
    directory.mkdir()
    (directory / 'report.txt').write_text('first')
    second = browser._unique_path(directory, 'report.txt')
    assert second.name == 'report-2.txt'
    second.write_text('second')
    assert browser._unique_path(directory, 'report.txt').name == 'report-3.txt'


class StatusPage:
    def __init__(self, state='ready'):
        self.state = state
        self.goto_calls = []

    def goto(self, url, timeout_ms=None):
        self.goto_calls.append(url)

    def wait_for_ready_state(self, timeout_ms=None):
        return self.state


@contextmanager
def open_status_page(page):
    yield page


@pytest.mark.parametrize('state,expected_state,ready', [
    ('ready', 'ready', True),
    ('login_required', 'login_required', False),
    ('human_verification_required', 'human_verification_required', False),
    ('loading', 'composer_unavailable', False),
])
def test_session_status_reports_dedicated_browser_state(browser_app, monkeypatch, state, expected_state, ready):
    page = StatusPage(state)
    monkeypatch.setattr(browser, '_open_chatgpt_page', lambda cdp_url=None: open_status_page(page))
    result = browser.session_status()
    assert result['state'] == expected_state and result['ready'] is ready
    assert page.goto_calls == [browser.BASE_URL]
    if state == 'login_required':
        assert 'Sign in' in result['detail']


def test_session_status_reports_unavailable_and_busy_without_launching_browser(browser_app, monkeypatch, tmp_path):
    @contextmanager
    def unavailable(cdp_url=None):
        raise browser.ChatGPTBrowserError('browser_unavailable', 'Chrome is not running.')
        yield None

    monkeypatch.setattr(browser, '_open_chatgpt_page', unavailable)
    result = browser.session_status()
    assert result['ready'] is False and result['state'] == 'browser_unavailable'

    opened = []
    @contextmanager
    def opened_page(cdp_url=None):
        opened.append(True)
        yield StatusPage('ready')
    monkeypatch.setattr(browser, '_open_chatgpt_page', opened_page)
    with browser._profile_lock(wait_seconds=0):
        result = browser.session_status()
    assert result['ready'] is False and result['state'] == 'busy'
    assert opened == []


class FakeTurnPage:
    def __init__(self, **errors):
        self.calls = []
        self.errors = errors
        self.baseline = ["message:previous"]
        self.url = 'https://chatgpt.com/c/abc-123'
        self.response = '# ChatGPT answer\n\nFull text.'
        self.canvas = {'format_version': 2, 'source_format': 'markdown', 'title': 'Plan', 'markdown': '# Plan'}
        self.generated = [{'file_id': None, 'filename': 'chart.csv', 'path': '/tmp/chart.csv',
                           'file_size': 5, 'sha256': 'abc', 'text': 'a,b\n1,2', 'extraction': {'status': 'ready'}}]

    def _record(self, name, *args, **kwargs):
        self.calls.append((name, args, kwargs))
        if name in self.errors:
            raise self.errors[name]

    def open_new_chat(self, timeout_ms=None):
        self._record('open_new_chat', timeout_ms=timeout_ms)

    def open_conversation(self, url, timeout_ms=None):
        self._record('open_conversation', url, timeout_ms=timeout_ms)

    def select_model(self, model, effort, timeout_ms=None):
        self._record('select_model', model, effort, timeout_ms=timeout_ms)
        return {'model': model, 'effort': effort, 'label': '6.2 Sol Medium', 'ui_model': 'fixture-sol'}

    def verify_model_selection(self, selection):
        self._record('verify_model_selection', selection)
        return selection

    def upload_files(self, files, timeout_ms=None):
        self._record('upload_files', files, timeout_ms=timeout_ms)

    def submission_baseline(self, prompt_sha256, length):
        self._record('submission_baseline', prompt_sha256, length)
        return {'boundary': self.baseline, 'pre_send': {'last_turn_key': self.baseline[-1], 'matching_prompt_count': 0}}

    def send_prompt(self, prompt, timeout_ms=None, *, before_send=None):
        if before_send:
            before_send()
        self._record('send_prompt', prompt, timeout_ms=timeout_ms)

    def confirm_submission(self, state, timeout_ms=None, *, expected_url=None, checkpoint=None):
        self._record('confirm_submission', state['boundary'], state['prompt_sha256'],
                     state['filenames'], timeout_ms=timeout_ms)
        browser._remember(state, checkpoint, user_key='message:user', conversation_url=self.url)

    def wait_for_completion(self, user_key, prompt_sha256, timeout_ms=None, *, assistant_key=None,
                            saved_response=None, length=None):
        self._record('wait_for_completion', user_key, prompt_sha256, timeout_ms=timeout_ms,
                     assistant_key=assistant_key, saved_response=saved_response)
        return 'message:assistant', self.response

    def extract_canvas_draft(self, timeout_ms=None):
        self._record('extract_canvas_draft', timeout_ms=timeout_ms)
        return self.canvas

    def download_generated_files(self, download_dir, **options):
        self._record('download_generated_files', str(download_dir), **options)
        Path(download_dir).mkdir(parents=True, exist_ok=True)
        return self.generated


@contextmanager
def open_fake_turn(page):
    yield page


def test_run_turn_new_chat_uploads_files_submits_prompt_and_returns_result(browser_app, monkeypatch, tmp_path):
    page = FakeTurnPage()
    monkeypatch.setattr(browser, '_open_chatgpt_page', lambda cdp_url=None: open_fake_turn(page))
    file = staged(tmp_path)
    download_dir = tmp_path / 'downloads'
    result = browser.run_turn(
        prompt='Compare the indemnification clauses.',
        files=[file], conversation_url=None, download_dir=download_dir, timeout_seconds=2)
    assert result.response == page.response
    assert result.output_draft == page.canvas
    assert result.generated_files == page.generated
    assert result.chatgpt_conversation_url == 'https://chatgpt.com/c/abc-123'
    names = [entry[0] for entry in page.calls]
    assert names == ['open_new_chat', 'upload_files', 'submission_baseline', 'send_prompt',
                     'confirm_submission', 'wait_for_completion',
                     'extract_canvas_draft', 'download_generated_files', 'wait_for_completion']
    assert page.calls[0][1] == ()
    assert page.calls[1][1][0] == [file]
    assert page.calls[3][1][0] == 'Compare the indemnification clauses.'
    assert page.calls[4][1][0] == ['message:previous']
    assert page.calls[7][1][0] == str(download_dir)
    assert page.calls[8][2]['saved_response'] == page.response


def test_run_turn_follow_up_uses_saved_conversation_url(browser_app, monkeypatch, tmp_path):
    page = FakeTurnPage()
    monkeypatch.setattr(browser, '_open_chatgpt_page', lambda cdp_url=None: open_fake_turn(page))
    file = staged(tmp_path, 'Turn2.docx', b'new attachment')
    result = browser.run_turn(
        prompt='Tighten section two.', files=[file],
        conversation_url='https://www.chatgpt.com/c/abc-123/?model=auto',
        download_dir=tmp_path / 'downloads', timeout_seconds=2)
    assert result.chatgpt_conversation_url == 'https://chatgpt.com/c/abc-123'
    assert page.calls[0][0] == 'open_conversation'
    assert page.calls[0][1][0] == 'https://chatgpt.com/c/abc-123'
    assert page.calls[1][0] == 'upload_files'
    assert page.calls[1][1][0] == [file]
    assert not any(call[0] == 'open_new_chat' for call in page.calls)


@pytest.mark.parametrize('conversation_url', [None, 'https://chatgpt.com/c/abc-123'])
def test_requested_model_is_selected_before_upload_and_send(browser_app, monkeypatch, tmp_path, conversation_url):
    page = FakeTurnPage()
    monkeypatch.setattr(browser, '_open_chatgpt_page', lambda cdp_url=None: open_fake_turn(page))
    checkpoints = []
    browser.run_turn(prompt='Exact original prompt.', files=[staged(tmp_path)], conversation_url=conversation_url,
        download_dir=tmp_path / 'downloads', model='gpt-6.2-sol', reasoning_effort='medium', checkpoint=checkpoints.append)
    names = [item[0] for item in page.calls]
    assert names[:3] == ['open_conversation' if conversation_url else 'open_new_chat', 'select_model', 'upload_files']
    assert page.calls[1][1] == ('gpt-6.2-sol', 'medium')
    assert names.index('upload_files') < names.index('verify_model_selection') < names.index('send_prompt')
    assert next(item[1][0] for item in page.calls if item[0] == 'send_prompt') == 'Exact original prompt.'
    assert checkpoints[0]['model_selection'] == {'model': 'gpt-6.2-sol', 'effort': 'medium',
        'label': '6.2 Sol Medium', 'ui_model': 'fixture-sol'}


def test_model_selection_failure_never_uploads_or_sends(browser_app, monkeypatch, tmp_path):
    error = browser.ChatGPTBrowserError('model_selection_unavailable', 'The requested model is unavailable.')
    page = FakeTurnPage(select_model=error)
    monkeypatch.setattr(browser, '_open_chatgpt_page', lambda cdp_url=None: open_fake_turn(page))
    checkpoints = []
    with pytest.raises(browser.ChatGPTBrowserError) as exc:
        browser.run_turn(prompt='Do not send this on another model.', files=[staged(tmp_path)],
            download_dir=tmp_path / 'downloads', model='gpt-6.2-sol', reasoning_effort='medium', checkpoint=checkpoints.append)
    assert exc.value.code == 'model_selection_unavailable'
    assert [item[0] for item in page.calls] == ['open_new_chat', 'select_model']
    assert checkpoints == []


def test_model_drift_after_upload_prevents_send(browser_app, monkeypatch, tmp_path):
    error = browser.ChatGPTBrowserError('model_selection_unconfirmed', 'The model changed after upload.')
    page = FakeTurnPage(verify_model_selection=error)
    monkeypatch.setattr(browser, '_open_chatgpt_page', lambda cdp_url=None: open_fake_turn(page))
    checkpoints = []
    with pytest.raises(browser.ChatGPTBrowserError) as exc:
        browser.run_turn(prompt='Do not send on a changed model.', files=[staged(tmp_path)],
            download_dir=tmp_path / 'downloads', model='gpt-6.2-sol', reasoning_effort='medium', checkpoint=checkpoints.append)
    assert exc.value.code == 'model_selection_unconfirmed'
    assert [item[0] for item in page.calls] == ['open_new_chat', 'select_model', 'upload_files', 'verify_model_selection']
    assert checkpoints == []


def test_legacy_submission_checkpoint_still_requires_exact_boundary():
    original = {'key': 'rendered-answer:old', 'role': 'assistant'}
    changed = {'key': 'rendered-answer:changed', 'role': 'assistant'}
    user = {'key': 'prompt:new', 'role': 'user'}
    checkpoint = {'boundary': [original['key']]}
    assert browser.ChatGPTPage._submission_users([original, user], checkpoint) == ([user], None)
    assert browser.ChatGPTPage._submission_users([changed, user], checkpoint) == ([], 'conversation_boundary_changed')


@pytest.mark.parametrize('resume', [False, True], ids=['send', 'verify-only'])
def test_confirmation_and_capture_share_the_turn_deadline(browser_app, monkeypatch, tmp_path, resume):
    clock = [100.0]
    monkeypatch.setattr(browser.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(browser, 'SUBMISSION_CONFIRM_TIMEOUT_MS', 1000)

    class SlowConfirmationPage(FakeTurnPage):
        def confirm_submission(self, *args, **kwargs):
            super().confirm_submission(*args, **kwargs)
            clock[0] += 1.75

    page = SlowConfirmationPage()
    monkeypatch.setattr(browser, '_open_chatgpt_page', lambda cdp_url=None: open_fake_turn(page))
    if resume:
        browser.resume_capture(state={'boundary': [], 'prompt_sha256': browser._prompt_hash('Hello'),
            'prompt_length': browser.prompt_length('Hello'), 'filenames': [],
            'observed_conversation_url': page.url}, download_dir=tmp_path, timeout_seconds=5)
    else:
        browser.run_turn(prompt='Hello', files=[], download_dir=tmp_path, timeout_seconds=5)
    confirmation = next(call for call in page.calls if call[0] == 'confirm_submission')
    completion = next(call for call in page.calls if call[0] == 'wait_for_completion')
    assert confirmation[2]['timeout_ms'] == 5000
    assert completion[2]['timeout_ms'] == 3250
    assert sum(call[0] == 'send_prompt' for call in page.calls) == (0 if resume else 1)


def test_run_turn_validates_inputs_before_opening_browser(browser_app, monkeypatch, tmp_path):
    opened = []
    @contextmanager
    def should_not_open(cdp_url=None):
        opened.append(True)
        yield FakeTurnPage()
    monkeypatch.setattr(browser, '_open_chatgpt_page', should_not_open)
    with pytest.raises(ValueError, match='non-empty user prompt'):
        browser.run_turn(prompt=' ', files=[], download_dir=tmp_path, timeout_seconds=2)
    with pytest.raises(ValueError, match='download directory'):
        browser.run_turn(prompt='Hello', files=[], download_dir=None, timeout_seconds=2)
    with pytest.raises(ValueError, match='list'):
        browser.run_turn(prompt='Hello', files='bad', download_dir=tmp_path, timeout_seconds=2)
    missing = staged(tmp_path)
    missing['staged_path'] = str(tmp_path / 'missing.pdf')
    with pytest.raises(browser.ChatGPTBrowserError) as exc:
        browser.run_turn(prompt='Hello', files=[missing], download_dir=tmp_path, timeout_seconds=2)
    assert exc.value.code == 'upload_failed'
    changed = staged(tmp_path, 'Changed.txt', b'original')
    Path(changed['staged_path']).write_bytes(b'tampered')
    with pytest.raises(browser.ChatGPTBrowserError) as exc:
        browser.run_turn(prompt='Hello', files=[changed], download_dir=tmp_path, timeout_seconds=2)
    assert exc.value.code == 'upload_failed' and 'changed' in exc.value.message
    with pytest.raises(browser.ChatGPTBrowserError) as exc:
        browser.run_turn(prompt='Hello', files=[], conversation_url='https://evil.example/c/1',
                         download_dir=tmp_path, timeout_seconds=2)
    assert exc.value.code == 'navigation_failed'
    assert opened == []


def test_run_turn_lock_reports_busy_and_releases_after_failure(browser_app, monkeypatch, tmp_path):
    opened = []
    page = FakeTurnPage()

    @contextmanager
    def open_page(cdp_url=None):
        opened.append(True)
        yield page
    monkeypatch.setattr(browser, '_open_chatgpt_page', open_page)
    with browser._profile_lock(wait_seconds=0):
        with pytest.raises(browser.ChatGPTBrowserError) as exc:
            browser.run_turn(prompt='Hello', files=[], download_dir=tmp_path, timeout_seconds=2)
        assert exc.value.code == 'profile_busy'
    assert opened == []

    failing = FakeTurnPage(open_new_chat=browser.ChatGPTBrowserError('navigation_failed', 'failed start'))
    @contextmanager
    def open_failing_page(cdp_url=None):
        yield failing
    monkeypatch.setattr(browser, '_open_chatgpt_page', open_failing_page)
    with pytest.raises(browser.ChatGPTBrowserError) as exc:
        browser.run_turn(prompt='Hello', files=[], download_dir=tmp_path, timeout_seconds=2)
    assert exc.value.code == 'navigation_failed'

    monkeypatch.setattr(browser, '_open_chatgpt_page', open_page)
    result = browser.run_turn(prompt='Hello', files=[], download_dir=tmp_path, timeout_seconds=2)
    assert result.chatgpt_conversation_url == 'https://chatgpt.com/c/abc-123'


def test_run_turn_propagates_typed_turn_errors(browser_app, monkeypatch, tmp_path):
    page = FakeTurnPage(wait_for_completion=browser.ChatGPTBrowserError(
        'response_timeout', 'ChatGPT did not finish responding before the turn deadline.'))
    monkeypatch.setattr(browser, '_open_chatgpt_page', lambda cdp_url=None: open_fake_turn(page))
    with pytest.raises(browser.ChatGPTBrowserError) as exc:
        browser.run_turn(prompt='Hello', files=[], download_dir=tmp_path, timeout_seconds=2)
    assert exc.value.code == 'response_timeout'
    result = page.calls[-1]
    assert result[0] == 'wait_for_completion'


# --- ChatGPTPage unit tests with a mocked Playwright-shaped page/locator ---

class Node:
    def __init__(self, text='', *, visible=True, enabled=True, markdown=None, attrs=None,
                 on_click=None, on_fill=None, on_set_files=None, children=None):
        self.text = text
        self.visible = visible
        self.enabled = enabled
        self.markdown = markdown
        self.attrs = attrs or {}
        self.on_click = on_click
        self.on_fill = on_fill
        self.on_set_files = on_set_files
        self.children = children or {}
        self.clicks = 0


class StubLocator:
    def __init__(self, nodes):
        self.nodes = list(nodes)

    def count(self):
        return len(self.nodes)

    def nth(self, index):
        return StubLocator([self.nodes[index]])

    @property
    def first(self):
        return self.nth(0)

    def _node(self):
        if not self.nodes:
            raise RuntimeError('No element')
        return self.nodes[0]

    def is_visible(self):
        return self._node().visible

    def is_enabled(self):
        return self._node().enabled

    def element_handle(self, timeout=None):
        self._node()
        return self

    def element_handles(self):
        return [self.nth(i) for i in range(self.count())]

    def query_selector_all(self, selector):
        return self.locator(selector).element_handles()

    def query_selector(self, selector):
        return next(iter(self.query_selector_all(selector)), None)

    def click(self, timeout=None):
        node = self._node()
        node.clicks += 1
        if node.on_click:
            node.on_click()

    def fill(self, value, timeout=None):
        node = self._node()
        if node.on_fill:
            node.on_fill(value)
        else:
            node.text = value

    def inner_text(self, timeout=None):
        node = self._node()
        return node.text() if callable(node.text) else node.text

    def evaluate(self, js):
        node = self._node()
        if node.markdown is None:
            raise RuntimeError('No evaluation value')
        return node.markdown() if callable(node.markdown) else node.markdown

    def get_attribute(self, name):
        return self._node().attrs.get(name)

    def set_input_files(self, paths, timeout=None):
        node = self._node()
        values = list(paths) if isinstance(paths, (list, tuple)) else [paths]
        if node.on_set_files:
            node.on_set_files(values)
        node.attrs.setdefault('_uploads', []).extend(values)

    def locator(self, selector):
        found = []
        for node in self.nodes:
            value = node.children.get(selector, [])
            if callable(value):
                value = value()
            found.extend(value)
        return StubLocator(found)


class StubPage:
    def __init__(self, url=browser.BASE_URL, locators=None):
        self.url = url
        self._locators = locators or {}
        self.goto_calls = []
        self.sleeps = []

    def locator(self, selector):
        value = self._locators.get(selector, [])
        if callable(value):
            value = value()
        return value if isinstance(value, StubLocator) else StubLocator(value)

    def goto(self, url, wait_until=None, timeout=None):
        self.goto_calls.append(url)
        self.url = url

    def wait_for_timeout(self, ms):
        self.sleeps.append(ms)
        time.sleep(min(ms, 5) / 1000)


def test_chatgpt_page_classifies_login_challenge_and_composer(monkeypatch):
    page = browser.ChatGPTPage(StubPage(url='https://auth.openai.com/login'), 100)
    assert page._classify() == 'login_required'

    stub = StubPage(url='https://chatgpt.com/')
    page = browser.ChatGPTPage(stub, 100)
    challenge = Node()
    login = Node()
    composer = Node()
    def visible(selector):
        node = {
            browser.CHALLENGE_SELECTOR: challenge, browser.LOGIN_SELECTOR: login,
            browser.COMPOSER_SELECTOR: composer,
        }.get(selector)
        return node if node is not None and node.visible else None
    monkeypatch.setattr(page, '_visible_selector', visible)
    assert page._classify() == 'human_verification_required'
    challenge.visible = False
    assert page._classify() == 'login_required'
    login.visible = False
    assert page._classify() == 'ready'
    composer.visible = False
    assert page._classify() == 'loading'


def test_chatgpt_page_upload_files_direct_input_and_chip_confirmation(monkeypatch, tmp_path):
    uploads = []
    body = []
    def record_upload(paths):
        uploads.append(paths)
        body.append('Contract.pdf and Exhibit.docx ready')
    input_node = Node(attrs={'multiple': ''}, on_set_files=record_upload)
    page = StubPage(url='https://chatgpt.com/', locators={
        browser.FILE_INPUT_SELECTOR: [input_node],
        'body': [Node(text=lambda: body[-1] if body else '')],
    })
    wrapper = browser.ChatGPTPage(page, 200)
    monkeypatch.setattr(wrapper, '_classify', lambda: 'ready')
    files = [{'staged_path': '/x/a/Contract.pdf', 'filename': 'Contract.pdf'},
             {'staged_path': '/x/b/Exhibit.docx', 'filename': 'Exhibit.docx'}]
    wrapper.upload_files(files, timeout_ms=1000)
    assert uploads == [['/x/a/Contract.pdf', '/x/b/Exhibit.docx']]
    assert input_node.attrs['_uploads'] == ['/x/a/Contract.pdf', '/x/b/Exhibit.docx']


def test_chatgpt_page_upload_uses_document_input_instead_of_camera(monkeypatch):
    body = []
    camera = Node(attrs={'accept': 'image/*'})
    documents = Node(attrs={'multiple': ''},
                     on_set_files=lambda paths: body.append('Contract.pdf ready'))
    page = StubPage(locators={
        browser.FILE_INPUT_SELECTOR: [camera, documents],
        browser.DOCUMENT_FILE_INPUT_SELECTOR: [documents],
        'body': [Node(text=lambda: body[-1] if body else '')],
    })
    wrapper = browser.ChatGPTPage(page, 200)
    monkeypatch.setattr(wrapper, '_classify', lambda: 'ready')
    wrapper.upload_files([{'staged_path': '/x/Contract.pdf', 'filename': 'Contract.pdf'}],
                         timeout_ms=1000)
    assert documents.attrs['_uploads'] == ['/x/Contract.pdf']
    assert '_uploads' not in camera.attrs


@pytest.mark.parametrize('displayed', ['Contract(2).pdf', 'Contract (2).pdf'])
def test_chatgpt_page_upload_accepts_duplicate_filename_after_existing_attachment(monkeypatch, displayed):
    body = ['Contract(1).pdf']
    documents = Node(attrs={'multiple': ''},
                     on_set_files=lambda paths: body.append('Contract(1).pdf and ' + displayed))
    page = StubPage(locators={browser.FILE_INPUT_SELECTOR: [documents],
                             'body': [Node(text=lambda: body[-1])]})
    wrapper = browser.ChatGPTPage(page, 200)
    monkeypatch.setattr(wrapper, '_classify', lambda: 'ready')
    wrapper.upload_files([{'staged_path': '/x/Contract.pdf', 'filename': 'Contract.pdf'}],
                         timeout_ms=1000)


def test_chatgpt_page_upload_does_not_accept_different_filename(monkeypatch):
    body = []
    documents = Node(attrs={'multiple': ''},
                     on_set_files=lambda paths: body.append('OtherContract(2).pdf'))
    page = StubPage(locators={browser.FILE_INPUT_SELECTOR: [documents],
                             'body': [Node(text=lambda: body[-1] if body else '')]})
    wrapper = browser.ChatGPTPage(page, 200)
    monkeypatch.setattr(wrapper, '_classify', lambda: 'ready')
    with pytest.raises(browser.ChatGPTBrowserError, match='did not confirm'):
        wrapper.upload_files([{'staged_path': '/x/Contract.pdf', 'filename': 'Contract.pdf'}],
                             timeout_ms=20)


def test_chatgpt_page_upload_waits_for_functioning_attachment_menu(monkeypatch):
    body = []
    upload_item = Node(visible=False)
    menu = Node(on_click=lambda: setattr(upload_item, 'visible', menu.clicks >= 2))
    documents = Node(attrs={'multiple': ''})
    page = StubPage(locators={browser.ATTACH_MENU_SELECTOR: [menu],
                             browser.ATTACH_MENU_UPLOAD_SELECTOR: [upload_item],
                             browser.DOCUMENT_FILE_INPUT_SELECTOR: [documents],
                             'body': [Node(text=lambda: body[-1] if body else '')]})

    class Chooser:
        def set_files(self, paths, timeout=None):
            assert paths == ['/x/Contract.pdf']
            body.append('Contract.pdf ready')

        @property
        def value(self):
            return self

    @contextmanager
    def chooser(timeout=None):
        yield Chooser()

    monkeypatch.setattr(page, 'expect_file_chooser', chooser, raising=False)
    wrapper = browser.ChatGPTPage(page, 200)
    monkeypatch.setattr(wrapper, '_classify', lambda: 'ready')
    wrapper.upload_files([{'staged_path': '/x/Contract.pdf', 'filename': 'Contract.pdf'}],
                         timeout_ms=1000)
    assert menu.clicks == 2
    assert upload_item.clicks == 1
    assert '_uploads' not in documents.attrs


def test_chatgpt_page_upload_files_sequential_when_input_is_not_multiple(monkeypatch):
    uploads = []
    def record_upload(paths):
        uploads.append(paths)
        body.append('Contract.pdf ready')
    body = []
    input_node = Node(attrs={}, on_set_files=record_upload)
    page = StubPage(locators={
        browser.FILE_INPUT_SELECTOR: [input_node],
        'body': [Node(text=lambda: body[-1] if body else '')],
    })
    wrapper = browser.ChatGPTPage(page, 200)
    monkeypatch.setattr(wrapper, '_classify', lambda: 'ready')
    files = [{'staged_path': '/x/Contract.pdf', 'filename': 'Contract.pdf'}]
    wrapper.upload_files(files, timeout_ms=1000)
    assert uploads == [['/x/Contract.pdf']]


def test_chatgpt_page_upload_files_reports_upload_errors_and_timeout(monkeypatch):
    page = StubPage(locators={
        browser.FILE_INPUT_SELECTOR: [Node(attrs={'multiple': ''}, on_set_files=lambda paths: None)],
        'body': [Node(text='')],
        '[role="alert"]': [Node(text='File upload failed')],
    })
    wrapper = browser.ChatGPTPage(page, 100)
    monkeypatch.setattr(wrapper, '_classify', lambda: 'ready')
    files = [{'staged_path': '/x/Contract.pdf', 'filename': 'Contract.pdf'}]
    with pytest.raises(browser.ChatGPTBrowserError) as exc:
        wrapper.upload_files(files, timeout_ms=200)
    assert exc.value.code == 'upload_failed' and 'File upload failed' in exc.value.message

    page = StubPage(locators={
        browser.FILE_INPUT_SELECTOR: [Node(attrs={'multiple': ''}, on_set_files=lambda paths: None)],
        'body': [Node(text='')],
    })
    wrapper = browser.ChatGPTPage(page, 100)
    monkeypatch.setattr(wrapper, '_classify', lambda: 'ready')
    with pytest.raises(browser.ChatGPTBrowserError) as exc:
        wrapper.upload_files(files, timeout_ms=20)
    assert exc.value.code == 'upload_failed' and 'did not confirm' in exc.value.message


def test_chatgpt_page_send_prompt_fills_and_clicks_enabled_send(monkeypatch):
    state = {'composer': '', 'sends': 0}
    composer = Node(text=lambda: state['composer'], visible=True,
                    on_fill=lambda value: state.__setitem__('composer', value))
    send = Node(enabled=True, on_click=lambda: (state.__setitem__('sends', state['sends'] + 1),
                                                state.__setitem__('composer', '')))
    page = StubPage()
    wrapper = browser.ChatGPTPage(page, 100)
    monkeypatch.setattr(wrapper, '_visible_selector', lambda selector: {
        browser.COMPOSER_SELECTOR: StubLocator([composer]),
        browser.SEND_BUTTON_SELECTOR: StubLocator([send]),
    }.get(selector))
    wrapper.send_prompt('Exact prompt\nsecond line')
    assert state['sends'] == 1
    assert composer.clicks == 1 and send.clicks == 1

    send.enabled = False
    state['composer'] = ''
    composer.on_fill = lambda value: state.__setitem__('composer', value)
    with pytest.raises(browser.ChatGPTBrowserError) as exc:
        wrapper.send_prompt('Blocked prompt', timeout_ms=20)
    assert exc.value.code == 'send_failed'


def test_chatgpt_page_completion_and_response_extraction(monkeypatch):
    monkeypatch.setattr(browser, 'QUIESCENCE_SECONDS', 0)
    user = {'key': 'message:user', 'role': 'user', 'text': 'Prompt'}
    answer = {'key': 'message:new', 'role': 'assistant', 'complete': True, 'busy': False}
    page = StubPage(locators={
        '[data-message-id="new"]': [Node(text='New response', markdown='# Heading\n\nBody text')],
    })
    wrapper = browser.ChatGPTPage(page, 100)
    monkeypatch.setattr(wrapper, '_classify', lambda: 'ready')
    monkeypatch.setattr(wrapper, 'messages', lambda **_: [user, answer])
    fingerprint = browser._prompt_hash('Prompt')
    assert wrapper.wait_for_completion('message:user', fingerprint, timeout_ms=200) == (
        'message:new', '# Heading\n\nBody text')

    with pytest.raises(browser.ChatGPTBrowserError, match='missing or ambiguous'):
        wrapper.extract_response('message:missing')
    monkeypatch.setattr(wrapper, 'messages', lambda **_: [user])
    with pytest.raises(browser.ChatGPTBrowserError) as exc:
        wrapper.wait_for_completion('message:user', fingerprint, timeout_ms=20)
    assert exc.value.code == 'response_timeout'


def test_chatgpt_page_completion_surfaces_current_conversation_errors(monkeypatch):
    user = {'key': 'message:user', 'role': 'user', 'text': 'Prompt'}
    answer = {'key': 'message:new', 'role': 'assistant', 'complete': False, 'busy': False}
    error_message = Node(text='Something went wrong')
    page = StubPage(locators={
        '[data-message-id="new"]': [Node(children={browser.ERROR_SELECTOR: [error_message]})],
    })
    wrapper = browser.ChatGPTPage(page, 100)
    monkeypatch.setattr(wrapper, '_classify', lambda: 'ready')
    monkeypatch.setattr(wrapper, 'messages', lambda **_: [user, answer])
    with pytest.raises(browser.ChatGPTBrowserError) as exc:
        wrapper.wait_for_completion('message:user', browser._prompt_hash('Prompt'), timeout_ms=100)
    assert exc.value.code == 'conversation_error'


def test_chatgpt_page_canvas_extraction_and_failure(monkeypatch):
    monkeypatch.setattr(browser, 'CANVAS_QUIESCENCE_SECONDS', 0)
    body = Node(markdown='# Canvas markdown')
    title = Node(text='Draft title')
    panel = Node(children={browser.CANVAS_BODY_SELECTOR: [body], browser.CANVAS_TITLE_SELECTOR: [title]})
    wrapper = browser.ChatGPTPage(StubPage(), 100)
    monkeypatch.setattr(wrapper, '_visible_selector', lambda selector: StubLocator([panel])
                        if selector == browser.CANVAS_PANEL_SELECTOR else None)
    assert wrapper.extract_canvas_draft(timeout_ms=20) == {
        'format_version': 2, 'source_format': 'markdown',
        'title': 'Draft title', 'markdown': '# Canvas markdown'}

    monkeypatch.setattr(wrapper, '_visible_selector', lambda selector: None)
    assert wrapper.extract_canvas_draft(timeout_ms=20) is None

    bad_body = Node(markdown='')
    bad_panel = Node(children={browser.CANVAS_BODY_SELECTOR: [bad_body]})
    monkeypatch.setattr(wrapper, '_visible_selector', lambda selector: StubLocator([bad_panel])
                        if selector == browser.CANVAS_PANEL_SELECTOR else None)
    with pytest.raises(browser.ChatGPTBrowserError) as exc:
        wrapper.extract_canvas_draft(timeout_ms=5)
    assert exc.value.code == 'extraction_failed'


class FakeDownload:
    def __init__(self, suggested_filename, content, failure=None):
        self.suggested_filename = suggested_filename
        self.content = content
        self._failure = failure
        self.saved_path = None

    def save_as(self, path):
        Path(path).write_bytes(self.content)
        self.saved_path = path

    def failure(self):
        return self._failure


class DownloadContext:
    def __init__(self, download):
        self.value = download

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class DownloadPage(StubPage):
    def __init__(self, downloads, locators=None):
        super().__init__(locators=locators)
        self.downloads = list(downloads)

    def expect_download(self, timeout=None):
        return DownloadContext(self.downloads.pop(0))


DOWNLOAD_SCOPE = {'user_key': 'message:user', 'assistant_key': 'message:answer',
                  'prompt_sha256': browser._prompt_hash('Prompt'), 'timeout_ms': 100}


def _download_wrapper(page, monkeypatch):
    wrapper = browser.ChatGPTPage(page, 10)
    monkeypatch.setattr(wrapper, 'messages', lambda **_: [
        {'key': 'message:user', 'role': 'user', 'text': 'Prompt', 'fileIds': [], 'fileLinks': [],
         'messageId': 'user', 'turnId': None},
        {'key': 'message:answer', 'role': 'assistant', 'complete': True, 'busy': False,
         'messageId': 'answer', 'turnId': None},
    ])
    return wrapper


def test_chatgpt_page_downloads_generated_files_with_extraction_and_collision(tmp_path, monkeypatch):
    anchors = [
        Node(attrs={'href': 'sandbox:/mnt/data/report.md'}, text='report.md'),
        Node(attrs={'href': 'https://chatgpt.com/backend-api/estuary/content?id=file-2'}, text='report.md'),
        Node(attrs={'href': 'https://example.com/citation.pdf'}, text='citation.pdf'),
        Node(attrs={'href': 'sandbox:/mnt/data/blob.bin'}, text='blob.bin'),
    ]
    latest = Node(children={'a[href], ' + browser.FILE_PREVIEW_SELECTOR: anchors})
    page = DownloadPage([
        FakeDownload('report.md', b'# Report\n\nFirst copy.'),
        FakeDownload('report.md', b'# Report\n\nSecond copy.'),
        FakeDownload('blob.bin', b'binary'),
    ], locators={'[data-message-id="answer"]': [latest]})
    wrapper = _download_wrapper(page, monkeypatch)
    directory = tmp_path / 'downloads'
    files = wrapper.download_generated_files(directory, **DOWNLOAD_SCOPE)
    assert [item['filename'] for item in files] == ['report.md', 'report-2.md', 'blob.bin']
    assert all(item['file_id'] is None for item in files)
    assert files[0]['file_size'] == len(b'# Report\n\nFirst copy.')
    assert files[0]['sha256'] == hashlib.sha256(b'# Report\n\nFirst copy.').hexdigest()
    assert 'First copy.' in files[0]['text']
    assert 'Second copy.' in files[1]['text']
    assert files[2]['text'] is None
    assert files[2]['extraction']['status'] == 'unavailable'
    assert files[2]['extraction']['gaps'][0]['code'] == 'unsupported_generated_file'
    assert all(Path(item['path']).is_file() and directory in Path(item['path']).parents for item in files)
    assert [anchor.clicks for anchor in anchors] == [1, 1, 0, 1]


def test_chatgpt_page_download_failure_and_empty_download_are_reported(tmp_path, monkeypatch):
    anchor = Node(attrs={'href': 'sandbox:/mnt/data/report.md'}, text='report.md')
    latest = Node(children={'a[href], ' + browser.FILE_PREVIEW_SELECTOR: [anchor]})
    page = DownloadPage([FakeDownload('report.md', b'partial', failure='network reset')],
                        locators={'[data-message-id="answer"]': [latest]})
    wrapper = _download_wrapper(page, monkeypatch)
    with pytest.raises(browser.ChatGPTBrowserError) as exc:
        wrapper.download_generated_files(tmp_path / 'downloads', **DOWNLOAD_SCOPE)
    assert exc.value.code == 'download_failed' and 'network reset' in exc.value.message
    assert not any((tmp_path / 'downloads').glob('*'))

    page = DownloadPage([FakeDownload('empty.md', b'')],
                        locators={'[data-message-id="answer"]': [latest]})
    wrapper = _download_wrapper(page, monkeypatch)
    with pytest.raises(browser.ChatGPTBrowserError) as exc:
        wrapper.download_generated_files(tmp_path / 'downloads', **DOWNLOAD_SCOPE)
    assert exc.value.code == 'download_failed' and 'empty' in exc.value.message


# --- Launcher script tests (no real Chrome process) ---

def load_launcher():
    path = Path(__file__).resolve().parents[1] / 'scripts/chatgpt_chrome.py'
    spec = importlib.util.spec_from_file_location('chatgpt_chrome_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_launcher_configuration_detection_and_occupied_port(tmp_path, monkeypatch):
    module = load_launcher()
    monkeypatch.setattr(module, 'ROOT', tmp_path)
    monkeypatch.setattr(module, 'RUNTIME', tmp_path / 'dev')
    monkeypatch.setattr(module, 'STATE', tmp_path / 'dev/chatgpt-chrome.json')
    monkeypatch.setattr(module, 'LOG', tmp_path / 'dev/chatgpt-chrome.log')
    monkeypatch.setenv('CHATGPT_BROWSER_CDP_URL', 'http://127.0.0.1:9444')
    monkeypatch.setenv('CHATGPT_CHROME_PROFILE_DIR', 'local/profile')
    assert module.cdp_url() == 'http://127.0.0.1:9444'
    assert module.debug_port() == 9444
    assert module.profile_dir() == (tmp_path / 'local/profile').resolve()
    monkeypatch.setenv('CHATGPT_BROWSER_CDP_URL', 'http://example.com:9222')
    with pytest.raises(RuntimeError, match='loopback'):
        module.cdp_url()

    chrome = tmp_path / 'Chrome'
    chrome.write_text('#!/bin/sh\n')
    chrome.chmod(0o755)
    monkeypatch.setenv('CHATGPT_CHROME_PATH', str(chrome))
    assert module.chrome_path() == str(chrome)
    monkeypatch.setenv('CHATGPT_CHROME_PATH', str(tmp_path / 'missing'))
    with pytest.raises(RuntimeError, match='Google Chrome was not found'):
        module.chrome_path()

    monkeypatch.setenv('CHATGPT_BROWSER_CDP_URL', 'http://127.0.0.1:9333')
    monkeypatch.setattr(module, 'debug_port', lambda: 9333)
    monkeypatch.setattr(module, 'open_port', lambda port: True)
    with pytest.raises(RuntimeError, match='Port 9333 belongs'):
        module.launch()


def test_launcher_writes_record_and_refuses_duplicate_launch(tmp_path, monkeypatch):
    module = load_launcher()
    monkeypatch.setattr(module, 'ROOT', tmp_path)
    monkeypatch.setattr(module, 'RUNTIME', tmp_path / 'dev')
    monkeypatch.setattr(module, 'STATE', tmp_path / 'dev/chatgpt-chrome.json')
    monkeypatch.setattr(module, 'LOG', tmp_path / 'dev/chatgpt-chrome.log')
    monkeypatch.setattr(module, 'debug_port', lambda: 9333)
    monkeypatch.setattr(module, 'profile_dir', lambda: tmp_path / 'profile')
    chrome = tmp_path / 'Chrome'
    chrome.write_text('')
    monkeypatch.setattr(module, 'chrome_path', lambda: str(chrome))
    state = {'calls': 0}
    def fake_open_port(port):
        state['calls'] += 1
        return state['calls'] > 1
    monkeypatch.setattr(module, 'open_port', fake_open_port)
    monkeypatch.setattr(module, 'stamp', lambda pid: 'started')
    class Process:
        pid = 4321
    created = []
    def fake_popen(command, **kwargs):
        created.append((command, kwargs))
        return Process()
    monkeypatch.setattr(module.subprocess, 'Popen', fake_popen)
    record = module.launch()
    assert record['pid'] == 4321 and record['port'] == 9333
    assert json.loads(module.STATE.read_text()) == record
    command = created[0][0]
    assert any(arg.startswith('--user-data-dir=') for arg in command)
    assert '--remote-debugging-port=9333' in command
    assert '--remote-debugging-address=127.0.0.1' in command
    assert 'https://chatgpt.com/' in command
    with pytest.raises(RuntimeError, match='already running'):
        module.launch()
