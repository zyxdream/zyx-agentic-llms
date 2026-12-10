const {
  test
} = require('../../../frontend/node_modules/@playwright/test');
const {
  Backend,
  open,
  send,
  expect
} = require('./backend.cjs');
let backend;
test.beforeEach(async ({
  context
}) => {
  backend = new Backend();
  await backend.mount(context);
});
test.afterEach(async () => {
  for (const hook of backend.releases || []) hook();
  expect(backend.unknown).toEqual([]);
});

test('composer surfaces the catalog and submits the selected model', async ({
  page
}) => {
  backend.autoComplete = true;
  await open(page, backend);
  const current = page.getByRole('button', {
    name: 'Model: OpenAI GPT-6.1 Sol'
  });
  await expect(current).toBeVisible();
  await current.click();
  const list = page.getByRole('listbox', {
    name: 'Choose model'
  });
  await expect(list).toBeVisible();
  await expect(page.getByRole('option', {
    name: /OpenAI GPT-6.1 Sol/
  })).toHaveAttribute('aria-selected', 'true');
  await page.getByRole('option', {
    name: /DeepSeek V4.1 Flash/
  }).click();
  await expect(page.getByRole('button', {
    name: 'Model: DeepSeek V4.1 Flash'
  })).toBeVisible();
  await send(page);
  await expect(page.getByText('Replay answer', {
    exact: true
  })).toBeVisible();
  expect(backend.lastSubmission.model_selection).toBe('deepseek-flash');
  await page.reload();
  await expect(page.getByRole('button', {
    name: 'Model: DeepSeek V4.1 Flash'
  })).toBeVisible();
});

test('an unconfigured provider stays disabled in the catalog', async ({
  page
}) => {
  backend.modelsAvailable = {
    subq: false
  };
  await open(page, backend);
  await page.getByRole('button', {
    name: 'Model: OpenAI GPT-6.1 Sol'
  }).click();
  await expect(page.getByRole('option', {
    name: /SubQ Savant 1.4/
  })).toBeDisabled();
  await expect(page.getByRole('option', {
    name: /DeepSeek V4.1 Flash/
  })).toBeEnabled();
});
