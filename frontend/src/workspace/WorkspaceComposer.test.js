import React from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import WorkspaceComposer from './WorkspaceComposer';

const models = [
  { key: 'openai-sol', label: 'OpenAI GPT-6.1 Sol', provider: 'openai', available: true },
  { key: 'deepseek-flash', label: 'DeepSeek V4.1 Flash', provider: 'deepseek', available: true },
  { key: 'subq-savant', label: 'SubQ Savant 1.4', provider: 'subq', available: false }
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
