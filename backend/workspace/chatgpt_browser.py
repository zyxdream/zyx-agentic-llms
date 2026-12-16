"""Drive a dedicated, persistent Chrome profile on chatgpt.com over local CDP.

The browser is owned by ``scripts/chatgpt_chrome.py``; this module never
launches, closes, or reads cookies from it. Each turn opens an isolated tab,
uploads staged originals, sends the exact user prompt, waits for completion,
and returns the response, Canvas draft, verified downloads and conversation URL.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import time
from urllib.parse import urlparse

from celery.exceptions import SoftTimeLimitExceeded
from flask import current_app, has_app_context

from backend.util.generated_file_extraction import extract_generated_file
from backend.util.python_execution import MAX_OUTPUT_BYTES

BASE_URL = 'https://chatgpt.com/'
DEFAULT_CDP_URL = 'http://127.0.0.1:9333'
MAX_DOWNLOADS = 20
QUIESCENCE_SECONDS = 1.5
CANVAS_QUIESCENCE_SECONDS = 1.0
POLL_MS = 250
_REPO_ROOT = Path(__file__).resolve().parents[2]

# Centralized DOM locators. Update only this section when ChatGPT markup moves.
COMPOSER_SELECTOR = ('#prompt-textarea, [data-testid="composer-input"], '
                     '[contenteditable="true"][data-lexical-editor="true"], '
                     'div.ProseMirror[contenteditable="true"]')
SEND_BUTTON_SELECTOR = ('button[data-testid="send-button"], button[aria-label="Send prompt"], '
                        'button[aria-label*="Send message"], button[aria-label="Send"]')
STOP_BUTTON_SELECTOR = ('button[data-testid="stop-button"], button[aria-label="Stop streaming"], '
                        'button[aria-label*="Stop generating"], button[aria-label*="Stop streaming"], '
                        'button[aria-label="Stop"]')
LOGIN_SELECTOR = ('button:has-text("Log in"), a:has-text("Log in"), '
                  'button:has-text("Sign up"), a:has-text("Sign up"), '
                  '[data-testid="login-button"]')
CHALLENGE_SELECTOR = ('iframe[src*="challenges.cloudflare.com"], #challenge-form, '
                      '[data-testid*="challenge"]')
ATTACH_BUTTON_SELECTOR = ('button[aria-label*="Attach"], button[data-testid="attach-files-button"], '
                          'button[aria-label*="Upload"]')
ATTACH_MENU_SELECTOR = 'button[aria-label="Add files and more"]'
ATTACH_MENU_UPLOAD_SELECTOR = 'text="Add photos & files"'
FILE_INPUT_SELECTOR = 'input[type="file"]'
DOCUMENT_FILE_INPUT_SELECTOR = 'input[type="file"][aria-label="Attach files"]'
UPLOAD_PROGRESS_SELECTOR = ('[data-testid*="upload-progress"], [data-testid*="upload-spinner"], '
                            '[aria-label*="Uploading"]')
ASSISTANT_SELECTOR = ('[data-message-author-role="assistant"], '
                      '[data-markdown-text-style="assistant-message"]')
RESPONSE_CONTAINER_SELECTOR = 'xpath=ancestor-or-self::*[@data-response-annotation-target][1]'
FILE_PREVIEW_SELECTOR = 'button[aria-label^="Open preview of "]'
FILE_PREVIEW_DOWNLOAD_SELECTOR = 'button[aria-label="Download"]'
FILE_PREVIEW_CLOSE_SELECTOR = 'button[aria-label="Close viewer"]'
ERROR_SELECTOR = ('[data-testid="conversation-turn-error"], [data-testid="error-message"], '
                  '[role="alert"]:has-text("went wrong"), [role="alert"]:has-text("Error"), '
                  '[role="alert"]:has-text("failed"), [role="alert"]:has-text("limit")')
NEW_CHAT_SELECTOR = ('a[href="/"], button[aria-label="New chat"], '
                     '[data-testid="new-chat-button"]')
CANVAS_PANEL_SELECTOR = ('[data-testid="canvas"], [data-testid="canvas-panel"], '
                         '[data-testid="text-document"], [data-testid="canvas-editor"], '
                         '[data-testid*="canvas-document"]')
CANVAS_BODY_SELECTOR = '[contenteditable="true"], .ProseMirror, [role="textbox"]'
CANVAS_TITLE_SELECTOR = 'h1, h2, [data-testid="canvas-title"], [data-testid*="canvas-title"]'

DOWNLOAD_EXTENSIONS = {
    '.csv', '.xlsx', '.xls', '.docx', '.doc', '.pdf', '.txt', '.md', '.json', '.tsv',
    '.pptx', '.zip', '.html', '.htm', '.rtf',
}

MARKDOWN_JS = r"""(el) => {
  if (!el) return '';
  const SKIP = new Set(['BUTTON', 'SVG', 'STYLE', 'SCRIPT', 'NOSCRIPT', 'TEXTAREA']);
  const BLOCK = new Set(['DIV', 'SECTION', 'ARTICLE', 'MAIN', 'HEADER', 'FOOTER', 'P',
    'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'UL', 'OL', 'LI', 'PRE', 'BLOCKQUOTE',
    'TABLE', 'TR', 'HR', 'FIGURE', 'FIGCAPTION']);
  const norm = s => String(s || '').replace(/\u00a0/g, ' ')
    .replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
  const inline = node => {
    if (node.nodeType === Node.TEXT_NODE) return node.nodeValue || '';
    if (node.nodeType !== Node.ELEMENT_NODE) return '';
    const tag = node.tagName;
    if (SKIP.has(tag)) return '';
    if (tag === 'BR') return '\n';
    if (tag === 'CODE' && (!node.parentElement || node.parentElement.tagName !== 'PRE'))
      return '`' + (node.textContent || '') + '`';
    if (tag === 'A') {
      const text = Array.from(node.childNodes).map(inline).join('');
      const href = node.getAttribute('href') || '';
      return href && href !== '#' && text ? '[' + norm(text) + '](' + href + ')' : text;
    }
    if (tag === 'STRONG' || tag === 'B') {
      const text = Array.from(node.childNodes).map(inline).join('');
      return text ? '**' + text + '**' : '';
    }
    if (tag === 'EM' || tag === 'I') {
      const text = Array.from(node.childNodes).map(inline).join('');
      return text ? '*' + text + '*' : '';
    }
    return Array.from(node.childNodes).map(inline).join('');
  };
  const renderBlock = node => {
    if (node.nodeType === Node.TEXT_NODE) return norm(node.nodeValue || '');
    if (node.nodeType !== Node.ELEMENT_NODE) return '';
    const tag = node.tagName;
    if (SKIP.has(tag)) return '';
    if (/^H[1-6]$/.test(tag)) {
      const text = norm(Array.from(node.childNodes).map(inline).join(''));
      return text ? '#'.repeat(Number(tag[1])) + ' ' + text : '';
    }
    if (tag === 'P') return norm(Array.from(node.childNodes).map(inline).join(''));
    if (tag === 'UL' || tag === 'OL') {
      const ordered = tag === 'OL';
      const items = Array.from(node.children).filter(child => child.tagName === 'LI');
      return items.map((li, index) => {
        const nested = [];
        const mainParts = [];
        Array.from(li.childNodes).forEach(child => {
          if (child.nodeType === Node.ELEMENT_NODE && (child.tagName === 'UL' || child.tagName === 'OL'))
            nested.push(renderBlock(child));
          else mainParts.push(child);
        });
        const marker = ordered ? (index + 1) + '. ' : '- ';
        const text = norm(mainParts.map(child => child.nodeType === Node.ELEMENT_NODE
          ? inline(child) : (child.nodeValue || '')).join(''));
        const lines = text.split('\n').map((line, i) => i === 0 ? marker + line
          : ' '.repeat(marker.length) + line).join('\n');
        const children = nested.filter(Boolean).map(value => value.replace(/\n/g, '\n  '));
        return children.length ? lines + '\n  ' + children.join('\n  ') : lines;
      }).filter(Boolean).join('\n');
    }
    if (tag === 'LI') return '- ' + norm(Array.from(node.childNodes).map(inline).join(''));
    if (tag === 'PRE') {
      const code = node.querySelector('code');
      const text = (code ? code.textContent : node.textContent) || '';
      return '```\n' + text.replace(/\s+$/, '') + '\n```';
    }
    if (tag === 'BLOCKQUOTE') {
      const inner = renderContainer(node);
      return inner ? inner.split('\n').map(line => '> ' + line).join('\n') : '';
    }
    if (tag === 'TABLE') {
      return Array.from(node.querySelectorAll('tr')).map(row =>
        Array.from(row.children).map(cell => norm(cell.innerText || cell.textContent || '')).join(' | ')
      ).filter(Boolean).join('\n');
    }
    if (tag === 'HR') return '---';
    if (tag === 'BR') return '';
    const hasBlock = Array.from(node.children).some(child => BLOCK.has(child.tagName));
    if (hasBlock) return renderContainer(node);
    return norm(inline(node));
  };
  const renderContainer = node => {
    const chunks = [];
    let inlineParts = [];
    const flush = () => {
      if (!inlineParts.length) return;
      const text = norm(inlineParts.map(part => part.nodeType === Node.ELEMENT_NODE
        ? inline(part) : (part.nodeValue || '')).join(''));
      if (text) chunks.push(text);
      inlineParts = [];
    };
    Array.from(node.childNodes).forEach(child => {
      if (child.nodeType === Node.ELEMENT_NODE && BLOCK.has(child.tagName)) {
        flush();
        const value = renderBlock(child);
        if (value && value.trim()) chunks.push(value);
      } else {
        inlineParts.push(child);
      }
    });
    flush();
    return chunks.join('\n\n');
  };
  return norm(renderContainer(el));
}"""


class ChatGPTBrowserError(RuntimeError):
    def __init__(self, code, message, *, retryable=False, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = bool(retryable)
        self.details = dict(details or {})

    def as_dict(self):
        return {'code': self.code, 'message': self.message,
                'retryable': self.retryable, 'details': dict(self.details)}


@dataclass
class TurnResult:
    response: str
    output_draft: dict | None
    generated_files: list[dict]
    chatgpt_conversation_url: str

    def as_dict(self):
        return {
            'response': self.response,
            'output_draft': self.output_draft,
            'generated_files': self.generated_files,
            'chatgpt_conversation_url': self.chatgpt_conversation_url,
        }


def _setting(name, default):
    if has_app_context():
        value = current_app.config.get(name)
        if value not in (None, ''):
            return value
    value = os.environ.get(name)
    return default if value in (None, '') else value


def _seconds_setting(name, default):
    try:
        value = float(_setting(name, default))
    except (TypeError, ValueError):
        return float(default)
    return value if value > 0 else float(default)


def _cdp_url(explicit=None):
    value = explicit or _setting('CHATGPT_BROWSER_CDP_URL', DEFAULT_CDP_URL)
    return str(value).rstrip('/')


def _action_timeout_ms():
    return max(1, int(_seconds_setting('CHATGPT_BROWSER_ACTION_TIMEOUT_SECONDS', 15) * 1000))


def _lock_path():
    value = _setting('CHATGPT_BROWSER_LOCK_PATH', str(_REPO_ROOT / 'instance/workspace/chatgpt-browser.lock'))
    return Path(value)


def _lock_wait_seconds():
    try:
        return max(0.0, float(_setting('CHATGPT_BROWSER_LOCK_WAIT_SECONDS', 5)))
    except (TypeError, ValueError):
        return 5.0


def _brief(exc):
    text = str(exc).replace('\n', ' ').strip()
    return (text[:200] + '…') if len(text) > 200 else text


def _url_path(url):
    try:
        return urlparse(url or '').path or '/'
    except Exception:
        return '/'


def validate_conversation_url(url):
    """Return a canonical ChatGPT conversation URL or raise navigation_failed."""
    if not isinstance(url, str) or not url.strip():
        raise ChatGPTBrowserError('navigation_failed', 'A saved ChatGPT conversation URL is required.')
    try:
        parsed = urlparse(url.strip())
    except Exception:
        raise ChatGPTBrowserError('navigation_failed', 'The saved ChatGPT conversation URL is invalid.') from None
    if parsed.scheme != 'https' or parsed.hostname not in {'chatgpt.com', 'www.chatgpt.com'}:
        raise ChatGPTBrowserError('navigation_failed', 'Only chatgpt.com conversation URLs are allowed.')
    path = parsed.path.rstrip('/')
    if '..' in path.split('/') or not re.fullmatch(r'/(?:[A-Za-z0-9._-]+/)*c/[A-Za-z0-9_-]+', path):
        raise ChatGPTBrowserError('navigation_failed', 'The saved URL is not a ChatGPT conversation URL.')
    return 'https://chatgpt.com' + path


def _try_conversation_url(url):
    try:
        return validate_conversation_url(url)
    except ChatGPTBrowserError:
        return None


def _state_error(state):
    if state == 'ready':
        raise AssertionError('ready is not an error')
    if state == 'login_required':
        raise ChatGPTBrowserError('login_required',
            'Sign in to ChatGPT in the dedicated Chrome window, then retry.', retryable=True)
    if state == 'human_verification_required':
        raise ChatGPTBrowserError('human_verification_required',
            'Complete the ChatGPT verification challenge in the dedicated Chrome window, then retry.',
            retryable=True)
    raise ChatGPTBrowserError('composer_unavailable',
        'The ChatGPT message composer is not available. The page may still be loading or its layout changed.')


def _safe_name(filename):
    name = os.path.basename((filename or '').replace('\\', '/'))
    name = ''.join(ch for ch in name if ch >= ' ' and ch != '\x7f').strip()
    if name in {'', '.', '..'}:
        name = 'download'
    if len(name) > 200:
        stem, dot, suffix = name.rpartition('.')
        name = ((stem[: 200 - len(suffix) - 1] + dot + suffix) if dot and len(suffix) <= 20
                else name[:200])
    return name


def _unique_path(directory, filename):
    target = Path(directory) / filename
    if not target.exists():
        return target
    stem = target.stem
    suffix = target.suffix
    for index in range(2, 10000):
        candidate = Path(directory) / f'{stem}-{index}{suffix}'
        if not candidate.exists():
            return candidate
    raise ChatGPTBrowserError('download_failed', f'Could not allocate a unique filename for {filename}.')


def is_download_candidate(href, download_attr, text=''):
    """Decide whether an assistant-message anchor is a downloadable deliverable."""
    if download_attr is not None:
        return True
    href = (href or '').strip()
    if not href:
        return False
    lower = href.lower()
    if lower.startswith('sandbox:') or '/mnt/data/' in lower:
        return True
    parsed = urlparse(href)
    host = (parsed.hostname or '').lower()
    if host in {'chatgpt.com', 'www.chatgpt.com', ''}:
        path = (parsed.path or '').lower()
        if any(path.endswith(extension) for extension in DOWNLOAD_EXTENSIONS):
            return True
        if '/backend-api/' in path and any(token in path for token in ('/content', '/attachment', '/file')):
            return True
    return False


@contextmanager
def _profile_lock(path=None, wait_seconds=None):
    import fcntl
    file_path = Path(path) if path is not None else _lock_path()
    file_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(str(file_path), os.O_RDWR | os.O_CREAT, 0o600)
    wait = _lock_wait_seconds() if wait_seconds is None else max(0.0, float(wait_seconds))
    deadline = time.monotonic() + wait
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ChatGPTBrowserError('profile_busy',
                        'The dedicated ChatGPT browser is running another comparison turn. Wait for it to finish and retry.',
                        retryable=True) from None
                time.sleep(0.05)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        os.close(fd)


@contextmanager
def _open_chatgpt_page(cdp_url=None):
    """Open one temporary tab in the dedicated profile; never close the browser."""
    url = _cdp_url(cdp_url)
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        raise ChatGPTBrowserError('browser_unavailable',
            'Python Playwright is not installed. Install requirements.txt and retry.',
            details={'error': type(exc).__name__}) from exc
    playwright = None
    raw_page = None
    try:
        try:
            playwright = sync_playwright().start()
            browser = playwright.chromium.connect_over_cdp(url, timeout=_action_timeout_ms())
            contexts = browser.contexts
            if not contexts:
                raise ChatGPTBrowserError('browser_unavailable',
                    'The dedicated ChatGPT browser has no profile context. Restart it with scripts/chatgpt_chrome.py.')
            raw_page = contexts[0].new_page()
        except ChatGPTBrowserError:
            raise
        except Exception as exc:
            raise ChatGPTBrowserError('browser_unavailable',
                f'Could not connect to the dedicated ChatGPT browser at {url}. '
                'Launch it with scripts/chatgpt_chrome.py launch and sign in.',
                retryable=True, details={'error': type(exc).__name__}) from exc
        try:
            yield ChatGPTPage(raw_page, _action_timeout_ms())
        finally:
            if raw_page is not None:
                try:
                    raw_page.close()
                except Exception:
                    pass
    finally:
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                pass


class ChatGPTPage:
    """Thin, testable wrapper around one Playwright page."""

    def __init__(self, page, action_timeout_ms=None):
        self.page = page
        self.action_timeout_ms = action_timeout_ms or _action_timeout_ms()

    def _ms(self, timeout_ms=None):
        return max(1, int(timeout_ms if timeout_ms is not None else self.action_timeout_ms))

    def _sleep(self, ms):
        try:
            self.page.wait_for_timeout(max(1, int(ms)))
        except Exception:
            time.sleep(max(0.001, ms / 1000))

    def _poll(self, predicate, timeout_ms, interval_ms=POLL_MS):
        deadline = time.monotonic() + self._ms(timeout_ms) / 1000
        while True:
            value = predicate()
            if value:
                return value
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            self._sleep(min(interval_ms, max(1, int(remaining * 1000))))

    @staticmethod
    def _visible(locator):
        try:
            count = locator.count()
        except Exception:
            return None
        for index in range(count):
            try:
                item = locator.nth(index)
                if item.is_visible():
                    return item
            except Exception:
                continue
        return None

    def _visible_selector(self, selector):
        return self._visible(self.page.locator(selector))

    def _body_text(self):
        try:
            return self.page.locator('body').inner_text(timeout=min(self.action_timeout_ms, 3000))
        except TypeError:
            try:
                return self.page.locator('body').inner_text()
            except Exception:
                return ''
        except Exception:
            return ''

    @property
    def url(self):
        return self.page.url or ''

    def goto(self, url, timeout_ms=None):
        try:
            self.page.goto(url, wait_until='domcontentloaded', timeout=self._ms(timeout_ms))
        except ChatGPTBrowserError:
            raise
        except Exception as exc:
            raise ChatGPTBrowserError('navigation_failed',
                f'Could not open {url}: {_brief(exc)}',
                details={'error': type(exc).__name__}) from exc

    def _classify(self):
        url = self.url
        parsed = urlparse(url)
        host = (parsed.hostname or '').lower()
        path = (parsed.path or '').lower()
        if host == 'auth.openai.com' or '/auth/' in path or path.startswith('/log-in'):
            return 'login_required'
        if self._visible_selector(CHALLENGE_SELECTOR) is not None:
            return 'human_verification_required'
        if self._visible_selector(LOGIN_SELECTOR) is not None:
            return 'login_required'
        if self._visible_selector(COMPOSER_SELECTOR) is not None:
            return 'ready'
        return 'loading'

    def wait_for_ready_state(self, timeout_ms=None):
        return self._poll(lambda: (state if (state := self._classify()) != 'loading' else None),
                          timeout_ms) or self._classify()

    def open_new_chat(self, timeout_ms=None):
        timeout = self._ms(timeout_ms)
        self.goto(BASE_URL, timeout_ms=timeout)
        state = self.wait_for_ready_state(timeout)
        if state != 'ready':
            _state_error(state)
        if _url_path(self.url) not in ('', '/'):
            button = self._visible_selector(NEW_CHAT_SELECTOR)
            if button is None:
                raise ChatGPTBrowserError('navigation_failed',
                    'Could not open a new ChatGPT chat from the dedicated browser.')
            try:
                button.click(timeout=self.action_timeout_ms)
            except Exception as exc:
                raise ChatGPTBrowserError('navigation_failed',
                    f'Could not open a new ChatGPT chat: {_brief(exc)}') from exc
            ready = self._poll(
                lambda: _url_path(self.url) in ('', '/') and self.wait_for_ready_state(250) == 'ready',
                timeout)
            if not ready:
                state = self.wait_for_ready_state(250)
                if state != 'ready':
                    _state_error(state)
                raise ChatGPTBrowserError('navigation_failed',
                    'ChatGPT did not return to a new chat composer.')
        if _url_path(self.url) not in ('', '/') or _try_conversation_url(self.url):
            raise ChatGPTBrowserError('navigation_failed', 'ChatGPT did not open a fresh new chat.')

    def open_conversation(self, url, timeout_ms=None):
        expected = validate_conversation_url(url)
        timeout = self._ms(timeout_ms)
        self.goto(expected, timeout_ms=timeout)
        state = self.wait_for_ready_state(timeout)
        if state != 'ready':
            _state_error(state)
        actual = _try_conversation_url(self.url)
        if actual != expected:
            raise ChatGPTBrowserError('navigation_failed',
                'The saved ChatGPT conversation did not open.')
        loaded = self._poll(lambda: self.page.locator(ASSISTANT_SELECTOR).count() > 0, timeout)
        if not loaded:
            raise ChatGPTBrowserError('navigation_failed',
                'The saved ChatGPT conversation has no loaded messages.')

    def assistant_count(self):
        try:
            return self.page.locator(ASSISTANT_SELECTOR).count()
        except Exception:
            return 0

    def _raise_if_uploading_error(self):
        locator = self.page.locator('[role="alert"]')
        alert = self._visible(locator)
        if alert is not None:
            try:
                text = (alert.inner_text() or '').strip()
            except Exception:
                text = ''
            if text:
                raise ChatGPTBrowserError('upload_failed', f'ChatGPT reported an upload/request error: {text[:300]}')

    def upload_files(self, files, timeout_ms=None):
        if not files:
            return
        paths = [str(Path(item['staged_path'])) for item in files]
        names = [str(item.get('filename') or Path(path).name) for item, path in zip(files, paths)]
        baseline_text = self._body_text()
        try:
            inputs = self.page.locator(DOCUMENT_FILE_INPUT_SELECTOR)
            if inputs.count() == 0:
                inputs = self.page.locator(FILE_INPUT_SELECTOR)
            menu = self._visible_selector(ATTACH_MENU_SELECTOR)
            if menu is not None:
                # A visible server-rendered input may precede working upload
                # handlers. Opening the menu confirms that the UI is interactive.
                def open_upload_menu():
                    item = self._visible_selector(ATTACH_MENU_UPLOAD_SELECTOR)
                    if item is None:
                        menu.click(timeout=self.action_timeout_ms)
                    return self._visible_selector(ATTACH_MENU_UPLOAD_SELECTOR)

                item = self._poll(open_upload_menu, self.action_timeout_ms)
                if item is None:
                    raise ChatGPTBrowserError('upload_failed', 'ChatGPT attachment menu did not open.')
                with self.page.expect_file_chooser(timeout=self.action_timeout_ms) as chooser_info:
                    item.click(timeout=self.action_timeout_ms)
                chooser_info.value.set_files(paths, timeout=self.action_timeout_ms)
            elif inputs.count() > 0:
                target = inputs.nth(0)
                multiple = target.get_attribute('multiple')
                if len(paths) > 1 and multiple is None:
                    for path in paths:
                        target.set_input_files(path, timeout=self.action_timeout_ms)
                else:
                    target.set_input_files(paths, timeout=self.action_timeout_ms)
            else:
                trigger = self._visible_selector(ATTACH_BUTTON_SELECTOR)
                if trigger is None:
                    raise ChatGPTBrowserError('upload_failed',
                        'ChatGPT has no file input or attach control available.')
                with self.page.expect_file_chooser(timeout=self.action_timeout_ms) as chooser_info:
                    trigger.click(timeout=self.action_timeout_ms)
                chooser_info.value.set_files(paths, timeout=self.action_timeout_ms)
        except ChatGPTBrowserError:
            raise
        except Exception as exc:
            raise ChatGPTBrowserError('upload_failed',
                f'Could not upload attachments to ChatGPT: {_brief(exc)}',
                details={'error': type(exc).__name__}) from exc
        timeout = self._ms(timeout_ms)
        required = {}
        for name in names:
            required[name] = required.get(name, 0) + 1
        deadline = time.monotonic() + timeout / 1000
        last_ready = None
        while True:
            state = self._classify()
            if state in {'login_required', 'human_verification_required'}:
                _state_error(state)
            self._raise_if_uploading_error()
            body = self._body_text()
            def occurrences(text, name):
                # ChatGPT can rename a repeated upload to "name(2).pdf".
                path = Path(name)
                pattern = (r'(?<![\w.-])' + re.escape(path.stem)
                           + r'(?:\s*\([1-9]\d*\))?' + re.escape(path.suffix)
                           + r'(?![\w.-])')
                return len(re.findall(pattern, text))

            present = all(occurrences(body, name) >= occurrences(baseline_text, name) + count
                          for name, count in required.items())
            uploading = self._visible_selector(UPLOAD_PROGRESS_SELECTOR) is not None
            now = time.monotonic()
            if present and not uploading:
                if last_ready is None:
                    last_ready = now
                elif now - last_ready >= 0.4:
                    return
            else:
                last_ready = None
            if now >= deadline:
                raise ChatGPTBrowserError('upload_failed',
                    'ChatGPT did not confirm all attachments finished uploading: ' + ', '.join(names))
            self._sleep(min(POLL_MS, max(1, int((deadline - now) * 1000))))

    def send_prompt(self, prompt, timeout_ms=None):
        composer = self._visible_selector(COMPOSER_SELECTOR)
        if composer is None:
            state = self.wait_for_ready_state(250)
            if state != 'ready':
                _state_error(state)
            raise ChatGPTBrowserError('composer_unavailable',
                'The ChatGPT message composer is not available.')
        timeout = self._ms(timeout_ms)
        try:
            composer.click(timeout=self.action_timeout_ms)
            composer.fill(prompt, timeout=self.action_timeout_ms)
        except Exception as exc:
            raise ChatGPTBrowserError('send_failed', f'Could not enter the prompt: {_brief(exc)}') from exc
        try:
            entered = (composer.inner_text() or '').strip()
        except Exception:
            entered = ''
        if not entered:
            raise ChatGPTBrowserError('send_failed', 'ChatGPT did not accept the prompt text.')

        def ready_send():
            button = self._visible_selector(SEND_BUTTON_SELECTOR)
            if button is None:
                return None
            try:
                return button if button.is_enabled() else None
            except Exception:
                return button

        button = self._poll(ready_send, timeout)
        if button is None:
            raise ChatGPTBrowserError('send_failed',
                'The ChatGPT send button did not become available after entering the prompt.')
        try:
            button.click(timeout=self.action_timeout_ms)
        except Exception as exc:
            raise ChatGPTBrowserError('send_failed', f'Could not submit the prompt: {_brief(exc)}') from exc
        try:
            still_present = (composer.inner_text() or '').strip()
        except Exception:
            still_present = ''
        if still_present and still_present == entered:
            # A send click should clear the composer; wait briefly in case the UI updates asynchronously.
            cleared = self._poll(lambda: (composer.inner_text() or '').strip() != entered, 1000)
            if not cleared:
                raise ChatGPTBrowserError('send_failed', 'ChatGPT did not submit the prompt.')

    def wait_for_completion(self, baseline_count, timeout_ms=None):
        deadline = time.monotonic() + self._ms(timeout_ms) / 1000
        last_text = None
        last_change = time.monotonic()
        while True:
            state = self._classify()
            if state in {'login_required', 'human_verification_required'}:
                _state_error(state)
            error = self._visible_selector(ERROR_SELECTOR)
            if error is not None:
                try:
                    text = (error.inner_text() or '').strip()
                except Exception:
                    text = ''
                if text:
                    raise ChatGPTBrowserError('conversation_error',
                        f'ChatGPT reported an error: {text[:300]}')
            stop_visible = self._visible_selector(STOP_BUTTON_SELECTOR) is not None
            messages = self.page.locator(ASSISTANT_SELECTOR)
            try:
                count = messages.count()
            except Exception:
                count = baseline_count
            if count > baseline_count and not stop_visible:
                try:
                    text = (messages.nth(count - 1).inner_text() or '').strip()
                except Exception:
                    text = ''
                if text:
                    now = time.monotonic()
                    if text != last_text:
                        last_text = text
                        last_change = now
                    elif now - last_change >= QUIESCENCE_SECONDS:
                        return text
            else:
                last_text = None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ChatGPTBrowserError('response_timeout',
                    'ChatGPT did not finish responding before the turn deadline.')
            self._sleep(min(500, max(1, int(remaining * 1000))))

    def _element_markdown(self, element):
        try:
            markdown = element.evaluate(MARKDOWN_JS)
        except Exception:
            markdown = ''
        if not isinstance(markdown, str) or not markdown.strip():
            try:
                markdown = element.inner_text()
            except Exception:
                markdown = ''
        return (markdown or '').strip()

    def extract_response(self, timeout_ms=None):
        messages = self.page.locator(ASSISTANT_SELECTOR)
        try:
            count = messages.count()
        except Exception:
            count = 0
        if count <= 0:
            raise ChatGPTBrowserError('extraction_failed',
                'ChatGPT returned no assistant response to save.')
        markdown = self._element_markdown(messages.nth(count - 1))
        if not markdown:
            raise ChatGPTBrowserError('extraction_failed',
                'ChatGPT returned an empty response that could not be read.')
        return markdown

    def extract_canvas_draft(self, timeout_ms=None):
        panel = self._visible_selector(CANVAS_PANEL_SELECTOR)
        if panel is None:
            return None
        body = self._visible(panel.locator(CANVAS_BODY_SELECTOR)) or panel
        timeout = self._ms(timeout_ms)
        deadline = time.monotonic() + timeout / 1000
        last = None
        last_change = time.monotonic()
        text = ''
        while True:
            text = self._element_markdown(body)
            now = time.monotonic()
            if text:
                if text != last:
                    last = text
                    last_change = now
                elif now - last_change >= CANVAS_QUIESCENCE_SECONDS:
                    break
            if now >= deadline:
                break
            self._sleep(min(POLL_MS, max(1, int((deadline - now) * 1000))))
        if not text:
            raise ChatGPTBrowserError('extraction_failed',
                'ChatGPT Canvas is open but its document content could not be read.')
        title = 'Canvas'
        title_locator = panel.locator(CANVAS_TITLE_SELECTOR)
        title_element = self._visible(title_locator)
        if title_element is not None:
            try:
                candidate = (title_element.inner_text() or '').strip()
                if candidate:
                    title = candidate
            except Exception:
                pass
        return {'format_version': 2, 'source_format': 'markdown', 'title': title, 'markdown': text}

    def wait_for_conversation_url(self, timeout_ms=None):
        result = self._poll(lambda: _try_conversation_url(self.url), timeout_ms)
        if not result:
            raise ChatGPTBrowserError('navigation_failed',
                'ChatGPT did not return a conversation URL after sending the prompt.')
        return result

    def download_generated_files(self, download_dir, timeout_ms=None):
        directory = Path(download_dir)
        if directory.exists() and directory.is_symlink():
            raise ChatGPTBrowserError('download_failed', 'The download directory cannot be a symlink.')
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        messages = self.page.locator(ASSISTANT_SELECTOR)
        try:
            count = messages.count()
        except Exception:
            count = 0
        if count <= 0:
            return []
        latest = messages.nth(count - 1)
        # Current ChatGPT places native file cards beside the Markdown body.
        container = latest.locator(RESPONSE_CONTAINER_SELECTOR)
        scope = container.nth(0) if container.count() else latest
        anchors = scope.locator('a[href]')
        try:
            anchor_count = anchors.count()
        except Exception:
            anchor_count = 0
        candidates = []
        seen = set()
        for index in range(anchor_count):
            anchor = anchors.nth(index)
            try:
                href = anchor.get_attribute('href') or ''
                download_attr = anchor.get_attribute('download')
                text = (anchor.inner_text() or '').strip()
            except Exception:
                continue
            if not is_download_candidate(href, download_attr, text):
                continue
            if href in seen:
                continue
            seen.add(href)
            suggested = download_attr if download_attr and download_attr.lower() not in {'', 'true'} else None
            if not suggested and text and any(text.lower().endswith(ext) for ext in DOWNLOAD_EXTENSIONS):
                suggested = text
            candidates.append((anchor, href, suggested, text))
        previews = scope.locator(FILE_PREVIEW_SELECTOR)
        for index in range(previews.count()):
            preview = previews.nth(index)
            label = preview.get_attribute('aria-label') or ''
            candidates.append((preview, None, label.removeprefix('Open preview of '), label))
        if len(candidates) > MAX_DOWNLOADS:
            raise ChatGPTBrowserError('download_failed',
                f'ChatGPT exposed more than {MAX_DOWNLOADS} downloadable files for this turn.')
        generated = []
        timeout = self._ms(timeout_ms)
        for anchor, href, suggested, text in candidates:
            try:
                control = anchor
                if href is None:
                    def open_preview():
                        control = self._visible_selector(FILE_PREVIEW_DOWNLOAD_SELECTOR)
                        if control is not None:
                            return control
                        if self._visible_selector(FILE_PREVIEW_CLOSE_SELECTOR) is None:
                            anchor.click(timeout=self.action_timeout_ms)
                        return self._visible_selector(FILE_PREVIEW_DOWNLOAD_SELECTOR)

                    control = self._poll(open_preview, self.action_timeout_ms)
                    if control is None:
                        raise ChatGPTBrowserError('download_failed', 'ChatGPT file preview has no Download control.')
                with self.page.expect_download(timeout=timeout) as download_info:
                    control.click(timeout=self.action_timeout_ms)
                download = download_info.value
                if href is None:
                    close = self._visible_selector(FILE_PREVIEW_CLOSE_SELECTOR)
                    if close is not None:
                        close.click(timeout=self.action_timeout_ms)
                        self._poll(lambda: self._visible_selector(FILE_PREVIEW_CLOSE_SELECTOR) is None,
                                   self.action_timeout_ms)
            except Exception as exc:
                raise ChatGPTBrowserError('download_failed',
                    f'Could not download a ChatGPT generated file: {_brief(exc)}',
                    details={'error': type(exc).__name__}) from exc
            suggested_name = getattr(download, 'suggested_filename', None) or suggested or 'download'
            filename = _safe_name(suggested_name)
            target = _unique_path(directory, filename)
            filename = target.name
            try:
                download.save_as(str(target))
            except Exception as exc:
                try:
                    target.unlink(missing_ok=True)
                except Exception:
                    pass
                raise ChatGPTBrowserError('download_failed',
                    f'Could not save ChatGPT generated file {filename}: {_brief(exc)}') from exc
            failure = None
            try:
                failure = download.failure()
            except Exception:
                failure = None
            if failure:
                try:
                    target.unlink(missing_ok=True)
                except Exception:
                    pass
                raise ChatGPTBrowserError('download_failed',
                    f'ChatGPT download failed for {filename}: {_brief(failure)}')
            if not target.is_file():
                raise ChatGPTBrowserError('download_failed',
                    f'ChatGPT did not save generated file {filename}.')
            size = target.stat().st_size
            if size <= 0:
                try:
                    target.unlink(missing_ok=True)
                except Exception:
                    pass
                raise ChatGPTBrowserError('download_failed', f'ChatGPT downloaded an empty file: {filename}.')
            if size > MAX_OUTPUT_BYTES:
                try:
                    target.unlink(missing_ok=True)
                except Exception:
                    pass
                raise ChatGPTBrowserError('download_failed',
                    f'ChatGPT generated file {filename} exceeds the download size limit.')
            digest = hashlib.sha256()
            with target.open('rb') as saved_file:
                for block in iter(lambda: saved_file.read(1024 * 1024), b''):
                    digest.update(block)
            try:
                readable = extract_generated_file(target, filename, max_bytes=MAX_OUTPUT_BYTES)
            except (SoftTimeLimitExceeded, MemoryError):
                raise
            except Exception as exc:
                readable = {'text': None, 'extraction': {'status': 'unavailable', 'gaps': [{
                    'code': 'generated_file_extraction_failed',
                    'message': 'Local extraction failed (' + type(exc).__name__ + '); no complete text is claimed.'}]}}
            generated.append({
                'file_id': None,
                'filename': filename,
                'path': str(target),
                'file_size': size,
                'sha256': digest.hexdigest(),
                **readable,
            })
        return generated


def session_status(*, cdp_url=None, timeout_seconds=None):
    """Report whether the dedicated browser is reachable and signed in."""
    timeout_ms = max(1, int((timeout_seconds or _seconds_setting(
        'CHATGPT_BROWSER_ACTION_TIMEOUT_SECONDS', 15)) * 1000))
    try:
        with _profile_lock(wait_seconds=0):
            with _open_chatgpt_page(cdp_url=cdp_url) as page:
                page.goto(BASE_URL, timeout_ms=timeout_ms)
                state = page.wait_for_ready_state(timeout_ms)
    except ChatGPTBrowserError as exc:
        state = {'profile_busy': 'busy', 'browser_unavailable': 'browser_unavailable'}.get(exc.code, 'error')
        return {'ready': False, 'state': state, 'detail': exc.message}
    if state == 'ready':
        return {'ready': True, 'state': 'ready',
                'detail': 'ChatGPT is signed in and ready in the dedicated browser.'}
    if state == 'login_required':
        return {'ready': False, 'state': 'login_required',
                'detail': 'Sign in to ChatGPT in the dedicated Chrome window, then retry.'}
    if state == 'human_verification_required':
        return {'ready': False, 'state': 'human_verification_required',
                'detail': 'Complete the ChatGPT verification challenge in the dedicated Chrome window, then retry.'}
    return {'ready': False, 'state': 'composer_unavailable',
            'detail': 'The ChatGPT composer is not available in the dedicated browser.'}


def run_turn(*, prompt, files, conversation_url=None, download_dir, timeout_seconds=None,
             cdp_url=None):
    """Run one ChatGPT web turn with staged files and return the extracted result."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('A non-empty user prompt is required for a ChatGPT turn.')
    if download_dir is None or not str(download_dir).strip():
        raise ValueError('A download directory is required for a ChatGPT turn.')
    if not isinstance(files, (list, tuple)):
        raise ValueError('Files must be a list of staged file descriptors.')
    staged = []
    for item in files:
        if not isinstance(item, dict) or not item.get('staged_path'):
            raise ChatGPTBrowserError('upload_failed', 'A staged attachment entry is invalid.')
        path = Path(item['staged_path'])
        if path.is_symlink() or not path.is_file():
            raise ChatGPTBrowserError('upload_failed',
                f'Staged attachment is unavailable: {item.get("filename") or path.name}')
        expected = item.get('source_hash')
        if expected:
            digest = hashlib.sha256()
            with path.open('rb') as handle:
                for block in iter(lambda: handle.read(1024 * 1024), b''):
                    digest.update(block)
            if digest.hexdigest() != expected:
                raise ChatGPTBrowserError('upload_failed',
                    f'Staged attachment changed before upload: {item.get("filename") or path.name}')
        staged.append(item)
    canonical = validate_conversation_url(conversation_url) if conversation_url is not None else None
    overall = float(timeout_seconds if timeout_seconds is not None else _seconds_setting(
        'CHATGPT_BROWSER_TIMEOUT_SECONDS', 600))
    if overall <= 0:
        raise ValueError('The ChatGPT turn timeout must be positive.')
    deadline = time.monotonic() + overall

    def remaining_ms():
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            raise ChatGPTBrowserError('response_timeout',
                'ChatGPT did not finish responding before the turn deadline.')
        return remaining

    with _profile_lock():
        with _open_chatgpt_page(cdp_url=cdp_url) as page:
            if canonical is None:
                page.open_new_chat()
            else:
                page.open_conversation(canonical)
            if staged:
                page.upload_files(staged, timeout_ms=remaining_ms())
            baseline = page.assistant_count()
            page.send_prompt(prompt, timeout_ms=remaining_ms())
            page.wait_for_completion(baseline, timeout_ms=remaining_ms())
            conversation_url_result = page.wait_for_conversation_url(
                timeout_ms=min(remaining_ms(), _action_timeout_ms()))
            response = page.extract_response(timeout_ms=remaining_ms())
            output_draft = page.extract_canvas_draft(timeout_ms=min(remaining_ms(), _action_timeout_ms()))
            generated_files = page.download_generated_files(
                download_dir, timeout_ms=remaining_ms())
            return TurnResult(response=response, output_draft=output_draft,
                              generated_files=generated_files,
                              chatgpt_conversation_url=conversation_url_result)
