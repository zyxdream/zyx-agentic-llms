"""Drive a dedicated, persistent Chrome profile on chatgpt.com over local CDP.

The browser is owned by ``scripts/chatgpt_chrome.py``; this module never
launches, closes, or reads cookies from it. Each turn opens an isolated tab,
uploads staged originals, sends the exact user prompt, waits for completion,
and returns the response, Canvas draft, verified downloads and conversation URL.
"""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import parse_qs, unquote, urljoin, urlparse

from celery.exceptions import SoftTimeLimitExceeded
from flask import current_app, has_app_context

from backend.util.generated_file_extraction import extract_generated_file
from backend.util.python_execution import MAX_OUTPUT_BYTES

BASE_URL = 'https://chatgpt.com/'
DEFAULT_CDP_URL = 'http://127.0.0.1:9333'
COMPARISON_MODEL = 'gpt-6.2-sol'
COMPARISON_EFFORT = 'medium'
MAX_DOWNLOADS = 20
QUIESCENCE_SECONDS = 1.5
SUBMISSION_CONFIRM_TIMEOUT_MS = 60_000
CANVAS_QUIESCENCE_SECONDS = 1.0
POLL_MS = 250
_REPO_ROOT = Path(__file__).resolve().parents[2]

# Centralized DOM locators. Update only this section when ChatGPT markup moves.
COMPOSER_SELECTOR = ('#prompt-textarea, [data-testid="composer-input"], '
                     '[contenteditable="true"][data-lexical-editor="true"], '
                     'div.ProseMirror[contenteditable="true"]')
MODEL_PICKER_SELECTOR = 'button[aria-label="Select ChatGPT model"]'
PINNED_MODEL_SELECTOR = '[data-explicit-model="true"] [data-model-selection-label]'
REASONING_CONTROL_SELECTOR = '[data-reasoning-slider="true"]'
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
USER_SELECTOR = ('[data-message-author-role="user"], [data-turn="user"], '
                 '[data-markdown-text-style^="user-message"], [data-testid="user-message"]')
RESPONSE_CONTAINER_SELECTOR = 'xpath=ancestor-or-self::*[@data-response-annotation-target][1]'
TURN_CONTAINER_SELECTOR = ('xpath=ancestor-or-self::*[@data-turn-id '
                           'or starts-with(@data-testid, "conversation-turn-")][1]')
FILE_PREVIEW_SELECTOR = 'button[aria-label^="Open preview of "]'
FILE_PREVIEW_DOWNLOAD_SELECTOR = 'button[aria-label="Download"]'
FILE_PREVIEW_CLOSE_SELECTOR = 'button[aria-label="Close viewer"]'
FILE_VIEWER_SELECTOR = ('dialog, [role="dialog"], [aria-label="File preview"], '
                        '[data-testid="file-preview"], [data-testid="file-viewer"]')
LIBRARY_DOCX_VIEWER_SELECTOR = 'section[data-artifact-search-surface]:has([data-testid="docx-preview-panel"])'
LIBRARY_DOCX_PREVIEW_SELECTOR = '[data-testid="docx-preview-panel"]'
LIBRARY_DOWNLOAD_SELECTOR = ('header[data-testid="viewer-header"][data-viewer-placement="overlay"] '
                             '[data-viewer-header-overflow-action="download"] button[aria-label="Download"]')
OUTPUTS_PANEL_SELECTOR = '[data-testid="outputs-panel"], [aria-label="Outputs"]:not(button)'
OUTPUTS_TOGGLE_SELECTOR = 'button[aria-controls][aria-label="Outputs"], button[aria-controls]:text-is("Outputs")'
FILE_ID_ATTRIBUTES = ('data-file-id', 'data-attachment-id')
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

