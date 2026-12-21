import React from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import WorkspaceComposer from './WorkspaceComposer';

const models = [
  { key: 'openai-sol', label: 'OpenAI GPT-6.2 Sol', provider: 'openai', available: true },
  { key: 'deepseek-flash', label: 'DeepSeek V4.1 Flash', provider: 'deepseek', available: true },
  { key: 'subq-savant', label: 'SubQ Savant 1.4', provider: 'subq', available: false }
];

const judgeModels = [
  { key: 'openai-sol', label: 'OpenAI GPT-6.2 Sol', provider: 'openai', available: true },
  { key: 'deepseek-flash', label: 'DeepSeek V4.1 Flash', provider: 'deepseek', available: true },
  { key: 'subq-savant', label: 'SubQ Savant 1.4', provider: 'subq', available: false }
];

const products = [
  { key: 'chatgpt-web', label: 'ChatGPT (Web)', provider: 'chatgpt-web', model: 'chatgpt-web', available: true }
];

const preparation = {
  documents: [],
  excludedIds: new Set(),
  blocked: false,
  transferring: 0,
  error: ''
};

function renderComposer(overrides = {}) {
  const props = {
    query: 'Draft a summary',
    onQuery: jest.fn(),
    onSubmit: event => event.preventDefault(),
    onAttach: jest.fn(),
    disabled: false,
    busy: false,
    active: false,
    controlBusy: false,
    onStop: jest.fn(),
    preparation,
    onPanel: jest.fn(),
    onRemove: jest.fn(),
    model: 'openai-sol',
    models,
    onModel: jest.fn(),
    mode: null,
    onCompare: jest.fn(),
    judgeModels,
    generatorA: '',
    generatorB: '',
    judges: [],
    onGenerator: jest.fn(),
    onJudges: jest.fn(),
    ...overrides
  };
  render(<WorkspaceComposer {...props} />);
  return props;
}

test('surfaces the current model and offers the catalog choices', () => {
  renderComposer();
  expect(screen.getByRole('button', { name: 'Model: OpenAI GPT-6.2 Sol' })).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Model: OpenAI GPT-6.2 Sol' }));
  const list = screen.getByRole('listbox', { name: 'Choose model' });
  expect(list).toBeInTheDocument();
  expect(screen.getByRole('option', { name: /OpenAI GPT-6.2 Sol/ })).toHaveAttribute('aria-selected', 'true');
  expect(screen.getByRole('option', { name: /DeepSeek V4.1 Flash/ })).toBeEnabled();
  expect(screen.getByRole('option', { name: /SubQ Savant 1.4/ })).toBeDisabled();
});

test('chooses another model and closes the menu', () => {
  const props = renderComposer();
  fireEvent.click(screen.getByRole('button', { name: 'Model: OpenAI GPT-6.2 Sol' }));
  fireEvent.click(screen.getByRole('option', { name: /DeepSeek V4.1 Flash/ }));
  expect(props.onModel).toHaveBeenCalledWith('deepseek-flash');
  expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
});

test('closes the menu on Escape', () => {
  renderComposer();
  fireEvent.click(screen.getByRole('button', { name: 'Model: OpenAI GPT-6.2 Sol' }));
  fireEvent.keyDown(document, { key: 'Escape' });
  expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
});

test('model selection is disabled while a request is active', () => {
  renderComposer({ active: true });
  expect(screen.getByRole('button', { name: 'Model: OpenAI GPT-6.2 Sol' })).toBeDisabled();
});

test('offers separate model and product comparisons in the model menu', () => {
  const props = renderComposer({products});
  fireEvent.click(screen.getByRole('button', { name: 'Model: OpenAI GPT-6.2 Sol' }));
  expect(screen.queryByRole('option', {name: /ChatGPT \(Web\)/})).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('option', { name: 'Compare models' }));
  expect(props.onCompare).toHaveBeenCalledWith('models');
  fireEvent.click(screen.getByRole('button', { name: 'Model: OpenAI GPT-6.2 Sol' }));
  fireEvent.click(screen.getByRole('option', { name: 'Compare products' }));
  expect(props.onCompare).toHaveBeenCalledWith('products');
});

