"""Exercise capture in Chromium with every ChatGPT request intercepted."""

from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
from zipfile import ZipFile
import base64
import hashlib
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
    <button aria-label="Contract(2).pdf" data-file-id="old-input">Contract(2).pdf</button>
    <button aria-label="Open preview of report.md" data-file-id="old" onclick="preview(this)">Earlier file</button>
    <button data-testid="copy-turn-action-button">Copy</button>
  </section>
  <div id="insert"></div>
  <button aria-label="Download" onclick="fetch('/fixture/unrelated')">Unrelated Download</button>
  <button aria-label="Download file" onclick="fetch('/fixture/unrelated')">Unrelated Download file</button>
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
if (settings.fresh_chat) document.querySelectorAll('[data-turn-id="old-user"], [data-turn-id="old-answer"]')
  .forEach(node => node.remove());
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
function downloadFromCard(button) {
  const link = document.createElement('a');
  localDownload(link, button.dataset.fileId, 'report.md');
  link.click();
}
function card(file, title) {
  const previewButton = '<button aria-label="Open preview of report.md" data-file-id="' + file +
    '" onclick="preview(this)">' + title + '</button>';
  if (!settings.bare_answer) return previewButton;
  return '<span class="group/resource-row">' + previewButton +
    '<button aria-label="Download file" onclick="downloadFromCard(this)" data-file-id="' + file + '">Download</button></span>';
}
function preview(card) {
  const file = card.dataset.fileId;
  const dialog = document.createElement('dialog');
  dialog.dataset.fileId = file;
  dialog.innerHTML = '<h2>report.md</h2><button aria-label="Close viewer">Close</button>';
  dialog.querySelector('button').onclick = () => dialog.remove();
  if (!settings.bare_answer && !(file === 'second' && settings.fail)) {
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
  // Keep the viewer non-modal so the fixture also has unrelated visible Download controls.
  dialog.show();
}
function renderEarlierTurns(changed) {
  if (!settings.bare_history) return;
  document.querySelectorAll('[data-turn-id="old-user"], [data-turn-id="old-answer"], .earlier-turn')
    .forEach(node => node.remove());
  const turns = [1, 2, 3].map(turn => {
    const prompt = settings.old_exact && turn === 3 ? 'Prepare the register.' : 'Earlier request ' + turn;
    const reply = changed && turn === 3 ? 'Earlier answer with a changed rendering' : 'Earlier answer ' + turn;
    return '<div class="earlier-turn">' + prompt + '</div>' +
      '<section class="earlier-turn" data-response-annotation-target>' +
      '<div data-markdown-text-style="assistant-message">' + reply + '</div>' +
      '<button aria-label="Open preview of old.md" data-file-id="older-' + turn +
      '" onclick="preview(this)">Earlier file</button></section>';
  }).join('');
  const unanswered = settings.old_tail && !changed ? '<div class="earlier-turn">Prepare the register.</div>' : '';
  document.getElementById('insert').insertAdjacentHTML('beforebegin', turns + unanswered);
}
function answer() {
  const alternateUser = settings.styled_user || settings.bare_user;
  const userTurn = alternateUser ? '<section data-testid="conversation-turn-17">' :
    '<section data-turn="user" data-turn-id="new-user">';
  const userBody = settings.bare_user ? '<div>' : settings.styled_user ? '<div data-markdown-text-style="user-message">' :
    '<div data-message-author-role="user" data-message-id="new-user-message"><div data-message-content>';
  const progress = settings.bare_answer ?
    '<div data-markdown-text-style="assistant-message">Preparing the document</div>' :
    '<div data-message-author-role="assistant" data-message-id="early-progress">Preparing the document' +
      '<a href="/backend-api/files/intermediate">Intermediate file</a></div>';
  const assistantMarkup =
    (settings.bare_answer ?
      progress + '<section data-response-annotation-target><div id="final"></div>' :
      '<section data-turn="assistant" data-turn-id="new-answer" data-response-annotation-target>' +
        progress + '<div id="final" data-message-author-role="assistant" data-message-id="new-answer-message"></div>') +
      '<div id="cards"></div><button id="stop" aria-label="Stop">Stop</button></section>';
  const insert = document.getElementById('insert');
  insert.innerHTML =
    (settings.bare_user ? '<div id="user-attachment"></div>' : '') +
    userTurn + userBody + 'Prepare the register.</div>' + (alternateUser ? '' : '</div>') +
      (settings.bare_user ? '' : '<div id="user-attachment"></div>') + '</section>';
  const user = document.querySelector('[data-turn-id="new-user"], [data-testid="conversation-turn-17"]');
  if (settings.duplicate) user.insertAdjacentHTML('afterend', user.outerHTML.replace('id="user-attachment"', ''));
  if (settings.ambiguous) user.insertAdjacentHTML('afterend', user.outerHTML.replaceAll('new-user','another-user'));
  if (settings.upload && !settings.missing_chip) setTimeout(() => {
    document.getElementById('user-attachment').innerHTML =
      '<button aria-label="Contract(2).pdf" data-file-id="input">Contract(2).pdf</button>';
  }, settings.chip_delay || 0);
  function showAssistant() {
    document.getElementById('pending-stop')?.remove();
    insert.insertAdjacentHTML('beforeend', assistantMarkup);
    if (settings.remove_user_on_assistant) user.remove();
    if (settings.change_url_on_assistant) history.replaceState(null, '', '/c/another-conversation');
    if (settings.ambiguous_on_assistant) user.insertAdjacentHTML('afterend',
      user.outerHTML.replaceAll('new-user', 'another-user'));
    if (settings.extra_answer_on_assistant) insert.insertAdjacentHTML('beforeend',
      '<section data-response-annotation-target><div data-markdown-text-style="assistant-message">An unrelated answer</div></section>');
    setTimeout(() => {
      if (settings.text) document.getElementById('final').innerHTML =
        '<div data-markdown-text-style="assistant-message"><p>The register is ready.</p></div>';
      document.getElementById('stop').outerHTML = settings.bare_answer ? '' :
        '<button data-testid="copy-turn-action-button">Copy</button>';
      if (settings.extra_answer) document.getElementById('insert').insertAdjacentHTML('beforeend',
        '<section data-response-annotation-target><div data-markdown-text-style="assistant-message">' +
        'An unrelated answer</div></section>');
      if (settings.later) document.getElementById('insert').insertAdjacentHTML('beforeend',
        '<section data-turn="user" data-turn-id="later-user"><div data-message-author-role="user" data-message-id="later-user-message">Prepare the register.</div></section>' +
        '<section data-turn="assistant" data-turn-id="later-answer"><div data-message-author-role="assistant" data-message-id="later-answer-message">A newer but unrelated answer</div>' +
        '<button aria-label="Open preview of report.md" data-file-id="later" onclick="preview(this)">Later file</button></section>');
    }, 35);
    if (settings.files) setTimeout(() => {
      document.getElementById('cards').innerHTML =
        card('first', 'First') + (settings.missing ? '' : card('second', 'Second')) +
        (settings.upload ? '<a href="/backend-api/files/input">Input file</a>' : '') +
        '<a href="https://example.com/citation.pdf" download>Citation</a>';
      document.getElementById('outputs').insertAdjacentHTML('beforeend',
        '<a href="/backend-api/files/first">Duplicate listing</a>' +
        '<a href="/backend-api/files/user-owned-panel" data-source-message-id="new-user-message">Input panel entry</a>' +
        (settings.bare_answer ? '' : '<a id="panel-file" data-source-message-id="new-answer-message">Panel only</a>'));
      if (!settings.bare_answer) localDownload(document.getElementById('panel-file'), 'panel', 'panel.md');
    }, 125);
  }
  if (settings.assistant_delay_ms || settings.unidentified_assistant) {
    insert.insertAdjacentHTML('beforeend', '<button id="pending-stop" aria-label="Stop">Stop</button>');
    if (settings.unidentified_assistant) insert.insertAdjacentHTML('beforeend',
      '<div data-markdown-text-style="assistant-message">A visible reply without a usable identity.</div>');
    else setTimeout(showAssistant, settings.assistant_delay_ms);
  } else showAssistant();
}
function libraryAnswer() {
  const version = settings.library_version ? '&version_id=u3' : '';
  const toolbar = '<div><button aria-label="Copy">Copy</button><button aria-label="Feedback">Feedback</button></div>';
  document.getElementById('insert').innerHTML = '<div><div>Prepare the register.</div>' +
    '<button aria-label="Copy message">Copy message</button><div id="user-attachment"></div></div>' +
    '<div class="response-wrapper"><section data-response-annotation-target>' +
    '<div data-markdown-text-style="assistant-message" id="library-response">Working on the register.</div>' +
    '</section>' + (settings.missing_toolbar ? '' : toolbar) + '</div>' +
    '<button aria-label="Stop" id="library-stop">Stop</button>';
  if (settings.upload) document.getElementById('user-attachment').innerHTML =
    '<button aria-label="Contract(2).pdf" data-file-id="input">Contract(2).pdf</button>';
  setTimeout(() => {
    const file = settings.changed_library_link ? 'libfile_other' : 'libfile_register';
    document.getElementById('library-response').innerHTML = '<p>The register is ready.</p>' +
      '<a href="/library?file_id=' + file + version + '&account_id=fixture">Register.docx</a>';
    document.getElementById('library-stop').remove();
    if (settings.later || settings.missing_toolbar) {
      document.getElementById('insert').insertAdjacentHTML('beforeend',
        '<div><div>Review the register again.</div><button aria-label="Copy message">Copy message</button></div>' +
        '<div class="response-wrapper"><section data-response-annotation-target>' +
        '<div data-markdown-text-style="assistant-message">A later revision. ' +
        '<a href="/library?file_id=libfile_register">Register.docx</a></div></section>' + toolbar + '</div>');
    }
  }, 160);
}
function renderAnswer() {
  if (settings.library) libraryAnswer();
  else answer();
}
document.getElementById('send').onclick = async () => {
  const text = document.getElementById('prompt-textarea').innerText;
  await fetch('/fixture/send', {method:'POST', body:text});
  if (settings.changed_url) history.replaceState(null, '', '/c/another-conversation');
  else setTimeout(() => history.replaceState(null, '', '/c/offline-capture'), settings.url_delay || 0);
  document.getElementById('prompt-textarea').innerText = '';
  document.getElementById('upload-status').innerText = '';
  if (settings.rerender_old_user) document.querySelector('[data-message-id="old-user-message"]')
    .setAttribute('data-message-id', 'remounted-old-user-message');
  renderEarlierTurns(true);
  if (!settings.hide_live_turn) renderAnswer();
};
renderEarlierTurns(settings.reopened);
if (settings.reopened) renderAnswer();
</script>
"""


def register_docx():
    output = BytesIO()
    with ZipFile(output, 'w') as docx:
        docx.writestr('word/document.xml',
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:body><w:p><w:r><w:t>Verified register revision</w:t></w:r></w:p></w:body></w:document>')
    return output.getvalue()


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
    document = register_docx()
    context = chromium.new_context(accept_downloads=True, service_workers='block')

    def route_request(route):
        parsed = urlparse(route.request.url)
        if parsed.hostname != 'chatgpt.com':
            events.append(('unexpected_host', parsed.hostname))
            route.abort()
        elif parsed.path in ('/', '/c/offline-capture'):
            reopened = parsed.path != '/' and (not options.get('follow_up') or ('/fixture/send', PROMPT) in events)
            data = {**options, 'reopened': reopened}
            route.fulfill(body=PAGE.replace('SETTINGS', json.dumps(data)), content_type='text/html')
        elif parsed.path == '/library':
            query = parse_qs(parsed.query)
            revision = query.get('version_id', [''])[0]
            events.append(('library', revision))
            file_id = 'libfile_wrong' if options.get('wrong_library_file') else 'libfile_register'
            actual_revision = 'u4' if options.get('wrong_library_revision') else revision
            button = '' if options.get('fail') else '<button aria-label="Download" onclick="downloadRegister()">Download</button>'
            if options.get('library_overlay'):
                title = 'Other.docx' if options.get('wrong_library_title') else 'Register.docx'
                version = f' data-file-version-id="{actual_revision}"' if actual_revision else ''
                viewer = f'''<section data-artifact-search-surface="true">
                    <header data-testid="viewer-header" data-viewer-placement="overlay">
                        <span data-viewer-header-overflow-action="download">{button}</span>
                    </header>
                    <div data-testid="docx-preview-panel" aria-hidden="false" aria-label="{title}"{version}>Preview</div>
                </section>'''
                if options.get('duplicate_library_overlay'):
                    viewer += viewer
                if options.get('wrong_library_address'):
                    viewer += "<script>history.replaceState(null, '', '/library?file_id=libfile_other')</script>"
            else:
                viewer = f'''<section role="dialog" data-file-id="{file_id}" data-file-version-id="{actual_revision}">
                    <h2>Register.docx</h2>{button}</section>'''
            route.fulfill(body=f'''<main><button aria-label="Download" onclick="fetch('/fixture/unrelated')">Wrong file</button>
                <aside aria-label="Register.docx" data-file-id="libfile_other">
                    <button aria-label="Download" onclick="fetch('/fixture/unrelated')">Same name, other file</button>
                </aside>{viewer}</main>
                <script>function downloadRegister() {{
                  const bytes = Uint8Array.from(atob('{base64.b64encode(document).decode()}'), char => char.charCodeAt(0));
                  const link = document.createElement('a');
                  link.href = URL.createObjectURL(new Blob([bytes], {{type: 'application/octet-stream'}}));
                  link.download = 'Register.docx';
                  link.onclick = () => fetch('/fixture/download/register.docx');
                  link.click();
                }}</script>''', content_type='text/html')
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
        yield SimpleNamespace(options=options, events=events, pages=pages, document=document)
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


def test_library_capture_retries_the_same_finished_turn_without_upload_or_send(chatgpt_fixture, tmp_path):
    fixture = chatgpt_fixture
    fixture.options.update(library=True, fail=True)
    checkpoint = {}
    with pytest.raises(browser.ChatGPTBrowserError, match='Download control'):
        browser.run_turn(prompt=PROMPT, files=[staged(tmp_path)], download_dir=tmp_path / 'first',
                         timeout_seconds=5, checkpoint=checkpoint.update)
    assert fixture.pages[0].is_closed()
    assert checkpoint['user_key'] == 'prompt:' + browser._prompt_hash(PROMPT)
    assert 'The register is ready.' in checkpoint['response']
    assert checkpoint['expected_files'] == ['library:libfile_register']
    assert not list((tmp_path / 'first').iterdir())

    fixture.options.update(fail=False, wrong_library_file=True)
    with pytest.raises(browser.ChatGPTBrowserError, match='Download control'):
        browser.resume_capture(state=checkpoint, download_dir=tmp_path / 'wrong', timeout_seconds=5)
    assert ('download', 'register.docx') not in fixture.events
    fixture.options['wrong_library_file'] = False
    recovered = browser.resume_capture(state=checkpoint, download_dir=tmp_path / 'retry', timeout_seconds=5)
    assert recovered.response == checkpoint['response']
    assert recovered.capture_outcome == 'captured'
    output, = recovered.generated_files
    assert output['filename'] == 'Register.docx' and output['file_size'] == len(fixture.document)
    assert output['sha256'] == hashlib.sha256(fixture.document).hexdigest()
    assert fixture.events == [('/fixture/upload', None), ('/fixture/send', PROMPT),
                              ('library', ''), ('library', ''), ('library', ''), ('download', 'register.docx')]


def test_library_overlay_recovers_after_the_saved_reply_moves(chatgpt_fixture, tmp_path, monkeypatch):
    fixture = chatgpt_fixture
    fixture.options.update(library=True, library_overlay=True, fail=True)
    checkpoint = {}
    with pytest.raises(browser.ChatGPTBrowserError, match='one usable Download control'):
        browser.run_turn(prompt=PROMPT, files=[staged(tmp_path)], download_dir=tmp_path / 'first',
                         timeout_seconds=5, checkpoint=checkpoint.update)
    assert fixture.pages[0].is_closed()
    assert checkpoint['expected_files'] == ['library:libfile_register']
    original_response = checkpoint['response']

    locate = browser.ChatGPTPage._message_element
    moved = False

    def remount_reply(page, key, candidate=None):
        nonlocal moved
        if moved or key != checkpoint['assistant_key'] or not candidate:
            return locate(page, key, candidate)
        moved = True
        page.page.evaluate('''path => {
          const body = document.querySelector(path);
          const spacer = document.createElement('div');
          spacer.textContent = 'Different content';
          body.before(spacer);
        }''', candidate['renderedPath'])
        return locate(page, key, candidate)

    monkeypatch.setattr(browser.ChatGPTPage, '_message_element', remount_reply)
    fixture.options['fail'] = False
    recovered = browser.resume_capture(state=checkpoint, download_dir=tmp_path / 'retry', timeout_seconds=5)
    assert moved and recovered.response == original_response
    output, = recovered.generated_files
    assert output['filename'] == 'Register.docx' and output['file_size'] == len(fixture.document)
    assert output['sha256'] == hashlib.sha256(fixture.document).hexdigest()
    assert fixture.events == [('/fixture/upload', None), ('/fixture/send', PROMPT),
                              ('library', ''), ('library', ''), ('download', 'register.docx')]


@pytest.mark.parametrize('option,reason', [
    ('wrong_library_address', 'opened Library page did not identify'),
    ('wrong_library_title', 'filename did not match'),
    ('duplicate_library_overlay', 'multiple Library document previews'),
])
def test_library_overlay_rejects_unverified_documents(chatgpt_fixture, tmp_path, option, reason):
    fixture = chatgpt_fixture
    fixture.options.update({'library': True, 'library_overlay': True, 'upload': False, option: True})
    checkpoint = {}
    with pytest.raises(browser.ChatGPTBrowserError, match=reason) as error:
        browser.run_turn(prompt=PROMPT, files=[], download_dir=tmp_path / 'files', timeout_seconds=5,
                         checkpoint=checkpoint.update)
    assert error.value.code == 'download_failed' and checkpoint['expected_files'] == ['library:libfile_register']
    assert fixture.events == [('/fixture/send', PROMPT), ('library', '')]


def test_library_resume_rejects_a_changed_link_with_the_same_reply_text(chatgpt_fixture, tmp_path):
    fixture = chatgpt_fixture
    fixture.options.update(library=True, library_overlay=True, upload=False, fail=True)
    checkpoint = {}
    with pytest.raises(browser.ChatGPTBrowserError, match='one usable Download control'):
        browser.run_turn(prompt=PROMPT, files=[], download_dir=tmp_path / 'first', timeout_seconds=5,
                         checkpoint=checkpoint.update)
    original_response = checkpoint['response']
    fixture.options.update(fail=False, changed_library_link=True)
    with pytest.raises(browser.ChatGPTBrowserError, match='response content has changed'):
        browser.resume_capture(state=checkpoint, download_dir=tmp_path / 'retry', timeout_seconds=5)
    assert checkpoint['response'] == original_response
    assert fixture.events == [('/fixture/send', PROMPT), ('library', '')]


@pytest.mark.parametrize('versioned', [False, True])
@pytest.mark.parametrize('overlay', [False, True], ids=['dialog', 'overlay'])
def test_library_recovery_of_earlier_turn_requires_a_verified_revision(chatgpt_fixture, tmp_path, versioned, overlay):
    fixture = chatgpt_fixture
    fixture.options.update(library=True, library_overlay=overlay, library_version=versioned, upload=False, fail=True)
    checkpoint = {}
    with pytest.raises(browser.ChatGPTBrowserError, match='Download control'):
        browser.run_turn(prompt=PROMPT, files=[], download_dir=tmp_path / 'first',
                         timeout_seconds=5, checkpoint=checkpoint.update)
    fixture.options.update(fail=False, later=True)
    if versioned:
        fixture.options['wrong_library_revision'] = True
        with pytest.raises(browser.ChatGPTBrowserError, match='Download control'):
            browser.resume_capture(state=checkpoint, download_dir=tmp_path / 'wrong', timeout_seconds=5)
        assert ('download', 'register.docx') not in fixture.events
        fixture.options['wrong_library_revision'] = False
        result = browser.resume_capture(state=checkpoint, download_dir=tmp_path / 'correct', timeout_seconds=5)
        assert 'The register is ready.' in result.response and 'later revision' not in result.response
        assert fixture.events.count(('download', 'register.docx')) == 1
    else:
        with pytest.raises(browser.ChatGPTBrowserError, match='revision for this earlier turn') as error:
            browser.resume_capture(state=checkpoint, download_dir=tmp_path / 'retry', timeout_seconds=5)
        assert error.value.code == 'download_revision_unverified'
        assert fixture.events == [('/fixture/send', PROMPT), ('library', '')]
    assert fixture.events.count(('/fixture/send', PROMPT)) == 1
    assert ('/fixture/upload', None) not in fixture.events


def test_later_turn_toolbar_does_not_complete_the_saved_reply(chatgpt_fixture, tmp_path):
    fixture = chatgpt_fixture
    fixture.options.update(library=True, missing_toolbar=True, upload=False)
    with pytest.raises(browser.ChatGPTBrowserError, match='no completion controls') as error:
        browser.run_turn(prompt=PROMPT, files=[], download_dir=tmp_path / 'files', timeout_seconds=2)
    assert error.value.code == 'response_timeout'
    assert fixture.events == [('/fixture/send', PROMPT)]


def test_confirmation_waits_for_url_and_attachment_and_merges_duplicate_user_renderings(
        chatgpt_fixture, tmp_path, monkeypatch):
    monkeypatch.setattr(browser, 'SUBMISSION_CONFIRM_TIMEOUT_MS', 1600)
    chatgpt_fixture.options.update(url_delay=525, chip_delay=625, duplicate=True)
    changes = []
    result = browser.run_turn(prompt=PROMPT, files=[staged(tmp_path)], download_dir=tmp_path / 'files',
                              timeout_seconds=5, checkpoint=lambda value: changes.append(dict(value)))
    provisional = next(change for change in changes if 'observed_conversation_url' in change)
    assert provisional['observed_conversation_url'] == CONVERSATION and 'user_key' not in provisional
    assert result.capture_outcome == 'captured'
    assert [event[0] for event in chatgpt_fixture.events].count('/fixture/send') == 1


@pytest.mark.parametrize('styled_user', [False, True], ids=['message-id', 'prompt-fingerprint'])
def test_delayed_assistant_uses_remaining_turn_budget(chatgpt_fixture, tmp_path, monkeypatch, styled_user):
    monkeypatch.setattr(browser, 'SUBMISSION_CONFIRM_TIMEOUT_MS', 150)
    fixture = chatgpt_fixture
    fixture.options.update(fresh_chat=True, styled_user=styled_user, assistant_delay_ms=650)
    checkpoint = {}
    result = browser.run_turn(prompt=PROMPT, files=[staged(tmp_path)], download_dir=tmp_path / 'files',
                              timeout_seconds=4, checkpoint=checkpoint.update)
    assert checkpoint['pre_send'] == {'last_turn_key': None, 'matching_prompt_count': 0}
    assert checkpoint['user_key'] == ('prompt:' + browser._prompt_hash(PROMPT) if styled_user else 'message:new-user-message')
    assert checkpoint['submission_failure'] is None and checkpoint['submission_diagnostics'] is None
    assert result.response == 'The register is ready.' and result.capture_outcome == 'captured'
    assert fixture.events.count(('/fixture/send', PROMPT)) == 1
    assert fixture.events.count(('/fixture/upload', None)) == 1
    assert [item['text'].strip() for item in result.generated_files] == ['# Saved first', '# Saved second', '# Saved panel']


@pytest.mark.parametrize('unidentified', [False, True], ids=['no-assistant-element', 'unidentified-assistant'])
def test_assistant_identity_timeout_saves_safe_diagnostics(chatgpt_fixture, tmp_path, monkeypatch, unidentified):
    monkeypatch.setattr(browser, 'SUBMISSION_CONFIRM_TIMEOUT_MS', 150)
    fixture = chatgpt_fixture
    fixture.options.update(fresh_chat=True, upload=False, files=False, assistant_delay_ms=10_000,
                           unidentified_assistant=unidentified)
    checkpoint = {}
    with pytest.raises(browser.ChatGPTBrowserError) as raised:
        browser.run_turn(prompt=PROMPT, files=[], download_dir=tmp_path / 'files', timeout_seconds=1.2,
                         checkpoint=checkpoint.update)
    assert raised.value.code == 'submission_unconfirmed'
    assert raised.value.details['reason'] == 'assistant_turn_missing'
    diagnostics = checkpoint['submission_diagnostics']
    assert diagnostics['assistant_wait_extended'] is True
    assert diagnostics['elapsed_ms'] > 3 * browser.SUBMISSION_CONFIRM_TIMEOUT_MS
    assert diagnostics['matched_user_identity_kind'] == 'message'
    assert diagnostics['assistant_rows_after_match'] == int(unidentified)
    assert diagnostics['identified_assistant_scopes_after_match'] == 0
    assert diagnostics['stop_visible'] is True
    assert diagnostics['message_markers']['data-message-author-role'] == ['user']
    assert PROMPT not in json.dumps(diagnostics)
    assert 'A visible reply' not in json.dumps(diagnostics)
    assert 'user_key' not in checkpoint and 'response' not in checkpoint
    assert fixture.events == [('/fixture/send', PROMPT)] and fixture.pages[0].is_closed()


def test_verify_only_waits_for_delayed_assistant_without_resending(chatgpt_fixture, tmp_path, monkeypatch):
    monkeypatch.setattr(browser, 'SUBMISSION_CONFIRM_TIMEOUT_MS', 150)
    fixture = chatgpt_fixture
    fixture.options.update(fresh_chat=True, unidentified_assistant=True, files=False)
    checkpoint = {}
    with pytest.raises(browser.ChatGPTBrowserError) as raised:
        browser.run_turn(prompt=PROMPT, files=[staged(tmp_path)], download_dir=tmp_path / 'first',
                         timeout_seconds=1.2, checkpoint=checkpoint.update)
    assert raised.value.details['reason'] == 'assistant_turn_missing'
    assert checkpoint['submission_diagnostics']['assistant_wait_extended'] is True
    fixture.options.update(unidentified_assistant=False, assistant_delay_ms=650)
    result = browser.resume_capture(state=checkpoint, download_dir=tmp_path / 'reopened',
                                    timeout_seconds=4, checkpoint=checkpoint.update)
    assert result.response == 'The register is ready.'
    assert checkpoint['submission_diagnostics'] is None and checkpoint['submission_failure'] is None
    assert fixture.events == [('/fixture/upload', None), ('/fixture/send', PROMPT)]
    assert len(fixture.pages) == 2 and all(page.is_closed() for page in fixture.pages)


@pytest.mark.parametrize('change,reason', [
    ('remove_user_on_assistant', 'user_message_missing'),
    ('change_url_on_assistant', 'conversation_changed'),
    ('missing_chip', 'attachments_mismatch'),
    ('ambiguous_on_assistant', 'ambiguous_user_message'),
    ('extra_answer_on_assistant', 'assistant_turn_ambiguous'),
])
def test_extended_wait_rechecks_turn_identity_and_attachments(chatgpt_fixture, tmp_path, monkeypatch, change, reason):
    monkeypatch.setattr(browser, 'SUBMISSION_CONFIRM_TIMEOUT_MS', 150)
    fixture = chatgpt_fixture
    fixture.options.update(fresh_chat=True, assistant_delay_ms=500, files=False)
    fixture.options[change] = True
    checkpoint = {}
    with pytest.raises(browser.ChatGPTBrowserError) as raised:
        browser.run_turn(prompt=PROMPT, files=[staged(tmp_path)], download_dir=tmp_path / 'files',
                         timeout_seconds=1.5, checkpoint=checkpoint.update)
    assert raised.value.code == 'submission_unconfirmed' and raised.value.details['reason'] == reason
    assert checkpoint['submission_diagnostics']['assistant_wait_extended'] is True
    assert 'user_key' not in checkpoint and 'assistant_key' not in checkpoint
    assert fixture.events == [('/fixture/upload', None), ('/fixture/send', PROMPT)]


def test_stable_last_turn_allows_older_rendering_changes_and_repeated_prompt(chatgpt_fixture, tmp_path):
    fixture = chatgpt_fixture
    fixture.options.update(follow_up=True, rerender_old_user=True, files=False, upload=False)
    checkpoint = {}
    result = browser.run_turn(prompt=PROMPT, files=[], conversation_url=CONVERSATION,
                              download_dir=tmp_path / 'files', timeout_seconds=5, checkpoint=checkpoint.update)
    assert checkpoint['pre_send'] == {'last_turn_key': 'message:old-answer-message', 'matching_prompt_count': 1}
    assert 'message:old-user-message' in checkpoint['boundary']
    assert checkpoint['user_key'] == 'message:new-user-message'
    assert result.response == 'The register is ready.' and fixture.events == [('/fixture/send', PROMPT)]


@pytest.mark.parametrize('markup', ['styled_user', 'bare_user'])
def test_unconfirmed_turn_can_reopen_observed_url_without_uploading_or_sending(
        chatgpt_fixture, tmp_path, monkeypatch, markup):
    monkeypatch.setattr(browser, 'SUBMISSION_CONFIRM_TIMEOUT_MS', 400)
    chatgpt_fixture.options.update(ambiguous=True)
    checkpoint = {}
    with pytest.raises(browser.ChatGPTBrowserError) as error:
        browser.run_turn(prompt=PROMPT, files=[staged(tmp_path)], download_dir=tmp_path / 'first',
                         timeout_seconds=4, checkpoint=checkpoint.update)
    assert error.value.details['reason'] == 'ambiguous_user_message'
    assert checkpoint['observed_conversation_url'] == CONVERSATION
    assert 'user_key' not in checkpoint and chatgpt_fixture.pages[0].is_closed()

    chatgpt_fixture.options.update({'ambiguous': False, markup: True, 'bare_answer': markup == 'bare_user'})
    result = browser.resume_capture(state=checkpoint, download_dir=tmp_path / 'resumed',
                                    timeout_seconds=5, checkpoint=checkpoint.update)
    assert checkpoint['conversation_url'] == CONVERSATION
    assert checkpoint['user_key'] == 'prompt:' + browser._prompt_hash(PROMPT)
    assert checkpoint['submission_failure'] is None and result.capture_outcome == 'captured'
    if markup == 'bare_user':
        assert checkpoint['assistant_key'].startswith('rendered-answer:')
        assert len(result.generated_files) == 2
        assert chatgpt_fixture.events == [('/fixture/upload', None), ('/fixture/send', PROMPT),
                                          ('download', 'first'), ('download', 'second')]
    assert chatgpt_fixture.events.count(('/fixture/send', PROMPT)) == 1
    assert chatgpt_fixture.events.count(('/fixture/upload', None)) == 1


def test_attachment_in_earlier_answer_does_not_confirm_unmarked_user_turn(
        chatgpt_fixture, tmp_path, monkeypatch):
    monkeypatch.setattr(browser, 'SUBMISSION_CONFIRM_TIMEOUT_MS', 400)
    chatgpt_fixture.options.update(bare_user=True, missing_chip=True)
    checkpoint = {}
    with pytest.raises(browser.ChatGPTBrowserError) as error:
        browser.run_turn(prompt=PROMPT, files=[staged(tmp_path)], download_dir=tmp_path / 'files',
                         timeout_seconds=4, checkpoint=checkpoint.update)
    assert error.value.details['reason'] == 'attachments_mismatch'
    assert checkpoint['observed_conversation_url'] == CONVERSATION and 'user_key' not in checkpoint
    assert checkpoint['attachment_check']['expected_names_visible_on_page'] == 1
    assert checkpoint['submission_diagnostics']['assistant_wait_extended'] is False


@pytest.mark.parametrize('recover', [False, True], ids=['confirm-after-send', 'verify-after-reopen'])
def test_follow_up_survives_rerendered_unmarked_history(chatgpt_fixture, tmp_path, monkeypatch, recover):
    monkeypatch.setattr(browser, 'SUBMISSION_CONFIRM_TIMEOUT_MS', 500)
    fixture = chatgpt_fixture
    fixture.options.update(follow_up=True, bare_history=True, bare_user=True, bare_answer=True, upload=False,
                           hide_live_turn=recover)
    checkpoint = {}
    args = {'prompt': PROMPT, 'files': [], 'conversation_url': CONVERSATION, 'timeout_seconds': 5,
            'checkpoint': checkpoint.update}
    if recover:
        with pytest.raises(browser.ChatGPTBrowserError) as raised:
            browser.run_turn(download_dir=tmp_path / 'first', **args)
        assert raised.value.details['reason'] == 'user_message_missing'
        assert checkpoint['observed_conversation_url'] == CONVERSATION and 'user_key' not in checkpoint
        assert fixture.pages[0].is_closed()
        result = browser.resume_capture(state=checkpoint, download_dir=tmp_path / 'recovered',
                                        timeout_seconds=5, checkpoint=checkpoint.update)
        assert len(fixture.pages) == 2
    else:
        result = browser.run_turn(download_dir=tmp_path / 'first', **args)

    assert len(checkpoint['boundary']) == 3
    assert all(key.startswith('rendered-answer:') for key in checkpoint['boundary'])
    assert checkpoint['pre_send'] == {'last_turn_key': None, 'matching_prompt_count': 0}
    assert checkpoint['user_key'] == 'prompt:' + browser._prompt_hash(PROMPT)
    assert result.capture_outcome == 'captured' and result.response == 'The register is ready.'
    assert [file['text'].strip() for file in result.generated_files] == ['# Saved first', '# Saved second']
    assert fixture.events == [('/fixture/send', PROMPT), ('download', 'first'), ('download', 'second')]


@pytest.mark.parametrize('change, reason, preexisting', [
    ('old_exact', 'ambiguous_user_message', 1),
    ('old_tail', 'ambiguous_user_message', 1),
    ('ambiguous', 'ambiguous_user_message', 0),
    ('extra_answer', 'assistant_turn_ambiguous', 0),
    ('changed_url', 'conversation_changed', 0),
])
def test_follow_up_rejects_unsafe_unmarked_match(chatgpt_fixture, tmp_path, monkeypatch, change, reason, preexisting):
    monkeypatch.setattr(browser, 'SUBMISSION_CONFIRM_TIMEOUT_MS', 400)
    fixture = chatgpt_fixture
    fixture.options.update(follow_up=True, bare_history=True, bare_user=True, bare_answer=True, upload=False)
    fixture.options[change] = True
    checkpoint = {}
    with pytest.raises(browser.ChatGPTBrowserError) as raised:
        browser.run_turn(prompt=PROMPT, files=[], conversation_url=CONVERSATION, download_dir=tmp_path / 'files',
                         timeout_seconds=4, checkpoint=checkpoint.update)
    assert raised.value.details['reason'] == reason
    assert checkpoint['pre_send']['matching_prompt_count'] == preexisting
    assert checkpoint['submission_diagnostics']['assistant_wait_extended'] is False
    assert 'user_key' not in checkpoint and 'assistant_key' not in checkpoint
    assert fixture.events == [('/fixture/send', PROMPT)]
