import React from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import WorkspaceComposer from './WorkspaceComposer';

const models = [
  { key: 'openai-sol', label: 'OpenAI GPT-6.1 Sol', provider: 'openai', available: true },
  { key: 'deepseek-flash', label: 'DeepSeek V4.1 Flash', provider: 'deepseek', available: true },
  { key: 'subq-savant', label: 'SubQ Savant 1.4', provider: 'subq', available: false }
];

const judgeModels = [
  { key: 'openai-sol', label: 'OpenAI GPT-6.1 Sol', provider: 'openai', available: true },
  { key: 'deepseek-flash', label: 'DeepSeek V4.1 Flash', provider: 'deepseek', available: true },
  { key: 'subq-savant', label: 'SubQ Savant 1.4', provider: 'subq', available: false }
];

const externalGenerators = [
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
    compare: false,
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
  expect(screen.getByRole('button', { name: 'Model: OpenAI GPT-6.1 Sol' })).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Model: OpenAI GPT-6.1 Sol' }));
  const list = screen.getByRole('listbox', { name: 'Choose model' });
  expect(list).toBeInTheDocument();
  expect(screen.getByRole('option', { name: /OpenAI GPT-6.1 Sol/ })).toHaveAttribute('aria-selected', 'true');
  expect(screen.getByRole('option', { name: /DeepSeek V4.1 Flash/ })).toBeEnabled();
  expect(screen.getByRole('option', { name: /SubQ Savant 1.4/ })).toBeDisabled();
});

test('chooses another model and closes the menu', () => {
  const props = renderComposer();
  fireEvent.click(screen.getByRole('button', { name: 'Model: OpenAI GPT-6.1 Sol' }));
  fireEvent.click(screen.getByRole('option', { name: /DeepSeek V4.1 Flash/ }));
  expect(props.onModel).toHaveBeenCalledWith('deepseek-flash');
  expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
});

test('closes the menu on Escape', () => {
  renderComposer();
  fireEvent.click(screen.getByRole('button', { name: 'Model: OpenAI GPT-6.1 Sol' }));
  fireEvent.keyDown(document, { key: 'Escape' });
  expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
});

test('model selection is disabled while a request is active', () => {
  renderComposer({ active: true });
  expect(screen.getByRole('button', { name: 'Model: OpenAI GPT-6.1 Sol' })).toBeDisabled();
});

test('offers comparison as an extra menu entry', () => {
  const props = renderComposer();
  fireEvent.click(screen.getByRole('button', { name: 'Model: OpenAI GPT-6.1 Sol' }));
  fireEvent.click(screen.getByRole('option', { name: /Compare two models/ }));
  expect(props.onCompare).toHaveBeenCalled();
});

test('starts comparison with two empty model slots and no selected judges', () => {
  renderComposer({ compare: true });
  expect(screen.getByRole('button', { name: 'Model: Compare models' })).toBeInTheDocument();
  expect(screen.getAllByRole('button', { name: 'Model: Select model' })).toHaveLength(2);
  expect(screen.getByText('Choose two models to compare.')).toBeInTheDocument();
  expect(screen.getByText('Choose at least one judge.')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Send', exact: true })).toBeDisabled();
  expect(screen.getByRole('checkbox', { name: /SubQ Savant 1.4/ })).toBeDisabled();
  expect(screen.queryByRole('checkbox', { name: /SubQ Snap/ })).not.toBeInTheDocument();
});

test('rejects identical comparison models', () => {
  renderComposer({
    compare: true,
    generatorA: 'openai-sol',
    generatorB: 'openai-sol'
  });
  expect(screen.getByRole('alert')).toHaveTextContent('Choose two different models.');
  expect(screen.getByRole('button', { name: 'Send', exact: true })).toBeDisabled();
});

test('allows sending a comparison with two distinct models and one judge', () => {
  renderComposer({
    compare: true,
    generatorA: 'openai-sol',
    generatorB: 'deepseek-flash',
    judges: ['deepseek-flash']
  });
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Send', exact: true })).toBeEnabled();
});

test('offers ChatGPT (Web) only for Result B and allows multiple judges', () => {
  const props = renderComposer({
    compare: true,
    externalGenerators,
    generatorA: 'openai-sol',
    generatorB: 'chatgpt-web',
    judges: ['openai-sol', 'deepseek-flash']
  });
  expect(screen.getByRole('checkbox', { name: /OpenAI GPT-6.1 Sol/ })).toBeChecked();
  expect(screen.getByRole('checkbox', { name: /DeepSeek V4.1 Flash/ })).toBeChecked();
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Send', exact: true })).toBeEnabled();
  expect(screen.getByText(/ChatGPT \(Web\) runs in your dedicated Chrome window/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Model: OpenAI GPT-6.1 Sol' }));
  expect(screen.queryByRole('option', { name: /ChatGPT \(Web\)/ })).not.toBeInTheDocument();
  fireEvent.keyDown(document, { key: 'Escape' });
  fireEvent.click(screen.getByRole('button', { name: 'Model: ChatGPT (Web)' }));
  expect(screen.getByRole('option', { name: /ChatGPT \(Web\)/ })).toBeInTheDocument();
  fireEvent.click(screen.getByRole('option', { name: /ChatGPT \(Web\)/ }));
  expect(props.onGenerator).toHaveBeenCalledWith('b', 'chatgpt-web');
  fireEvent.click(screen.getByRole('checkbox', { name: /OpenAI GPT-6.1 Sol/ }));
  expect(props.onJudges).toHaveBeenCalledWith('openai-sol');
});

test('comparison mode can be entered with one internal plus one external generator', () => {
  renderComposer({
    models: [models[0]],
    externalGenerators
  });
  fireEvent.click(screen.getByRole('button', { name: 'Model: OpenAI GPT-6.1 Sol' }));
  expect(screen.getByRole('option', { name: /Compare two models/ })).toBeEnabled();
});

test('rejects ChatGPT (Web) in Result A and requires at least one judge', () => {
  renderComposer({
    compare: true,
    externalGenerators,
    generatorA: 'chatgpt-web',
    generatorB: 'openai-sol',
    judges: []
  });
  expect(screen.getByRole('alert')).toHaveTextContent('Choose ChatGPT (Web) as Result B alongside one of our models as Result A.');
  expect(screen.getByText('Choose at least one judge.')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Send', exact: true })).toBeDisabled();
});

test('reports result model and judge choices to the workspace', () => {
  const props = renderComposer({ compare: true });
  fireEvent.click(screen.getAllByRole('button', { name: 'Model: Select model' })[0]);
  fireEvent.click(screen.getByRole('option', { name: /DeepSeek V4.1 Flash/ }));
  expect(props.onGenerator).toHaveBeenCalledWith('a', 'deepseek-flash');
  fireEvent.click(screen.getByRole('checkbox', { name: /OpenAI GPT-6.1 Sol/ }));
  expect(props.onJudges).toHaveBeenCalledWith('openai-sol');
});
