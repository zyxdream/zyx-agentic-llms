"""Exercise capture in Chromium with every ChatGPT request intercepted."""

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse
import json

from playwright.sync_api import sync_playwright
import pytest

from backend.workspace import chatgpt_browser as browser
from tests.test_chatgpt_browser import browser_app, staged


CONVERSATION = 'https://chatgpt.com/c/offline-capture'
PROMPT = 'Prepare the register.'

PAGE = r"""
<main>
  <section data-turn="user" data-turn-id="old-user">
    <div data-message-author-role="user" data-message-id="old-user-message">Prepare the register.</div>
  </section>
  <section data-turn="assistant" data-turn-id="old-answer">
    <div data-message-author-role="assistant" data-message-id="old-answer-message">Earlier answer</div>
    <button aria-label="Open preview of report.md" data-file-id="old" onclick="preview(this)">Earlier file</button>
    <button data-testid="copy-turn-action-button">Copy</button>
  </section>
  <div id="insert"></div>
  <button aria-label="Download" onclick="fetch('/fixture/unrelated')">Unrelated Download</button>
  <button aria-label="Outputs" aria-controls="outputs" aria-expanded="false" onclick="
    this.setAttribute('aria-expanded','true'); document.getElementById('outputs').hidden=false">Outputs</button>
  <aside id="outputs" hidden>
    <a href="/backend-api/files/older-panel" data-source-turn-id="old-answer">Unrelated recent file</a>
    <a href="/backend-api/files/unowned">Unassociated file</a>
  </aside>
  <div id="upload-status"></div>
  <input type="file" aria-label="Attach files" multiple>
  <div id="prompt-textarea" contenteditable="true"></div>
  <button aria-label="Send prompt" id="send">Send</button>
</main>
<script>
const settings = SETTINGS;
const input = document.querySelector('input');
input.onchange = () => {
  document.getElementById('upload-status').innerText = 'Contract(2).pdf';
  fetch('/fixture/upload', {method:'POST'});
};
function localDownload(link, file, name) {
  link.href = URL.createObjectURL(new Blob(['# Saved ' + file + '\n'], {type: 'text/markdown'}));
  link.download = name;
  link.dataset.fileId = file;
  link.addEventListener('click', () => fetch('/fixture/download/' + file));
}
function preview(card) {
  const file = card.dataset.fileId;
  const dialog = document.createElement('dialog');
  dialog.dataset.fileId = file;
  dialog.innerHTML = '<h2>report.md</h2><button aria-label="Close viewer">Close</button>';
  dialog.querySelector('button').onclick = () => dialog.remove();
  if (!(file === 'second' && settings.fail)) {
    const download = document.createElement('button');
    download.setAttribute('aria-label','Download');
    download.textContent = 'Download file';
    download.onclick = () => {
      const link = document.createElement('a');
      localDownload(link, file, 'report.md');
      link.click();
    };
    dialog.append(download);
  }
  document.body.append(dialog);
  // Keep the viewer non-modal so the fixture also has an unrelated visible Download button.
  dialog.show();
}
function answer() {
  document.getElementById('insert').innerHTML =
    '<section data-turn="user" data-turn-id="new-user">' +
      '<div data-message-author-role="user" data-message-id="new-user-message"><div data-message-content>Prepare the register.</div></div>' +
      (settings.upload ? '<button aria-label="Contract(2).pdf" data-file-id="input">Contract(2).pdf</button>' : '') +
    '</section>' +
    '<section data-turn="assistant" data-turn-id="new-answer" data-response-annotation-target>' +
      '<div data-message-author-role="assistant" data-message-id="early-progress">Preparing the document' +
        '<a href="/backend-api/files/intermediate">Intermediate file</a></div>' +
      '<div id="final" data-message-author-role="assistant" data-message-id="new-answer-message"></div>' +
      '<div id="cards"></div><button id="stop" aria-label="Stop">Stop</button>' +
    '</section>';
  setTimeout(() => {
    if (settings.text) document.getElementById('final').innerHTML =
      '<div data-markdown-text-style="assistant-message"><p>The register is ready.</p></div>';
    document.getElementById('stop').outerHTML = '<button data-testid="copy-turn-action-button">Copy</button>';
    if (settings.later) document.getElementById('insert').insertAdjacentHTML('beforeend',
      '<section data-turn="user" data-turn-id="later-user"><div data-message-author-role="user" data-message-id="later-user-message">Prepare the register.</div></section>' +
      '<section data-turn="assistant" data-turn-id="later-answer"><div data-message-author-role="assistant" data-message-id="later-answer-message">A newer but unrelated answer</div>' +
      '<button aria-label="Open preview of report.md" data-file-id="later" onclick="preview(this)">Later file</button></section>');
  }, 35);
  if (settings.files) setTimeout(() => {
    document.getElementById('cards').innerHTML =
      '<button aria-label="Open preview of report.md" data-file-id="first" onclick="preview(this)">First</button>' +
      (settings.missing ? '' : '<button aria-label="Open preview of report.md" data-file-id="second" onclick="preview(this)">Second</button>') +
      '<a href="/backend-api/files/input">Input file</a><a href="https://example.com/citation.pdf" download>Citation</a>';
    document.getElementById('outputs').insertAdjacentHTML('beforeend',
      '<a href="/backend-api/files/first">Duplicate listing</a>' +
      '<a href="/backend-api/files/user-owned-panel" data-source-message-id="new-user-message">Input panel entry</a>' +
      '<a id="panel-file" data-source-message-id="new-answer-message">Panel only</a>');
    localDownload(document.getElementById('panel-file'), 'panel', 'panel.md');
  }, 125);
}
document.getElementById('send').onclick = async () => {
  const text = document.getElementById('prompt-textarea').innerText;
  await fetch('/fixture/send', {method:'POST', body:text});
  history.replaceState(null, '', '/c/offline-capture');
  document.getElementById('prompt-textarea').innerText = '';
  document.getElementById('upload-status').innerText = '';
  answer();
};
if (settings.reopened) answer();
</script>
"""


