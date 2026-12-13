import React from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import ComparisonView from './ComparisonView';

jest.mock('./AgentProgress', () => () => null);
jest.mock('./documentMarkdown', () => ({
  renderDocumentMarkdown: text => text
}));

const models = [
  {key: 'openai-sol', label: 'OpenAI GPT-6.1 Sol'},
  {key: 'deepseek-flash', label: 'DeepSeek V4.1 Flash'}
];

const snapshots = {
  'openai-sol': {key: 'openai-sol', label: 'OpenAI GPT-6.1 Sol', provider: 'openai', model: 'gpt-6.1-sol', effort: 'high'},
  'deepseek-flash': {key: 'deepseek-flash', label: 'DeepSeek V4.1 Flash', provider: 'deepseek', model: 'deepseek-v4.1-flash', effort: 'high'}
};

function generator(overrides = {}) {
  return {
    run_id: 'wf_gen_a', model: snapshots['openai-sol'], status: 'completed', ready: true, successful: true,
    info: {status: 'Finished'}, value: {response: 'OpenAI summary.', output_files: []},
    ...overrides
  };
}

function judge(overrides = {}) {
  return {
    run_id: 'wf_judge', model: {key: 'deepseek-flash', label: 'DeepSeek V4.1 Flash'},
    status: 'completed', ready: true, successful: true, partial: false,
    calls: [], results: [], error: null, order_disagreement: [], response_output_disagreement: false,
    ...overrides
  };
}

function run(overrides = {}) {
  return {
    run_id: 'wf_compare', comparison: true, status: 'running', phase: 'judging', ready: false,
    generators_completed: true,
    generators: [generator(), generator({run_id: 'wf_gen_b', model: snapshots['deepseek-flash'], value: {response: 'DeepSeek summary.', output_files: []}})],
    judges: [],
    ...overrides
  };
}

function renderView(overrides = {}) {
  const props = {
    run: run(),
    models,
    controlBusy: false,
    onStop: jest.fn(),
    onGeneratorAction: jest.fn(),
    onJudgeRetry: jest.fn(),
    ...overrides
  };
  const view = render(<ComparisonView {...props} />);
  return {...props, container: view.container};
}

test('retries a failed generator and judge through their handlers', () => {
  const props = renderView({
    run: run({
      generators: [generator({status: 'failed', ready: false, successful: false, value: null})],
      judges: [judge({status: 'failed', ready: false, successful: false, error: 'Judge call failed.'})]
    })
  });
  fireEvent.click(screen.getByRole('button', {name: 'Retry OpenAI GPT-6.1 Sol'}));
  expect(props.onGeneratorAction).toHaveBeenCalledWith('wf_gen_a', 'retry');
  expect(screen.getByText('Judge call failed.')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', {name: 'Retry judge'}));
  expect(props.onJudgeRetry).toHaveBeenCalledWith('wf_judge');
});

test('shows a scope fallback verdict and disagreement flags', () => {
  renderView({
    run: run({judges: [judge({
      calls: [{scope: 'response', state: 'ready', mapping: {A: 'wf_gen_a', B: 'wf_gen_b'},
        result: {choice: 'tie', difference_tier: 'identical', explanation: 'Same substance.', remaining_issues: []}}],
      order_disagreement: ['combined'],
      response_output_disagreement: true
    })]})
  });
  expect(screen.getByText(/Tie/)).toBeInTheDocument();
  expect(screen.getByText(/response scope/)).toBeInTheDocument();
  expect(screen.getByText(/Same substance\./)).toBeInTheDocument();
  expect(screen.getByText(/Order disagreement: combined/)).toBeInTheDocument();
  expect(screen.getByText(/Response and output scopes disagree/)).toBeInTheDocument();
});

test('labels the preferred result through the judge call mapping', () => {
  const {container} = renderView({
    run: run({judges: [judge({
      calls: [{scope: 'combined', state: 'ready', mapping: {A: 'wf_gen_b', B: 'wf_gen_a'},
        result: {choice: 'A', difference_tier: 'moderately_different', explanation: 'B is clearer.',
          remaining_issues: []}}]
    })]})
  });
  expect(container.querySelector('.comparison-verdict strong')).toHaveTextContent('DeepSeek V4.1 Flash');
  expect(screen.getByText(/moderately different/)).toBeInTheDocument();
});

test('renders completed generator results only when the generator completed', () => {
  renderView({
    run: run({
      generators: [
        generator({value: {response: 'OpenAI summary.', output_files: []}}),
        generator({run_id: 'wf_gen_b', model: 'deepseek-flash', status: 'running', ready: false,
          successful: false, value: null})
      ]
    })
  });
  expect(screen.getByText('OpenAI GPT-6.1 Sol result')).toBeInTheDocument();
  expect(screen.getByText('OpenAI summary.')).toBeInTheDocument();
  expect(screen.queryByText('DeepSeek V4.1 Flash result')).not.toBeInTheDocument();
});