test('starts comparison with two empty model slots and no selected judges', () => {
  renderComposer({ mode: 'models', products });
  expect(screen.getByRole('button', { name: 'Model: Compare models' })).toBeInTheDocument();
  expect(screen.getAllByRole('button', { name: 'Model: Select model' })).toHaveLength(2);
  expect(screen.getByText('Choose two models to compare.')).toBeInTheDocument();
  expect(screen.getByText('Choose at least one judge.')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Send', exact: true })).toBeDisabled();
  expect(screen.getByRole('checkbox', { name: /SubQ Savant 1.4/ })).toBeDisabled();
  expect(screen.queryByRole('checkbox', { name: /SubQ Snap/ })).not.toBeInTheDocument();
  for (const button of screen.getAllByRole('button', {name: 'Model: Select model'})) {
    fireEvent.click(button);
    expect(screen.queryByRole('option', {name: /ChatGPT \(Web\)/})).not.toBeInTheDocument();
    fireEvent.keyDown(document, {key: 'Escape'});
  }
});

test('rejects identical comparison models', () => {
  renderComposer({
    mode: 'models',
    generatorA: 'openai-sol',
    generatorB: 'openai-sol'
  });
  expect(screen.getByRole('alert')).toHaveTextContent('Choose two different models.');
  expect(screen.getByRole('button', { name: 'Send', exact: true })).toBeDisabled();
});

test('allows sending a comparison with two distinct models and one judge', () => {
  renderComposer({
    mode: 'models',
    generatorA: 'openai-sol',
    generatorB: 'deepseek-flash',
    judges: ['deepseek-flash']
  });
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Send', exact: true })).toBeEnabled();
});

test('offers only ChatGPT (Web) in the product picker and requires an explicit selection', () => {
  const props = renderComposer({
    mode: 'products',
    products,
    generatorA: 'openai-sol',
    judges: ['openai-sol', 'deepseek-flash']
  });
  expect(screen.getByRole('checkbox', { name: /OpenAI GPT-6.2 Sol/ })).toBeChecked();
  expect(screen.getByRole('checkbox', { name: /DeepSeek V4.1 Flash/ })).toBeChecked();
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Send', exact: true })).toBeDisabled();
  expect(screen.getByText(/selects GPT-6.2 Sol with Medium reasoning/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Model: OpenAI GPT-6.2 Sol' }));
  expect(screen.queryByRole('option', { name: /ChatGPT \(Web\)/ })).not.toBeInTheDocument();
  fireEvent.keyDown(document, { key: 'Escape' });
  fireEvent.click(screen.getByRole('button', { name: 'Product: Select product' }));
  expect(screen.getAllByRole('option')).toHaveLength(1);
  fireEvent.click(screen.getByRole('option', { name: /ChatGPT \(Web\)/ }));
  expect(props.onGenerator).toHaveBeenCalledWith('b', 'chatgpt-web');
  fireEvent.click(screen.getByRole('checkbox', { name: /OpenAI GPT-6.2 Sol/ }));
  expect(props.onJudges).toHaveBeenCalledWith('openai-sol');
});

test('one available Workspace model enables product comparison only', () => {
  renderComposer({
    models: [models[0]],
    products
  });
  fireEvent.click(screen.getByRole('button', { name: 'Model: OpenAI GPT-6.2 Sol' }));
  expect(screen.getByRole('option', { name: 'Compare models' })).toBeDisabled();
  expect(screen.getByRole('option', { name: 'Compare products' })).toBeEnabled();
});

test('product comparison is unavailable without a product in the catalog', () => {
  renderComposer();
  fireEvent.click(screen.getByRole('button', {name: 'Model: OpenAI GPT-6.2 Sol'}));
  expect(screen.getByRole('option', {name: 'Compare products'})).toBeDisabled();
  expect(screen.getByRole('option', {name: 'Compare models'})).toBeEnabled();
});

test.each([['chatgpt-web', 'openai-sol'], ['openai-sol', 'deepseek-flash']])('rejects an invalid product pair %s / %s', (generatorA, generatorB) => {
  renderComposer({
    mode: 'products',
    products,
    generatorA,
    generatorB,
    judges: ['openai-sol']
  });
  expect(screen.getByRole('button', { name: 'Send', exact: true })).toBeDisabled();
});

test('reports result model and judge choices to the workspace', () => {
  const props = renderComposer({ mode: 'models' });
  fireEvent.click(screen.getAllByRole('button', { name: 'Model: Select model' })[0]);
  fireEvent.click(screen.getByRole('option', { name: /DeepSeek V4.1 Flash/ }));
  expect(props.onGenerator).toHaveBeenCalledWith('a', 'deepseek-flash');
  fireEvent.click(screen.getByRole('checkbox', { name: /OpenAI GPT-6.2 Sol/ }));
  expect(props.onJudges).toHaveBeenCalledWith('openai-sol');
});