@pytest.fixture(scope='module')
def chromium():
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip('The local Playwright Chromium browser is unavailable.')
        instance = playwright.chromium.launch(headless=True, args=[
            '--disable-background-networking', '--host-resolver-rules=MAP * ~NOTFOUND'])
        try:
            yield instance
        finally:
            instance.close()


@pytest.fixture
def chatgpt_fixture(chromium, browser_app, monkeypatch):
    options = {'files': True, 'fail': False, 'missing': False, 'later': False, 'upload': True, 'text': True}
    events = []
    pages = []
    context = chromium.new_context(accept_downloads=True, service_workers='block')

    def route_request(route):
        parsed = urlparse(route.request.url)
        if parsed.hostname != 'chatgpt.com':
            events.append(('unexpected_host', parsed.hostname))
            route.abort()
        elif parsed.path in ('/', '/c/offline-capture'):
            data = {**options, 'reopened': parsed.path != '/'}
            route.fulfill(body=PAGE.replace('SETTINGS', json.dumps(data)), content_type='text/html')
        elif parsed.path.startswith('/fixture/'):
            event = ('download', parsed.path.rsplit('/', 1)[1]) if parsed.path.startswith('/fixture/download/') else (
                parsed.path, route.request.post_data)
            events.append(event)
            route.fulfill(status=204)
        else:
            route.fulfill(status=404)

    context.route('**/*', route_request)

    @contextmanager
    def open_page(cdp_url=None):
        page = context.new_page()
        pages.append(page)
        try:
            yield browser.ChatGPTPage(page, 400)
        finally:
            page.close()

    browser_app.config['CHATGPT_BROWSER_ACTION_TIMEOUT_SECONDS'] = 0.4
    monkeypatch.setattr(browser, '_open_chatgpt_page', open_page)
    monkeypatch.setattr(browser, 'QUIESCENCE_SECONDS', 0.025)
    monkeypatch.setattr(browser, 'POLL_MS', 20)
    try:
        yield SimpleNamespace(options=options, events=events, pages=pages)
    finally:
        context.close()


def test_capture_recovers_the_exact_turn_and_outputs_after_viewer_failure(chatgpt_fixture, tmp_path):
    fixture = chatgpt_fixture
    fixture.options['fail'] = True
    checkpoint = {}
    with pytest.raises(browser.ChatGPTBrowserError, match='Download control'):
        browser.run_turn(prompt=PROMPT, files=[staged(tmp_path)], download_dir=tmp_path / 'first',
                         timeout_seconds=5, checkpoint=checkpoint.update)
    assert fixture.pages[0].is_closed()
    assert checkpoint['conversation_url'] == CONVERSATION
    assert checkpoint['user_key'] == 'message:new-user-message'
    assert checkpoint['assistant_key'] == 'message:new-answer-message'
    assert checkpoint['expected_files'] == ['file:first', 'file:panel', 'file:second']

    fixture.options.update(fail=False, later=True)
    result = browser.resume_capture(state=checkpoint, download_dir=tmp_path / 'again', timeout_seconds=5)
    assert len(fixture.pages) == 2 and all(page.is_closed() for page in fixture.pages)
    assert result.response == 'The register is ready.'
    assert result.capture_outcome == 'captured'
    assert [file['filename'] for file in result.generated_files] == ['report.md', 'report-2.md', 'panel.md']
    assert [file['text'].strip() for file in result.generated_files] == [
        '# Saved first', '# Saved second', '# Saved panel']
    assert fixture.events == [('/fixture/upload', None), ('/fixture/send', PROMPT),
                              ('download', 'first'), ('download', 'first'),
                              ('download', 'second'), ('download', 'panel')]

    fixture.options['missing'] = True
    with pytest.raises(browser.ChatGPTBrowserError, match='previously shown'):
        browser.resume_capture(state=checkpoint, download_dir=tmp_path / 'missing', timeout_seconds=5)


@pytest.mark.parametrize('has_files', [False, True])
def test_completed_turn_can_deliver_only_text_or_only_files(chatgpt_fixture, tmp_path, has_files):
    chatgpt_fixture.options.update(files=has_files, upload=has_files, text=not has_files)
    files = [staged(tmp_path)] if has_files else []
    result = browser.run_turn(prompt=PROMPT, files=files, download_dir=tmp_path / 'downloads', timeout_seconds=4)
    assert result.response == ('' if has_files else 'The register is ready.')
    assert result.capture_outcome == ('captured' if has_files else 'no_output_found')
    assert len(result.generated_files) == (3 if has_files else 0)
    assert chatgpt_fixture.events.count(('/fixture/send', PROMPT)) == 1