MESSAGES_JS = r"""async ({promptHash, promptLength, includeUnansweredPrompt, includeUserBoundaries}) => {
  const root = document.querySelector('main') || document;
  const userStyle = '[data-markdown-text-style^="user-message"], [data-testid="user-message"]';
  const selector = '[data-message-author-role], [data-turn="user"], [data-turn="assistant"], [data-markdown-text-style="assistant-message"], ' + userStyle;
  const assistantBody = '[data-response-annotation-target], [data-markdown-text-style="assistant-message"], [data-message-author-role="assistant"], [data-turn="assistant"]';
  const composer = '[contenteditable="true"], #prompt-textarea';
  const rows = [];
  const recognizedUsers = new Set();
  const responseScopes = new Map();
  const visible = node => !!node.getClientRects().length && getComputedStyle(node).visibility !== 'hidden'
    && !node.closest('[hidden], [aria-hidden="true"]');
  const fileSelector = '[data-file-id], [data-attachment-id], [data-filename], [data-testid*="attachment"], [data-testid*="file"], button, [role="button"], [title]';
  const fileNames = files => files.flatMap(file => [file.getAttribute('data-filename'), file.getAttribute('aria-label'),
    file.getAttribute('title'), file.innerText]).filter(Boolean);
  const fileIdsFrom = files => files.flatMap(file =>
    [file.getAttribute('data-file-id'), file.getAttribute('data-attachment-id')]).filter(Boolean);
  const normalize = value => value.replace(/\s+/g, ' ').trim();
  function hasResponseToolbar(boundary) {
    const afterResponse = node => boundary.contains(node) || !!(boundary.compareDocumentPosition(node) & Node.DOCUMENT_POSITION_FOLLOWING);
    for (let scope = boundary; scope && scope !== root; scope = scope.parentElement) {
      if (scope.querySelector(composer) || [...scope.querySelectorAll(assistantBody)]
          .some(node => visible(node) && !node.contains(boundary) && !boundary.contains(node))) break;
      if ([...scope.querySelectorAll('button[aria-label="Copy message"], ' + userStyle)]
          .some(node => visible(node) && afterResponse(node))) break;
      const copies = [...scope.querySelectorAll('button[aria-label="Copy"]')].filter(node => visible(node) && afterResponse(node));
      const feedback = [...scope.querySelectorAll('button[aria-label="Feedback"]')].filter(node => visible(node) && afterResponse(node));
      if (copies.length === 1 && feedback.length === 1) return true;
      if (copies.length > 1 || feedback.length > 1) break;
    }
    return false;
  }
  function elementPath(node) {
    const indexes = [];
    for (let current = node; current.parentElement; current = current.parentElement) {
      indexes.unshift([...current.parentElement.children].indexOf(current) + 1);
    }
    return ':root' + indexes.map(index => ' > :nth-child(' + index + ')').join('');
  }
  for (const node of root.querySelectorAll(selector)) {
    if (!visible(node)) continue;
    if (node.matches('[data-turn]') && !node.matches('[data-message-author-role]')
        && node.querySelector('[data-message-author-role], [data-markdown-text-style="assistant-message"], ' + userStyle)) continue;
    const turn = node.closest('[data-turn-id], [data-testid^="conversation-turn-"], [data-turn]');
    const role = node.getAttribute('data-message-author-role') || node.getAttribute('data-turn')
      || node.closest('[data-message-author-role]')?.getAttribute('data-message-author-role')
      || (node.matches(userStyle) ? 'user' : 'assistant');
    if (role !== 'user' && role !== 'assistant') continue;
    const authored = node.matches('[data-message-author-role]') ? node
      : node.querySelector('[data-message-author-role="' + role + '"]') || node.closest('[data-message-author-role]');
    const messageId = (authored || node).closest('[data-message-id]')?.getAttribute('data-message-id');
    const turnId = turn?.getAttribute('data-turn-id');
    const key = messageId ? 'message:' + messageId : turnId ? 'turn:' + turnId : null;
    const annotation = role === 'assistant' ? node.closest('[data-response-annotation-target]') : null;
    const boundary = turn || annotation || authored || node;
    if (role === 'user') recognizedUsers.add(boundary);
    if (rows.some(row => row.boundary === boundary && row.role === role &&
        (row.key === key || !messageId || !row.key?.startsWith('message:')))) continue;
    const message = authored || node;
    const bodySelector = '[data-message-content], .whitespace-pre-wrap, [data-markdown-text-style^="user-message"]';
    const body = message.matches(bodySelector) ? message : message.querySelector(bodySelector) || message;
    const files = role === 'user' ? [...boundary.querySelectorAll(fileSelector)]
      .filter(file => visible(file) && (body === message || !body.contains(file))) : [];
    let text = role === 'user' || (!key && annotation) ? body.innerText : '';
    if (role === 'user' && body === message && files.some(file => body.contains(file))) {
      const copy = body.cloneNode(true);
      copy.querySelectorAll('[data-file-id], [data-attachment-id], [data-filename], [data-testid*="attachment"], [data-testid*="file"], button, [role="button"]')
        .forEach(chip => chip.remove());
      copy.querySelectorAll('br').forEach(line => line.replaceWith('\n'));
      copy.querySelectorAll('p, div, li').forEach(block => block.append('\n'));
      text = copy.textContent;
    }
    const duplicate = key && role === 'user' && rows.find(row => row.key === key && row.role === role &&
      normalize(row.text) === normalize(text));
    const filenames = fileNames(files);
    const fileIds = fileIdsFrom(files);
    const fileLinks = role === 'user' ? [...boundary.querySelectorAll('a[href]')].filter(visible)
      .map(link => link.getAttribute('href')) : [];
    if (duplicate) {
      duplicate.filenames.push(...filenames);
      duplicate.fileIds.push(...fileIds);
      duplicate.fileLinks.push(...fileLinks);
      continue;
    }
    if (role === 'assistant' && !responseScopes.has(boundary)) responseScopes.set(boundary, responseScopes.size);
    rows.push({boundary, key, role, turnId, messageId, text, filenames, fileIds, fileLinks,
      responseScope: responseScopes.get(boundary) ?? null,
      renderedPath: !key && annotation ? elementPath(body) : null,
      complete: boundary.matches('[data-message-complete="true"]') || [...boundary.querySelectorAll(
        '[data-message-complete="true"], [data-testid="copy-turn-action-button"], button[aria-label="Copy response"], button[aria-label="Good response"], button[aria-label="Bad response"]'
      )].some(visible) || !!annotation && [...annotation.querySelectorAll('button[aria-label^="Open preview of "]')].some(visible)
        || role === 'assistant' && hasResponseToolbar(boundary),
      busy: boundary.matches('[aria-busy="true"]') || !!boundary.querySelector('[aria-busy="true"]')
    });
  }
  // Some live chats mark only assistant messages. Identify a unique exact
  // prompt outside assistant turns. The pre-Send scan includes the transcript
  // tail so an earlier unanswered prompt also counts as already present.
  if (promptHash && promptLength) {
    const assistants = rows.filter(row => row.role === 'assistant');
    const recognized = [...recognizedUsers, ...assistants.map(row => row.boundary)];
    const matches = [];
    for (const node of [...root.querySelectorAll('div, p, span, pre, article, section')].reverse()) {
      if (!visible(node) || node.closest(composer) || node.querySelector(composer)
          || recognized.some(boundary => boundary.contains(node) || node.contains(boundary))
          || matches.some(row => node.contains(row.node))
          || (!includeUnansweredPrompt && !assistants.some(row =>
            node.compareDocumentPosition(row.boundary) & Node.DOCUMENT_POSITION_FOLLOWING)))
        continue;
      const text = normalize(node.innerText);
      if (text.length !== promptLength) continue;
      const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
      if (!node.isConnected
          || Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, '0')).join('') !== promptHash)
        continue;
      let boundary = node;
      for (let depth = 0; depth < 6; depth++) {
        const parent = boundary.parentElement;
        if (!parent || parent === root || parent.querySelector(composer)
            || recognized.some(boundary => parent.contains(boundary))) break;
        boundary = parent;
      }
      // Attachments can be separate transcript siblings above the prompt.
      // Only examine the gap bounded by the surrounding recognized turns.
      const previous = rows.findLast(row => row.boundary.compareDocumentPosition(node) & Node.DOCUMENT_POSITION_FOLLOWING);
      const next = assistants.find(row => node.compareDocumentPosition(row.boundary) & Node.DOCUMENT_POSITION_FOLLOWING);
      const files = [...root.querySelectorAll(fileSelector + ', span, div')].filter(file =>
        visible(file) && !node.contains(file) && !file.contains(node) && !file.closest(composer)
        && !recognized.some(other => other.contains(file) || file.contains(other))
        && (!previous || (previous.boundary.compareDocumentPosition(file) & Node.DOCUMENT_POSITION_FOLLOWING))
        && next && (file.compareDocumentPosition(next.boundary) & Node.DOCUMENT_POSITION_FOLLOWING));
      matches.push({node, boundary, key: 'prompt:' + promptHash, role: 'user', text,
        turnId: null, messageId: null, filenames: fileNames(files), fileIds: fileIdsFrom(files),
        fileLinks: files.flatMap(file => file.matches('a[href]') ? [file.getAttribute('href')] : [])});
    }
    for (const {node, ...row} of matches) {
      let index = rows.findIndex(other => node.compareDocumentPosition(other.boundary) & Node.DOCUMENT_POSITION_FOLLOWING);
      if (index < 0 && includeUnansweredPrompt) index = rows.length;
      if (index >= 0) rows.splice(index, 0, row);
    }
  }
  if (includeUserBoundaries) {
    // In the unmarked layout, the user toolbar follows the user text. Use it
    // only as a boundary, never as the identity of the submitted message.
    for (const button of root.querySelectorAll('button[aria-label="Copy message"]')) {
      if (!visible(button) || rows.some(row => row.boundary.contains(button))) continue;
      let userBubble = button.parentElement;
      while (userBubble && userBubble !== root && !rows.some(row => userBubble.contains(row.boundary))) {
        if ([...userBubble.querySelectorAll('div, p, span, pre')].some(node => visible(node)
          && !node.contains(button) && !node.closest('button, [role="button"], [role="tooltip"]')
          && normalize(node.innerText))) break;
        userBubble = userBubble.parentElement;
      }
      if (!userBubble || userBubble === root || rows.some(row => userBubble.contains(row.boundary))) continue;
      const next = rows.findIndex(row => button.compareDocumentPosition(row.boundary) & Node.DOCUMENT_POSITION_FOLLOWING);
      const index = next < 0 ? rows.length : next;
      if (rows[index - 1]?.role === 'assistant' && (next < 0 || rows[next]?.role === 'assistant')) {
        rows.splice(index, 0, {boundary: button, key: null, role: 'user'});
      }
    }
  }
  return rows.map(({boundary, ...row}) => row);
}"""
MESSAGE_MARKERS_JS = r"""() => {
  const root = document.querySelector('main') || document;
  return Object.fromEntries(['data-message-author-role', 'data-turn', 'data-markdown-text-style'].map(attr =>
    [attr, [...new Set([...root.querySelectorAll('[' + attr + ']')].map(node => node.getAttribute(attr))
      .filter(value => /^[a-zA-Z0-9_-]{1,48}$/.test(value)))].slice(0, 12)]));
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
    capture_outcome: str | None = None

    def as_dict(self):
        return {
            'response': self.response,
            'output_draft': self.output_draft,
            'generated_files': self.generated_files,
            'chatgpt_conversation_url': self.chatgpt_conversation_url,
            'capture_outcome': self.capture_outcome,
        }


@dataclass
class DownloadCandidate:
    identity: str
    name: str
    control: object
    preview: bool
    file_id: str | None = None
    href: str = ''
    library: bool = False
    version_id: str | None = None
    has_later_user: bool = False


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
    href = (href or '').strip()
    if not href:
        return False
    try:
        parsed = urlparse(href)
    except ValueError:
        return False
    path = unquote(parsed.path).lower()
    if parsed.scheme == 'sandbox':
        return not parsed.netloc and path.startswith('/mnt/data/') and '..' not in path.split('/')
    if parsed.scheme == 'blob':
        return download_attr is not None and href.startswith(('blob:https://chatgpt.com/', 'blob:https://www.chatgpt.com/'))
    if (parsed.scheme not in ('', 'https') or
            ((parsed.netloc or parsed.scheme) and parsed.hostname not in ('chatgpt.com', 'www.chatgpt.com'))):
        return False
    if parsed.username or parsed.password or '..' in path.split('/'):
        return False
    return (download_attr is not None or path.startswith('/mnt/data/')
            or (path.startswith('/backend-api/') and any(token in path for token in ('/content', '/attachment', '/file'))))


def _prompt_hash(text):
    return hashlib.sha256(' '.join(text.split()).encode()).hexdigest()


def prompt_length(text):
    return len(' '.join(text.split()).encode('utf-16-le')) // 2


def _filename_pattern(name):
    path = Path(name)
    return (r'(?<![\w.-])' + re.escape(path.stem) + r'(?:\s*\([1-9]\d*\))?'
            + re.escape(path.suffix) + r'(?![\w.-])')


def _matches_attachment_names(message, filenames):
    return all(any(re.search(_filename_pattern(name), label) for label in message['filenames'])
               for name in filenames)


def _assistant_response_scopes(messages):
    return {message['responseScope'] for message in messages if message['role'] == 'assistant' and message['key']}


def _library_reference(href):
    """Return the file and optional revision from a ChatGPT Library link."""
    try:
        url = urlparse(urljoin(BASE_URL, href))
    except ValueError:
        return None
    if (url.scheme != 'https' or url.netloc not in {'chatgpt.com', 'www.chatgpt.com'}
            or url.path != '/library' or url.params or url.fragment):
        return None
    query = parse_qs(url.query, keep_blank_values=True)
    files = query.get('file_id', [])
    versions = query.get('version_id', [])
    if (len(files) != 1 or not re.fullmatch(r'libfile_[a-zA-Z0-9_-]{1,152}', files[0])
            or len(versions) > 1 or (versions and not re.fullmatch(r'[a-zA-Z0-9_-]{1,160}', versions[0]))):
        return None
    return files[0], versions[0] if versions else None


def _file_id(element=None, href=''):
    if element is not None:
        for attribute in FILE_ID_ATTRIBUTES:
            value = element.get_attribute(attribute)
            if value:
                return value
    if href:
        library = _library_reference(href)
        if library:
            return library[0]
        try:
            parsed = urlparse(href)
        except ValueError:
            return None
        if parsed.path.startswith('/backend-api/'):
            identifiers = parse_qs(parsed.query)
            for key in ('id', 'file_id'):
                if identifiers.get(key):
                    return identifiers[key][0]
            match = re.search(r'/files/([^/]+)', parsed.path)
            if match:
                return match.group(1)
    return None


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

    def verify_model_selection(self, selection):
        """Read the closed picker again immediately before Send; never substitute a model."""
        trigger = self._visible_selector(MODEL_PICKER_SELECTOR)
        text = trigger.inner_text().strip() if trigger is not None else ''
        if (selection.get('model'), selection.get('effort')) != (COMPARISON_MODEL, COMPARISON_EFFORT) or not (
            trigger is not None and trigger.get_attribute('data-selected-reasoning-effort') == COMPARISON_EFFORT
            and trigger.get_attribute('aria-expanded') != 'true'
            and re.fullmatch(r'(?:GPT[-\s]?)?6\.2\s+Sol\s+Medium', text, re.I)):
            raise ChatGPTBrowserError('model_selection_unconfirmed',
                'ChatGPT no longer shows GPT-6.2 Sol Medium. No prompt was sent.')
        return {**selection, 'label': text}

    def select_model(self, model, effort, timeout_ms=None):
        """Pin the requested Sol model and verify Medium, without touching Send."""
        if (model, effort) != (COMPARISON_MODEL, COMPARISON_EFFORT):
            raise ChatGPTBrowserError('model_selection_unavailable',
                'ChatGPT browser selection currently supports only GPT-6.2 Sol Medium.')
        timeout = self._ms(timeout_ms)
        deadline = time.monotonic() + timeout / 1000

        def remaining_ms():
            remaining = int((deadline - time.monotonic()) * 1000)
            if remaining <= 0:
                raise ChatGPTBrowserError('model_selection_unconfirmed',
                    'Timed out verifying GPT-6.2 Sol Medium. No prompt was sent.')
            return remaining

        try:
            trigger = self._poll(lambda: self._visible_selector(MODEL_PICKER_SELECTOR), remaining_ms())
            if trigger is None:
                raise ChatGPTBrowserError('model_selection_unavailable', 'The ChatGPT model picker is unavailable.')
            trigger.click(timeout=remaining_ms())
            switch = self._poll(lambda: self._visible(
                self.page.get_by_role('menuitem', name='Select model', exact=True)), remaining_ms())
            if switch is None:
                raise ChatGPTBrowserError('model_selection_unavailable', 'The ChatGPT model list is unavailable.')
            switch.click(timeout=remaining_ms())
            option = self._poll(lambda: self._visible(
                self.page.get_by_role('menuitemradio', name='GPT-6.2 Sol', exact=True)), remaining_ms())
            if option is None or not option.is_enabled() or option.get_attribute('aria-disabled') == 'true':
                raise ChatGPTBrowserError('model_selection_unavailable', 'GPT-6.2 Sol is not available in this ChatGPT account.')
            option.click(timeout=remaining_ms())

            def pinned():
                label = self._visible_selector(PINNED_MODEL_SELECTOR)
                return label if label is not None and re.fullmatch(
                    r'(?:GPT[-\s]?)?6\.2\s+Sol', label.inner_text().strip(), re.I) else None

            label = self._poll(pinned, remaining_ms())
            if label is None:
                raise ChatGPTBrowserError('model_selection_unconfirmed', 'ChatGPT did not confirm an explicit GPT-6.2 Sol selection.')
            ui_model = label.get_attribute('data-model-selection-label')
            power = self._poll(lambda: self._visible_selector(REASONING_CONTROL_SELECTOR), remaining_ms())
            if power is None:
                raise ChatGPTBrowserError('reasoning_selection_unavailable', 'The ChatGPT reasoning control is unavailable.')
            slider = power.locator('[role="slider"]')
            lower = int(slider.get_attribute('aria-valuemin'))
            upper = int(slider.get_attribute('aria-valuemax'))
            position = int(slider.get_attribute('aria-valuenow'))
            if not 0 <= lower <= position <= upper <= 20:
                raise ChatGPTBrowserError('reasoning_selection_unavailable', 'The ChatGPT reasoning range is unrecognized.')
            # Discover Medium from the UI's reported effort, never from a fixed slider index.
            for key in ['ArrowLeft'] * (position - lower) + ['ArrowRight'] * (upper - lower):
                if trigger.get_attribute('data-selected-reasoning-effort') == effort:
                    break
                previous = slider.get_attribute('aria-valuenow')
                power.press(key, timeout=remaining_ms())
                if not self._poll(lambda: slider.get_attribute('aria-valuenow') != previous, remaining_ms()):
                    raise ChatGPTBrowserError('reasoning_selection_unconfirmed', 'The ChatGPT reasoning control did not change.')
            if trigger.get_attribute('data-selected-reasoning-effort') != effort:
                raise ChatGPTBrowserError('reasoning_selection_unavailable', 'Medium reasoning is not available for GPT-6.2 Sol.')
            if pinned() is None:
                raise ChatGPTBrowserError('model_selection_unconfirmed', 'ChatGPT did not retain the explicit GPT-6.2 Sol selection.')
            self.page.keyboard.press('Escape')

            def confirmed():
                text = trigger.inner_text().strip()
                return text if (trigger.get_attribute('data-selected-reasoning-effort') == effort
                    and re.fullmatch(r'(?:GPT[-\s]?)?6\.2\s+Sol\s+Medium', text, re.I)
                    and trigger.get_attribute('aria-expanded') != 'true') else None

            observed = self._poll(confirmed, remaining_ms())
            if not observed:
                raise ChatGPTBrowserError('model_selection_unconfirmed', 'ChatGPT did not confirm GPT-6.2 Sol Medium before Send.')
            return {'model': model, 'effort': effort, 'label': observed, 'ui_model': ui_model}
        except ChatGPTBrowserError:
            raise
        except Exception as exc:
            raise ChatGPTBrowserError('model_selection_unconfirmed',
                'Could not verify GPT-6.2 Sol Medium in ChatGPT. No prompt was sent.',
                details={'error': type(exc).__name__}) from exc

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
        loaded = self._poll(lambda: self.page.locator(USER_SELECTOR + ', ' + ASSISTANT_SELECTOR).count() > 0, timeout)
        if not loaded:
            raise ChatGPTBrowserError('navigation_failed',
                'The saved ChatGPT conversation has no loaded messages.')

    def messages(self, prompt_sha256=None, length=None, *, include_unanswered_prompt=False,
                 include_user_boundaries=False):
        rows = self.page.evaluate(MESSAGES_JS, {'promptHash': prompt_sha256, 'promptLength': length,
                                                'includeUnansweredPrompt': include_unanswered_prompt,
                                                'includeUserBoundaries': include_user_boundaries})
        for row in rows:
            if row['role'] == 'user' and not row['key'] and row.get('text', '').strip():
                # Some layouts mark the user text but omit its provider message ID.
                # The matcher only accepts a unique full prompt after the saved boundary.
                row['key'] = 'prompt:' + _prompt_hash(row['text'])
            if row['role'] == 'assistant' and row.get('renderedPath') and row['text'].strip():
                row['key'] = 'rendered-answer:' + _prompt_hash(row['text'])
        return rows

    def submission_baseline(self, prompt_sha256, length):
        messages = self.messages(prompt_sha256, length, include_unanswered_prompt=True)
        last_key = (messages[-1]['key'] or '') if messages else ''
        return {'boundary': [message['key'] for message in messages], 'pre_send': {
            'last_turn_key': last_key if last_key.startswith(('message:', 'turn:')) else None,
            'matching_prompt_count': sum(message['role'] == 'user' and _prompt_hash(message['text']) == prompt_sha256
                                         for message in messages),
        }}

    @staticmethod
    def _submission_users(messages, state):
        baseline = state.get('pre_send')
        if baseline is None:
            # Pending checkpoints saved by older workers only have the exact prefix.
            boundary = state['boundary']
            if [message['key'] for message in messages[:len(boundary)]] != boundary:
                return [], 'conversation_boundary_changed'
            return [message for message in messages[len(boundary):] if message['role'] == 'user'], None

        last_key = baseline['last_turn_key']
        if last_key:
            field = 'messageId' if last_key.startswith('message:') else 'turnId'
            identifier = last_key.partition(':')[2]
            anchors = [index for index, message in enumerate(messages) if message.get(field) == identifier]
            if len(anchors) != 1:
                return [], 'conversation_boundary_changed'
            boundary_end = anchors[0] + 1
            prior_matches = sum(message['role'] == 'user' and _prompt_hash(message['text']) == state['prompt_sha256']
                                for message in messages[:boundary_end])
            if prior_matches < baseline['matching_prompt_count']:
                return [], 'ambiguous_user_message'
            return [message for message in messages[boundary_end:] if message['role'] == 'user'], None

        if baseline['matching_prompt_count']:
            return [], 'ambiguous_user_message'
        users = [(index, message) for index, message in enumerate(messages) if message['role'] == 'user']
        matches = [(index, message) for index, message in users
                   if _prompt_hash(message['text']) == state['prompt_sha256']]
        if not matches:
            return [], 'user_message_missing'
        if len(matches) != 1 or matches[0][0] != users[-1][0]:
            return [], 'ambiguous_user_message'
        index, user = matches[0]
        scopes = _assistant_response_scopes(messages[index + 1:])
        if len(scopes) != 1:
            return [], 'assistant_turn_ambiguous' if scopes else 'assistant_turn_missing'
        return [user], None

    def confirm_submission(self, state, timeout_ms=None, *, expected_url=None, checkpoint=None):
        started = time.monotonic()
        timeout = self._ms(timeout_ms)
        deadline = started + timeout / 1000
        boundary = state['boundary']
        reason = 'conversation_url_missing'
        attachment_label_count = 0
        last_messages = []
        extended = False

        def match():
            nonlocal reason, attachment_label_count, last_messages
            last_messages = []
            page_state = self._classify()
            if page_state in {'login_required', 'human_verification_required'}:
                _state_error(page_state)
            url = _try_conversation_url(self.url)
            if not url:
                reason = 'conversation_url_missing'
                return None
            known_url = expected_url or state.get('observed_conversation_url')
            if known_url and url != known_url:
                reason = 'conversation_changed'
                return None
            if not state.get('observed_conversation_url'):
                _remember(state, checkpoint, observed_conversation_url=url, conversation_observed_at=time.time())
            messages = self.messages(state['prompt_sha256'], state.get('prompt_length'))
            last_messages = messages
            users, problem = self._submission_users(messages, state)
            if problem:
                reason = problem
                return None
            if len(users) != 1:
                reason = 'ambiguous_user_message' if users else 'user_message_missing'
                return None
            user = users[0]
            if not user['key'] or user['key'] in boundary:
                reason = 'message_identity_missing'
            elif sum(candidate['key'] == user['key'] for candidate in messages) != 1:
                reason = 'ambiguous_user_message'
            elif _prompt_hash(user['text']) != state['prompt_sha256']:
                reason = 'prompt_mismatch'
            elif not _matches_attachment_names(user, state['filenames']):
                reason = 'attachments_mismatch'
                attachment_label_count = len(user['filenames'])
            else:
                return user['key'], url
            return None

        confirmed = self._poll(match, min(timeout, SUBMISSION_CONFIRM_TIMEOUT_MS))
        remaining = int((deadline - time.monotonic()) * 1000)
        if not confirmed and reason == 'assistant_turn_missing' and remaining > 0:
            # A uniquely matched prompt can precede an identifiable assistant.
            # Keep every matching check, using only the caller's remaining turn budget.
            extended = True
            confirmed = self._poll(match, remaining)
        if not confirmed:
            exact_users = [(index, message) for index, message in enumerate(last_messages)
                           if message['role'] == 'user'
                           and _prompt_hash(message['text']) == state['prompt_sha256']]
            diagnostics = {'elapsed_ms': int((time.monotonic() - started) * 1000),
                           'assistant_wait_extended': extended,
                           'matched_user_identity_kind': None,
                           'assistant_rows_after_match': None,
                           'identified_assistant_scopes_after_match': None,
                           'stop_visible': None}
            if len(exact_users) == 1:
                index, user = exact_users[0]
                identity = (user.get('key') or '').partition(':')[0]
                if identity in ('message', 'turn', 'prompt'):
                    diagnostics['matched_user_identity_kind'] = identity
                following = last_messages[index + 1:]
                diagnostics['assistant_rows_after_match'] = sum(
                    message['role'] == 'assistant' for message in following)
                diagnostics['identified_assistant_scopes_after_match'] = len(_assistant_response_scopes(following))
            fields = {'submission_failure': reason, 'submission_diagnostics': diagnostics}
            if reason == 'attachments_mismatch':
                page_text = self._body_text()
                fields['attachment_check'] = {
                    'turn_label_count': attachment_label_count,
                    'expected_names_visible_on_page': sum(
                        bool(re.search(_filename_pattern(name), page_text)) for name in state['filenames']),
                }
            try:
                diagnostics['stop_visible'] = self._visible_selector(STOP_BUTTON_SELECTOR) is not None
                diagnostics['message_markers'] = self.page.evaluate(MESSAGE_MARKERS_JS)
                if reason == 'user_message_missing':
                    fields['observed_message_markers'] = diagnostics['message_markers']
            except (SoftTimeLimitExceeded, MemoryError):
                raise
            except Exception:
                pass
            _remember(state, checkpoint, **fields)
            raise ChatGPTBrowserError('submission_unconfirmed',
                'Workspace could not verify which ChatGPT turn accepted the prompt.',
                details={'reason': reason})
        user_key, url = confirmed
        _remember(state, checkpoint, user_key=user_key, conversation_url=url, submission_failure=None,
                  attachment_check=None, submission_diagnostics=None)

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
                return len(re.findall(_filename_pattern(name), text))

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

    def send_prompt(self, prompt, timeout_ms=None, *, before_send=None):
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
        if not entered or _prompt_hash(entered) != _prompt_hash(prompt):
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
        if before_send is not None:
            before_send()
        try:
            button.click(timeout=self.action_timeout_ms)
        except Exception as exc:
            raise ChatGPTBrowserError('send_failed', f'Could not submit the prompt: {_brief(exc)}') from exc

    def _message_element(self, key, candidate=None):
        kind, _, identifier = key.partition(':')
        if kind == 'rendered-answer':
            if candidate is None:
                matching = [row for row in self.messages() if row['role'] == 'assistant' and row['key'] == key]
                candidate = matching[0] if len(matching) == 1 else None
            if candidate and candidate.get('renderedPath'):
                # Resolve and verify the position in one DOM operation. A locator
                # resolved again after a rerender can point elsewhere or wait for
                # an old path that will never return.
                handle = self.page.evaluate_handle(r'''({path, text}) => {
                  const el = document.querySelector(path);
                  return el && el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden'
                    && !el.closest('[hidden], [aria-hidden="true"]') && el.innerText === text ? el : null;
                }''', {'path': candidate['renderedPath'], 'text': candidate['text']})
                if (element := handle.as_element()) is not None:
                    return element
                handle.dispose()
            raise ChatGPTBrowserError('turn_unconfirmed', 'The saved ChatGPT response is missing or ambiguous.',
                                      details={'rendered_reply_unavailable': True})
        attribute = {'message': 'data-message-id', 'turn': 'data-turn-id'}.get(kind)
        if not attribute or not re.fullmatch(r'[a-zA-Z0-9_.:-]{1,160}', identifier):
            raise ChatGPTBrowserError('turn_unconfirmed', 'The saved ChatGPT message identity is invalid.')
        elements = self.page.locator(f'[{attribute}={json.dumps(identifier)}]').element_handles()
        if len(elements) != 1:
            raise ChatGPTBrowserError('turn_unconfirmed', 'The saved ChatGPT message is missing or ambiguous.')
        return elements[0]

    @staticmethod
    def _response_scope(message):
        return (message.query_selector(TURN_CONTAINER_SELECTOR)
                or message.query_selector(RESPONSE_CONTAINER_SELECTOR) or message)

    def _turn_messages(self, user_key, prompt_sha256, length=None):
        messages = (self.messages(prompt_sha256, length, include_user_boundaries=True)
                    if user_key.startswith('prompt:') else self.messages(include_user_boundaries=True))
        matches = [index for index, message in enumerate(messages)
                   if message['role'] == 'user' and message['key'] == user_key]
        if len(matches) != 1:
            return None, []
        user = messages[matches[0]]
        if _prompt_hash(user['text']) != prompt_sha256:
            raise ChatGPTBrowserError('turn_unconfirmed', 'The saved ChatGPT user message has changed.')
        assistants = []
        following = messages[matches[0] + 1:]
        for message in following:
            if message['role'] == 'user':
                break
            assistants.append(message)
        user['has_later_user'] = len(assistants) < len(following)
        if user_key.startswith('prompt:') and len(_assistant_response_scopes(assistants)) > 1:
            raise ChatGPTBrowserError('turn_unconfirmed', 'Multiple ChatGPT responses follow the saved prompt.')
        return user, assistants

    def wait_for_completion(self, user_key, prompt_sha256, timeout_ms=None, *, assistant_key=None,
                            saved_response=None, length=None):
        deadline = time.monotonic() + self._ms(timeout_ms) / 1000
        last_answer = None
        last_change = time.monotonic()
        while True:
            state = self._classify()
            if state in {'login_required', 'human_verification_required'}:
                _state_error(state)
            user, assistants = self._turn_messages(user_key, prompt_sha256, length)
            stop_visible = self._visible_selector(STOP_BUTTON_SELECTOR) is not None
            candidate = assistants[-1] if assistants else None
            answer = None
            if candidate and candidate['key'] and not stop_visible:
                key = candidate['key']
                complete = candidate['complete'] and not candidate['busy']
                try:
                    message = self._message_element(key, candidate)
                    scope = self._response_scope(message)
                    if any(element.is_visible() for element in scope.query_selector_all(ERROR_SELECTOR)):
                        raise ChatGPTBrowserError('conversation_error', 'ChatGPT reported an error for the saved turn.')
                    if complete:
                        answer = (key, self.extract_response(key, message=message))
                except ChatGPTBrowserError as exc:
                    # A fingerprint computed during a rerender can disappear
                    # before extraction. Keep waiting for a stable identity.
                    if exc.code != 'turn_unconfirmed' or not key.startswith('rendered-answer:'):
                        raise
            now = time.monotonic()
            if saved_response is not None and answer == (assistant_key, saved_response):
                return answer
            if answer != last_answer:
                last_answer = answer
                last_change = now
            elif answer and now - last_change >= QUIESCENCE_SECONDS:
                if assistant_key and answer[0] != assistant_key:
                    raise ChatGPTBrowserError('turn_unconfirmed', 'The saved ChatGPT assistant response has changed.')
                if saved_response is not None:
                    raise ChatGPTBrowserError('turn_unconfirmed', 'The saved ChatGPT response content has changed.')
                return answer
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if not user or assistant_key:
                    raise ChatGPTBrowserError('turn_unconfirmed', 'Workspace could not verify the saved ChatGPT response.')
                if stop_visible:
                    reason = 'Stop was still visible'
                elif not candidate or not candidate['key']:
                    reason = 'the assistant reply was missing or could not be identified'
                elif candidate['busy']:
                    reason = 'the reply was still marked busy'
                elif not candidate['complete']:
                    reason = 'no completion controls were found for the reply'
                else:
                    reason = 'the reply did not stabilize'
                raise ChatGPTBrowserError('response_timeout',
                    f'Workspace could not confirm ChatGPT completed the saved turn: {reason}.')
            self._sleep(min(POLL_MS, max(1, int(remaining * 1000))))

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

    def extract_response(self, assistant_key, *, message=None):
        message = message if message is not None else self._message_element(assistant_key)
        if assistant_key.startswith('rendered-answer:'):
            observed = message.evaluate(r'''(el) => {
              if (!el.isConnected || !el.getClientRects().length || getComputedStyle(el).visibility === 'hidden'
                  || el.closest('[hidden], [aria-hidden="true"]')) return null;
              const render = ''' + MARKDOWN_JS + r''';
              const body = [...el.querySelectorAll('[data-markdown-text-style="assistant-message"], .markdown')]
                .find(node => node.getClientRects().length && getComputedStyle(node).visibility !== 'hidden') || el;
              return {text: el.innerText, response: render(body) || body.innerText.trim()};
            }''')
            if observed and 'rendered-answer:' + _prompt_hash(observed['text']) == assistant_key:
                return observed['response']
            raise ChatGPTBrowserError('turn_unconfirmed', 'The saved ChatGPT response is missing or ambiguous.')
        body = next((element for element in message.query_selector_all('[data-markdown-text-style="assistant-message"], .markdown')
                     if element.is_visible()), message)
        return self._element_markdown(body)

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

    def _file_candidates(self, user_key, assistant_key, prompt_sha256, length):
        state = self._classify()
        if state in {'login_required', 'human_verification_required'}:
            _state_error(state)
        user, assistants = self._turn_messages(user_key, prompt_sha256, length)
        if user is None or not assistants or assistants[-1]['key'] != assistant_key:
            raise ChatGPTBrowserError('turn_unconfirmed', 'The saved ChatGPT response is no longer available.')
        assistant = assistants[-1]
        scope = self._response_scope(self._message_element(assistant_key, assistant))
        if self._visible_selector(STOP_BUTTON_SELECTOR) is not None or assistant['busy'] or not assistant['complete']:
            raise ChatGPTBrowserError('turn_unconfirmed', 'The saved ChatGPT response is no longer complete.')

        candidates = {}
        ambiguous = False
        owners = {value for value in (assistant['turnId'], assistant['messageId']) if value}
        input_ids = set(user['fileIds'])
        input_ids.update(file_id for href in user['fileLinks'] if (file_id := _file_id(href=href)))
        anchor = 'a[href]'
        panel = self._visible_selector(OUTPUTS_PANEL_SELECTOR)
        if panel is None:
            toggle = self._visible_selector(OUTPUTS_TOGGLE_SELECTOR)
            if toggle is not None:
                controlled = toggle.get_attribute('aria-controls')
                if controlled and re.fullmatch(r'[a-zA-Z0-9_.:-]{1,160}', controlled):
                    panel = self._visible_selector(f'[id={json.dumps(controlled)}]')
        sources = [(scope, False)]
        if panel is not None:
            sources.extend((element, True) for element in panel.element_handles() if element.is_visible())

        for root, from_panel in sources:
            for control in root.query_selector_all(anchor + ', ' + FILE_PREVIEW_SELECTOR):
                if not control.is_visible():
                    continue
                if control.query_selector('xpath=ancestor-or-self::*[@data-testid="citation" or '
                                          '@data-testid="source-link" or @data-testid="input-attachment"][1]'):
                    continue
                if not from_panel and assistant['messageId']:
                    authored = control.query_selector('xpath=ancestor::*[@data-message-author-role][1]')
                    if authored and authored.get_attribute('data-message-id') != assistant['messageId']:
                        continue
                href = control.get_attribute('href') or ''
                label = control.get_attribute('aria-label') or ''
                preview = label.startswith('Open preview of ')
                download_attr = control.get_attribute('download')
                library = _library_reference(href) if not from_panel else None
                if library:
                    provider_id, version_id = library
                    if provider_id in input_ids:
                        continue
                    name = control.inner_text().strip()
                    if Path(name).suffix.lower() not in DOWNLOAD_EXTENSIONS:
                        name = ''
                    identity = f'library:{provider_id}'
                    if version_id:
                        identity += f':revision:{version_id}'
                    candidates[identity] = DownloadCandidate(identity, name, control, False,
                        provider_id, href, library=True, version_id=version_id, has_later_user=user['has_later_user'])
                    continue
                if not preview and not is_download_candidate(href, download_attr):
                    continue
                provider_id = _file_id(control, href)
                if provider_id in input_ids:
                    continue
                if from_panel and 'file:' + str(provider_id) not in candidates:
                    entry = control.query_selector(
                        'xpath=ancestor-or-self::*[@data-source-turn-id or @data-source-message-id or @data-turn-id or @data-message-id][1]')
                    if not entry or not any(entry.get_attribute(attr) in owners for attr in (
                            'data-source-turn-id', 'data-source-message-id', 'data-turn-id', 'data-message-id')):
                        continue
                if preview:
                    name = label.removeprefix('Open preview of ').strip()
                else:
                    label = control.inner_text().strip()
                    name = download_attr if download_attr and download_attr.lower() != 'true' else ''
                    if not name and any(label.lower().endswith(ext) for ext in DOWNLOAD_EXTENSIONS):
                        name = label
                if provider_id:
                    identity = 'file:' + provider_id
                else:
                    # A unique native card label can be re-found inside the exact saved answer.
                    # Hash the link identity so signed URLs are never saved in the checkpoint.
                    identity = ('preview:' if preview else 'link:') + hashlib.sha256(
                        (name if preview else href).encode()).hexdigest()
                if identity in candidates:
                    ambiguous |= preview and not provider_id
                    continue
                candidates[identity] = DownloadCandidate(identity, name, control, preview, provider_id, href)
        # A Library link and a native card can refer to the same file. The link
        # can identify a revision while the card may only open the current file.
        for provider_id in {candidate.file_id for candidate in candidates.values() if candidate.library}:
            candidates.pop('file:' + provider_id, None)
        return candidates, ambiguous

    def _open_outputs(self):
        toggle = self._visible_selector(OUTPUTS_TOGGLE_SELECTOR)
        if toggle is not None and toggle.get_attribute('aria-expanded') == 'false':
            toggle.click(timeout=self.action_timeout_ms)

    def _card_download_control(self, card):
        # ChatGPT also renders Download on the verified file's own resource
        # row. Use it only when there is exactly one preview and download in that row.
        return card.evaluate_handle(r'''(preview, selector) => {
          const row = preview.closest('[class~="group/resource-row"]');
          if (!row) return null;
          const previews = row.querySelectorAll(selector);
          const downloads = row.querySelectorAll('button[aria-label="Download file"]');
          return previews.length === 1 && previews[0] === preview && downloads.length === 1
            ? downloads[0] : null;
        }''', FILE_PREVIEW_SELECTOR).as_element()

    def _preview_viewer(self, candidate, card, timeout_ms):
        if self._visible_selector(FILE_PREVIEW_CLOSE_SELECTOR) is not None:
            raise ChatGPTBrowserError('download_failed', 'A ChatGPT file viewer was already open.')
        card.click(timeout=timeout_ms)

        def matching_viewer():
            viewers = self.page.locator(FILE_VIEWER_SELECTOR)
            matches = []
            for index in range(viewers.count()):
                viewer = viewers.nth(index)
                if not viewer.is_visible() or self._visible(viewer.locator(FILE_PREVIEW_CLOSE_SELECTOR)) is None:
                    continue
                viewer_id = _file_id(viewer)
                title = self._visible(viewer.locator('h1, h2, h3, [role="heading"], [data-testid="file-viewer-title"]'))
                name = (viewer.get_attribute('data-filename') or (title.inner_text() if title is not None else '')
                        or viewer.get_attribute('aria-label') or '').strip()
                identity_matches = viewer_id == candidate.file_id if viewer_id and candidate.file_id else name == candidate.name
                if identity_matches and (control := self._visible(viewer.locator(FILE_PREVIEW_DOWNLOAD_SELECTOR))) is not None:
                    matches.append((viewer, control))
            return matches[0] if len(matches) == 1 else None

        result = self._poll(matching_viewer, timeout_ms)
        if result is None:
            raise ChatGPTBrowserError('download_failed',
                f'Workspace could not verify a Download control for the ChatGPT file {candidate.name}.')
        return result

    @contextmanager
    def _library_viewer(self, candidate, timeout_ms):
        if candidate.has_later_user and not candidate.version_id:
            raise ChatGPTBrowserError('download_revision_unverified',
                'ChatGPT linked to the current Library document. Workspace could not verify the revision for this earlier turn.')
        page = self.page.context.new_page()
        library = ChatGPTPage(page, self.action_timeout_ms)
        try:
            deadline = time.monotonic() + timeout_ms / 1000
            try:
                library.goto(urljoin(BASE_URL, candidate.href), timeout_ms=timeout_ms)
            except ChatGPTBrowserError as exc:
                raise ChatGPTBrowserError('download_failed', 'Workspace could not open the referenced ChatGPT Library document.') from exc

            expected = (candidate.file_id, candidate.version_id)
            reason = 'the Library document was not identified'

            def verified_download():
                nonlocal reason
                state = library._classify()
                if state in {'login_required', 'human_verification_required'}:
                    _state_error(state)
                if _library_reference(library.url) != expected:
                    reason = 'the opened Library page did not identify the referenced file and revision'
                    return None
                overlays = [viewer for viewer in page.locator(LIBRARY_DOCX_VIEWER_SELECTOR).element_handles()
                            if viewer.is_visible()]
                if overlays:
                    # The Library route carries the file ID in this layout. The
                    # visible DOCX panel and Download action share one overlay.
                    if len(overlays) != 1:
                        reason = 'multiple Library document previews were visible'
                        return None
                    viewer = overlays[0]
                    previews = [panel for panel in viewer.query_selector_all(LIBRARY_DOCX_PREVIEW_SELECTOR)
                                if panel.is_visible() and panel.get_attribute('aria-hidden') != 'true']
                    if len(previews) != 1 or not candidate.name:
                        reason = 'the referenced DOCX did not have one identifiable Library preview'
                        return None
                    preview = previews[0]
                    ids = {_file_id(element) for element in (viewer, preview)} - {None}
                    revisions = {element.get_attribute('data-file-version-id') for element in (viewer, preview)} - {None}
                    if ids - {candidate.file_id} or (candidate.version_id and revisions != {candidate.version_id}):
                        reason = 'the Library preview did not match the referenced file or revision'
                        return None
                    name = (preview.get_attribute('aria-label') or '').strip()
                    controls = viewer.query_selector_all(LIBRARY_DOWNLOAD_SELECTOR)
                else:
                    viewers = [viewer for viewer in page.locator(FILE_VIEWER_SELECTOR).element_handles()
                               if viewer.is_visible() and _file_id(viewer) == candidate.file_id]
                    if len(viewers) != 1:
                        reason = 'there was no unique preview with the referenced Library file ID'
                        return None
                    viewer = viewers[0]
                    if candidate.version_id and viewer.get_attribute('data-file-version-id') != candidate.version_id:
                        reason = 'the Library preview did not match the referenced revision'
                        return None
                    heading = next((element for element in viewer.query_selector_all('h1, h2, h3, [role="heading"]')
                                    if element.is_visible()), None)
                    name = (viewer.get_attribute('data-filename') or (heading.inner_text() if heading else '')).strip()
                    controls = viewer.query_selector_all(FILE_PREVIEW_DOWNLOAD_SELECTOR)
                if (Path(name).suffix.lower() not in DOWNLOAD_EXTENSIONS or
                        candidate.name and not re.fullmatch(_filename_pattern(candidate.name), name)):
                    reason = 'the Library preview filename did not match the referenced document'
                    return None
                if len(controls) == 1 and controls[0].is_visible() and controls[0].is_enabled():
                    return controls[0], candidate.name or name
                reason = 'the matched Library preview did not have one usable Download control'
                return None

            matched = library._poll(verified_download, max(1, int((deadline - time.monotonic()) * 1000)))
            if matched is None:
                raise ChatGPTBrowserError('download_failed',
                    f'Workspace could not verify a Download control for the referenced ChatGPT Library document: {reason}.')
            control, name = matched
            if _library_reference(library.url) != expected:
                raise ChatGPTBrowserError('download_failed', 'The selected ChatGPT Library file changed before download.')
            remaining = max(1, int((deadline - time.monotonic()) * 1000))
            yield page, control, name, remaining
        finally:
            page.close()

    def download_generated_files(self, download_dir, *, user_key, assistant_key, prompt_sha256,
                                 expected_ids=(), remember=None, guard=None, timeout_ms=None, length=None):
        directory = Path(download_dir)
        if directory.exists() and directory.is_symlink():
            raise ChatGPTBrowserError('download_failed', 'The download directory cannot be a symlink.')
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        deadline = time.monotonic() + self._ms(timeout_ms) / 1000
        discovery_deadline = min(deadline, time.monotonic() + self.action_timeout_ms / 1000)
        known = set(expected_ids)

        def scan():
            def current():
                try:
                    return self._file_candidates(user_key, assistant_key, prompt_sha256, length)
                except ChatGPTBrowserError as exc:
                    if not exc.details.get('rendered_reply_unavailable'):
                        raise
                    return None

            found = self._poll(current, min(self.action_timeout_ms, int((deadline - time.monotonic()) * 1000)))
            if found is None:
                raise ChatGPTBrowserError('turn_unconfirmed', 'Workspace could not reverify the saved ChatGPT reply during file capture.')
            candidates, ambiguous = found
            if candidates.keys() - known:
                known.update(candidates)
                if remember is not None:
                    remember(sorted(known))
            if len(candidates) > MAX_DOWNLOADS:
                raise ChatGPTBrowserError('download_failed',
                    f'ChatGPT exposed more than {MAX_DOWNLOADS} downloadable files for this turn.')
            if ambiguous:
                raise ChatGPTBrowserError('download_failed',
                    'ChatGPT showed multiple files that Workspace could not distinguish.')
            return candidates

        self._open_outputs()
        while True:
            candidates = scan()
            remaining = discovery_deadline - time.monotonic()
            if remaining <= 0:
                break
            self._sleep(min(POLL_MS, max(1, int(remaining * 1000))))
        if known - candidates.keys():
            raise ChatGPTBrowserError('download_missing', 'A file previously shown for this ChatGPT turn is missing.')

        generated = []
        for identity in candidates:
            if guard is not None:
                guard()
            candidate = scan().get(identity)
            if candidate is None:
                raise ChatGPTBrowserError('download_missing', 'A file for this ChatGPT turn disappeared before download.')
            timeout = min(self.action_timeout_ms, int((deadline - time.monotonic()) * 1000))
            if timeout <= 0:
                raise ChatGPTBrowserError('download_failed', 'ChatGPT file capture reached its deadline.')
            viewer = None
            with ExitStack() as tabs:
                page = self.page
                suggested = candidate.name
                try:
                    control = candidate.control
                    href = control.get_attribute('href') or ''
                    label = control.get_attribute('aria-label') or ''
                    if (href != candidate.href or _file_id(control, href) != candidate.file_id
                            or (candidate.preview and (not label.startswith('Open preview of ')
                                or label.removeprefix('Open preview of ').strip() != candidate.name))):
                        raise ChatGPTBrowserError('download_failed', 'ChatGPT changed the selected file before download.')
                    if candidate.library:
                        page, control, suggested, timeout = tabs.enter_context(self._library_viewer(candidate, timeout))
                    elif candidate.preview:
                        card_download = self._card_download_control(control)
                        if card_download is None:
                            viewer, control = self._preview_viewer(candidate, control, timeout)
                        else:
                            control.hover(timeout=timeout)
                            control = card_download
                    with page.expect_download(timeout=timeout) as download_info:
                        control.click(timeout=timeout)
                    download = download_info.value
                except (ChatGPTBrowserError, SoftTimeLimitExceeded):
                    raise
                except Exception as exc:
                    raise ChatGPTBrowserError('download_failed',
                        f'Could not download a ChatGPT generated file: {_brief(exc)}',
                        details={'error': type(exc).__name__}) from exc
                suggested_name = getattr(download, 'suggested_filename', None) or suggested or 'download'
                filename = _safe_name(suggested_name)
                if (candidate.preview or candidate.library) and not re.fullmatch(_filename_pattern(suggested), filename):
                    raise ChatGPTBrowserError('download_failed', 'The downloaded filename did not match the selected ChatGPT document.')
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
            if viewer is not None and self._visible(viewer) is not None:
                close = self._visible(viewer.locator(FILE_PREVIEW_CLOSE_SELECTOR))
                if close is None:
                    raise ChatGPTBrowserError('download_failed', 'The selected ChatGPT file viewer could not be closed.')
                close.click(timeout=timeout)
                if not self._poll(lambda: self._visible(viewer) is None, timeout):
                    raise ChatGPTBrowserError('download_failed', 'The selected ChatGPT file viewer stayed open.')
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
        final = scan()
        if set(final) != set(candidates) or known != set(final):
            raise ChatGPTBrowserError('download_failed', 'ChatGPT changed the files shown for this turn during capture.')
        if any(file.library and file.has_later_user and not file.version_id for file in final.values()):
            raise ChatGPTBrowserError('download_revision_unverified',
                'A later turn appeared before Workspace could verify the revision of the ChatGPT Library document.')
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


def _deadline(timeout_seconds):
    overall = float(timeout_seconds if timeout_seconds is not None else _seconds_setting(
        'CHATGPT_BROWSER_TIMEOUT_SECONDS', 600))
    if overall <= 0:
        raise ValueError('The ChatGPT turn timeout must be positive.')
    deadline = time.monotonic() + overall

    def remaining_ms():
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            raise ChatGPTBrowserError('response_timeout', 'ChatGPT capture reached its deadline.')
        return remaining

    return remaining_ms


def _remember(state, checkpoint, **changes):
    if checkpoint is not None:
        checkpoint(changes)
    state.update(changes)


def _capture_response(page, state, download_dir, remaining_ms, checkpoint, guard, *, read_canvas):
    def save(**changes):
        _remember(state, checkpoint, **changes)

    wait_ms = remaining_ms()
    if state.get('assistant_key'):
        wait_ms = min(wait_ms, _action_timeout_ms())
    assistant_key, response = page.wait_for_completion(
        state['user_key'], state['prompt_sha256'], timeout_ms=wait_ms,
        assistant_key=state.get('assistant_key'), saved_response=state.get('response'), length=state.get('prompt_length'))
    if 'response' in state and response != state['response']:
        raise ChatGPTBrowserError('turn_unconfirmed', 'The saved ChatGPT response content has changed.')
    if 'response' not in state:
        save(assistant_key=assistant_key, response=response)
    if read_canvas:
        draft = page.extract_canvas_draft(timeout_ms=min(remaining_ms(), _action_timeout_ms()))
        save(output_draft=draft)
    elif 'output_draft' not in state:
        save(output_draft=None)
    files = page.download_generated_files(
        download_dir, user_key=state['user_key'], assistant_key=assistant_key,
        prompt_sha256=state['prompt_sha256'], length=state.get('prompt_length'),
        expected_ids=state.get('expected_files', ()),
        remember=lambda identities: save(expected_files=identities), guard=guard, timeout_ms=remaining_ms())
    if not response and not files:
        raise ChatGPTBrowserError('extraction_failed', 'The completed ChatGPT turn had no readable response or downloadable files.')
    page.wait_for_completion(state['user_key'], state['prompt_sha256'],
                             timeout_ms=min(remaining_ms(), _action_timeout_ms()), assistant_key=assistant_key,
                             saved_response=response, length=state.get('prompt_length'))
    if _try_conversation_url(page.url) != state['conversation_url']:
        raise ChatGPTBrowserError('turn_unconfirmed', 'The saved ChatGPT conversation changed during file capture.')
    return TurnResult(response=response, output_draft=state['output_draft'], generated_files=files,
                      chatgpt_conversation_url=state['conversation_url'],
                      capture_outcome='captured' if files else 'no_output_found')


def resume_capture(*, state, download_dir, timeout_seconds=None, cdp_url=None, checkpoint=None, guard=None):
    """Reopen a saved conversation without access to the send path."""
    state = dict(state)
    canonical = validate_conversation_url(state.get('conversation_url') or state.get('observed_conversation_url'))
    if not state.get('prompt_sha256') or (not state.get('user_key') and 'boundary' not in state):
        raise ChatGPTBrowserError('submission_unconfirmed', 'Workspace has no saved ChatGPT submission to verify.')
    remaining_ms = _deadline(timeout_seconds)
    with _profile_lock():
        with _open_chatgpt_page(cdp_url=cdp_url) as page:
            page.open_conversation(canonical, timeout_ms=min(remaining_ms(), _action_timeout_ms()))

            def verify_user():
                user, _ = page._turn_messages(state['user_key'], state['prompt_sha256'], state.get('prompt_length'))
                return user is not None and _matches_attachment_names(user, state.get('filenames', ()))

            if not state.get('user_key'):
                page.confirm_submission(state, timeout_ms=remaining_ms(),
                                        expected_url=canonical, checkpoint=checkpoint)
            elif not page._poll(verify_user, min(remaining_ms(), _action_timeout_ms())):
                raise ChatGPTBrowserError('turn_unconfirmed', 'Workspace could not reopen the saved ChatGPT user message.')
            return _capture_response(page, state, download_dir, remaining_ms, checkpoint, guard,
                                     read_canvas=False)


def run_turn(*, prompt, files, conversation_url=None, download_dir, timeout_seconds=None,
             cdp_url=None, checkpoint=None, guard=None, model=None, reasoning_effort=None):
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
    remaining_ms = _deadline(timeout_seconds)

    with _profile_lock():
        with _open_chatgpt_page(cdp_url=cdp_url) as page:
            if canonical is None:
                page.open_new_chat()
            else:
                page.open_conversation(canonical)
            selection = (page.select_model(model, reasoning_effort, timeout_ms=min(remaining_ms(), _action_timeout_ms()))
                         if model is not None else None)
            if staged:
                page.upload_files(staged, timeout_ms=remaining_ms())
            state = {'send_started': True, 'prompt_sha256': _prompt_hash(prompt),
                     'prompt_length': prompt_length(prompt),
                     'filenames': [item.get('filename') or Path(item['staged_path']).name for item in staged]}
            if selection is not None:
                state['model_selection'] = selection

            def before_send():
                if selection is not None:
                    state['model_selection'] = page.verify_model_selection(selection)
                state.update(page.submission_baseline(state['prompt_sha256'], state['prompt_length']))
                if checkpoint is not None:
                    checkpoint(state)

            page.send_prompt(prompt, timeout_ms=remaining_ms(), before_send=before_send)
            _remember(state, checkpoint, send_click_returned_at=time.time())
            page.confirm_submission(state, timeout_ms=remaining_ms(),
                                    expected_url=canonical, checkpoint=checkpoint)
            return _capture_response(page, state, download_dir, remaining_ms, checkpoint, guard, read_canvas=True)
