"""Model selection in local Chromium fixtures; every network request is blocked."""
import json

import pytest

from backend.workspace import chatgpt_browser as browser
from tests.test_chatgpt_capture_playwright import chromium


MODEL_PICKER_PAGE = r"""
<button aria-label="Select ChatGPT model" id="picker" aria-expanded="false"></button>
<div id="menu" role="menu" hidden>
  <div data-explicit-model="false" id="header"><span data-model-selection-label="other" id="model-label"></span></div>
  <div role="menuitem" aria-label="Select model" id="choose">Select model</div>
  <div id="models" hidden><div role="menuitemradio" aria-checked="false" id="sol">GPT-6.2 Sol</div></div>
  <div role="menuitem" tabindex="0" data-reasoning-slider="true" id="power">Power
    <span role="slider" aria-hidden="true" aria-valuemin="0" id="slider"></span>
  </div>
</div>
<div id="prompt-textarea" contenteditable="true"></div>
<button id="send" onclick="window.sent++">Send</button>
<script>
const config = CONFIG;
let levels = config.levels || ['none', 'medium', 'high', 'xhigh'];
let position = config.start === undefined ? 2 : config.start;
let model = config.initial_model || '6.3 Astra';
window.sent = 0; window.modelClicks = 0;
const el = id => document.getElementById(id);
function render() {
  el('picker').textContent = model + ' ' + levels[position][0].toUpperCase() + levels[position].slice(1);
  el('picker').setAttribute('data-selected-reasoning-effort', levels[position]);
  el('model-label').textContent = model;
  el('slider').setAttribute('aria-valuenow', position);
  el('slider').setAttribute('aria-valuemax', levels.length - 1);
}
el('picker').onclick = () => {el('menu').hidden = false; el('picker').setAttribute('aria-expanded', 'true');};
el('choose').onclick = () => {el('models').hidden = false; el('power').hidden = true;};
el('sol').onclick = () => {
  window.modelClicks++;
  if (config.noop_model) return;
  model = '6.2 Sol'; el('sol').setAttribute('aria-checked', 'true');
  el('header').setAttribute('data-explicit-model', 'true');
  el('model-label').setAttribute('data-model-selection-label', 'gpt-6-2-thinking-wm');
  el('models').hidden = true; el('power').hidden = false; render();
};
el('power').onkeydown = event => {
  if (config.stuck) return;
  if (event.key === 'ArrowLeft') position = Math.max(0, position - 1);
  if (event.key === 'ArrowRight') position = Math.min(levels.length - 1, position + 1);
  render();
};
document.addEventListener('keydown', event => {
  if (event.key === 'Escape') {
    el('menu').hidden = true; el('picker').setAttribute('aria-expanded', 'false');
    if (config.wrong_readback) el('picker').textContent = '6.1 Sol Medium';
  }
});
if (config.disabled_model) el('sol').setAttribute('aria-disabled', 'true');
render();
if (config.missing_model) el('sol').remove();
</script>
"""


@pytest.fixture
def model_picker(chromium):
    context = chromium.new_context(service_workers='block')
    requests = []
    context.route('**/*', lambda route: (requests.append(route.request.url), route.abort()))
    page = context.new_page()
    def load(**options):
        page.set_content(MODEL_PICKER_PAGE.replace('CONFIG', json.dumps(options)))
        return browser.ChatGPTPage(page, action_timeout_ms=200)
    yield load, page
    assert page.evaluate('window.sent') == 0
    assert requests == []
    context.close()


@pytest.mark.parametrize('options', [
    {},  # Wrong model and High reasoning.
    {'levels': ['none', 'low', 'medium', 'high'], 'start': 0},  # Medium is not a fixed index.
    {'initial_model': '6.2 Sol', 'start': 1},  # Default can display the target without pinning it.
])
def test_select_model_pins_sol_and_verifies_medium_without_send(model_picker, options):
    load, page = model_picker
    driver = load(**options)
    result = driver.select_model('gpt-6.2-sol', 'medium', timeout_ms=1000)
    assert result == {'model': 'gpt-6.2-sol', 'effort': 'medium', 'label': '6.2 Sol Medium',
                      'ui_model': 'gpt-6-2-thinking-wm'}
    assert page.evaluate('window.modelClicks') == 1
    assert page.locator('#picker').get_attribute('aria-expanded') == 'false'


@pytest.mark.parametrize(('options', 'code'), [
    ({'missing_model': True}, 'model_selection_unavailable'),
    ({'disabled_model': True}, 'model_selection_unavailable'),
    ({'noop_model': True}, 'model_selection_unconfirmed'),
    ({'levels': ['none', 'high', 'xhigh']}, 'reasoning_selection_unavailable'),
    ({'stuck': True}, 'reasoning_selection_unconfirmed'),
    ({'wrong_readback': True}, 'model_selection_unconfirmed'),
])
def test_selection_failure_never_falls_back_or_sends(model_picker, options, code):
    load, page = model_picker
    driver = load(**options)
    with pytest.raises(browser.ChatGPTBrowserError) as exc:
        driver.select_model('gpt-6.2-sol', 'medium', timeout_ms=200)
    assert exc.value.code == code


def test_unsupported_model_is_rejected_before_picker_interaction(model_picker):
    load, page = model_picker
    driver = load()
    with pytest.raises(browser.ChatGPTBrowserError) as exc:
        driver.select_model('gpt-6.3-astra', 'high')
    assert exc.value.code == 'model_selection_unavailable'
    assert page.locator('#picker').get_attribute('aria-expanded') == 'false'


def test_pre_send_verification_rejects_a_changed_effort(model_picker):
    load, page = model_picker
    driver = load()
    selection = driver.select_model('gpt-6.2-sol', 'medium', timeout_ms=1000)
    assert driver.verify_model_selection(selection) == selection
    page.locator('#picker').click()
    page.locator('#power').press('ArrowRight')
    page.keyboard.press('Escape')
    with pytest.raises(browser.ChatGPTBrowserError) as exc:
        driver.verify_model_selection(selection)
    assert exc.value.code == 'model_selection_unconfirmed'
