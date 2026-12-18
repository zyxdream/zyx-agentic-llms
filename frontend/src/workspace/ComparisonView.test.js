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
  return {...props, container: view.container, unmount: view.unmount};
}

test('shows why a draft was withheld and keeps the other result available', () => {
  const ordinary = run();
  const withheld = generator({status: 'failed', ready: true, successful: false, value: {
    error_code: 'draft_withheld', error_message: 'The requested signed order is missing.',
    response: 'Provide the signed order so I can prepare the draft.'
  }});
  renderView({run: run({status: 'failed', ready: true, generators_completed: false,
    generators: [withheld, ordinary.generators[1]]})});

  expect(screen.getByText('Draft withheld')).toBeTruthy();
  expect(screen.getByRole('alert').textContent).toContain('The requested signed order is missing.');
  expect(screen.getByText('Provide the signed order so I can prepare the draft.')).toBeTruthy();
  expect(screen.queryByRole('button', {name: /Retry OpenAI/})).toBeNull();
  expect(screen.getByText('DeepSeek summary.')).toBeTruthy();
});

test('offers the saved citation audit separately from the candidate reply', () => {
  renderView({run: run({generators: [generator({value: {response: 'Short deliverable summary.',
    citation_review: {
      presentation: 'details', review_scope_ids: ['scope'],
      review_items: [{review_item_id: 'cite', citation: '123 U.S. 456', source_location: {filename: 'Motion.pdf', page: 3}}],
      results: [{review_item_id: 'cite', status: 'unresolved', finding: 'Opinion could not be read.'}]
    }
  }})]})});
  const result = screen.getByText('Short deliverable summary.').closest('details');
  const audit = screen.getByText('Citation audit · 1 item').closest('details');
  expect(audit).not.toHaveAttribute('open');
  expect(result).not.toContainElement(screen.getByText('Opinion could not be read.'));
  expect(audit).toContainElement(screen.getByText('Motion.pdf, PDF p. 3'));
});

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

test.each([['capture', 'Retry download'], ['confirm', 'Verify ChatGPT submission']])(
  'reuses the ChatGPT retry endpoint for %s and hides retry without a saved target', (mode, label) => {
  const failed = generator({
    run_id: 'wf_chatgpt', model: {key: 'chatgpt-web', label: 'ChatGPT (Web)'},
    status: 'failed', retry_mode: mode, value: {capture_outcome: 'capture_failed'}
  });
  const props = renderView({run: run({status: 'failed', ready: true, generators_completed: false,
    generators: [generator(), failed]})});
  fireEvent.click(screen.getByRole('button', {name: label}));
  expect(props.onGeneratorAction).toHaveBeenCalledWith('wf_chatgpt', 'retry');
  expect(screen.getByText('OpenAI summary.')).toBeInTheDocument();
  expect(screen.queryByText('Judges')).not.toBeInTheDocument();

  props.unmount();
  renderView({run: run({status: 'failed', ready: true, generators_completed: false,
    generators: [generator(), {...failed, retry_mode: 'blocked'}]})});
  expect(screen.queryByRole('button', {name: /Retry/})).not.toBeInTheDocument();
  expect(screen.getByText(/cannot be retried safely/)).toBeInTheDocument();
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
  expect(screen.getByText(/moderately different/i)).toBeInTheDocument();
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

test('opens a completed generator Output in the right panel', () => {
  const open = jest.fn();
  renderView({
    onOpenOutput: open,
    run: run({
      generators: [generator({
        value: {response: 'OpenAI summary.',
          text: {format_version: 2, source_format: 'markdown', markdown: '# Draft body'},
          output_files: []}
      })]
    })
  });
  const button = screen.getByRole('button', {name: 'OpenAI GPT-6.1 Sol Output'});
  fireEvent.click(button);
  expect(open).toHaveBeenCalledWith(expect.objectContaining({run_id: 'wf_gen_a'}));
  expect(screen.queryByText('# Draft body')).not.toBeInTheDocument();
});

test('requires a final Output choice and marks the selected result', () => {
  const select = jest.fn(), discard = jest.fn();
  const props = renderView({
    onSelect: select, onDiscard: discard,
    run: run({status: 'completed', ready: true})
  });
  expect(screen.getByText('This comparison is unfinished until you choose one result.')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', {name: 'Use this Output'}));
  expect(select).toHaveBeenCalledWith('wf_gen_a');
  fireEvent.click(screen.getByRole('button', {name: 'Discard comparison'}));
  expect(discard).toHaveBeenCalled();
  expect(props.onSelect).toBe(select);
});

test('shows an immutable final Output after selection', () => {
  renderView({
    run: run({
      status: 'completed', ready: true,
      selection: {kind: 'adopted', generator_run_id: 'wf_gen_b'}
    })
  });
  expect(screen.getByText('Final Output: DeepSeek V4.1 Flash')).toBeInTheDocument();
  expect(screen.getByText('Final Output chosen')).toBeInTheDocument();
  expect(screen.queryByRole('button', {name: 'Use this Output'})).not.toBeInTheDocument();
});

test('shows a discarded comparison without changing Output', () => {
  renderView({
    run: run({status: 'completed', ready: true, selection: {kind: 'discarded'}})
  });
  expect(screen.getByText('Comparison discarded. Output is unchanged.')).toBeInTheDocument();
  expect(screen.queryByRole('button', {name: 'Discard comparison'})).not.toBeInTheDocument();
});

test('shows every judge call with its own verdict, tokens and failure', () => {
  renderView({
    run: run({judges: [judge({
      partial: true,
      calls: [
        {call_id: 'call-a', scope: 'combined', reverse: false, state: 'ready',
          mapping: {A: 'wf_gen_a', B: 'wf_gen_b'}, tokens: 4000, budget: 10000,
          result: {choice: 'A', difference_tier: 'very_similar', explanation: 'A is closer.',
            remaining_issues: []}},
        {call_id: 'call-b', scope: 'output', reverse: true, state: 'failed',
          mapping: {A: 'wf_gen_b', B: 'wf_gen_a'}, tokens: 9000, budget: 10000,
          result: null, error: 'Input token budget exceeded.', failure_type: 'input_token_limit'}
      ]
    })]})
  });
  expect(screen.getByText('Combined')).toBeInTheDocument();
  expect(screen.getByText('Output (reversed)')).toBeInTheDocument();
  expect(screen.getByText('4,000 / 10,000 input tokens')).toBeInTheDocument();
  expect(screen.getByText('Input token budget exceeded. (input token limit)')).toBeInTheDocument();
  expect(screen.getByText(/A is closer\./)).toBeInTheDocument();
});

test('pairs each disagreeing preference with its difference and keeps both full judge responses', () => {
  const {container} = renderView({run: run({status: 'completed', ready: true,
    judges: [judge({order_disagreement: ['combined'], calls: [
      {call_id: 'combined-original', scope: 'combined', reverse: false, state: 'ready',
        mapping: {A: 'wf_gen_a', B: 'wf_gen_b'}, result: {choice: 'B', difference_tier: 'very_similar',
          explanation: 'Original full explanation favors DeepSeek.', remaining_issues: ['Original source gap.']}},
      {call_id: 'combined-reversed', scope: 'combined', reverse: true, state: 'ready',
        mapping: {A: 'wf_gen_b', B: 'wf_gen_a'}, result: {choice: 'B', difference_tier: 'moderately_different',
          explanation: 'Reversed full explanation favors GPT.', remaining_issues: ['Reversed source gap.']}}
    ]})]})});
  const rows = container.querySelectorAll('.comparison-disagreement tbody tr');
  expect(rows).toHaveLength(2);
  expect(rows[0]).toHaveTextContent('Original order');
  expect(rows[0]).toHaveTextContent('DeepSeek V4.1 Flash');
  expect(rows[0]).toHaveTextContent('Very similar');
  expect(rows[1]).toHaveTextContent('Reversed order');
  expect(rows[1]).toHaveTextContent('OpenAI GPT-6.1 Sol');
  expect(rows[1]).toHaveTextContent('Moderately different');
  const calls = container.querySelectorAll('.comparison-verdict');
  expect(calls[0]).toHaveTextContent('Original order · Degree of difference: Very similar');
  expect(calls[1]).toHaveTextContent('Reversed order · Degree of difference: Moderately different');
  expect(screen.getByText('Original full explanation favors DeepSeek.')).toBeVisible();
  expect(screen.getByText('Reversed full explanation favors GPT.')).toBeVisible();
  expect(screen.getByText('Original source gap.')).toBeVisible();
  expect(screen.getByText('Reversed source gap.')).toBeVisible();
  expect(screen.getByText(/not a confidence score/)).toBeVisible();
});

test('shows different degrees when the same model is preferred in both orders', () => {
  const {container} = renderView({run: run({judges: [judge({order_disagreement: ['output'], calls: [
    {scope: 'output', state: 'ready', mapping: {A: 'wf_gen_a', B: 'wf_gen_b'},
      result: {choice: 'A', difference_tier: 'very_similar'}},
    {scope: 'output', reverse: true, state: 'ready', mapping: {A: 'wf_gen_b', B: 'wf_gen_a'},
      result: {choice: 'B', difference_tier: 'moderately_different'}}
  ]})]})});
  const rows = container.querySelectorAll('.comparison-disagreement tbody tr');
  expect(rows).toHaveLength(2);
  expect(rows[0]).toHaveTextContent('OpenAI GPT-6.1 Sol');
  expect(rows[1]).toHaveTextContent('OpenAI GPT-6.1 Sol');
  expect(rows[0]).toHaveTextContent('Very similar');
  expect(rows[1]).toHaveTextContent('Moderately different');
});

const chatgptSnapshot = {key: 'chatgpt-web', label: 'ChatGPT (Web)', provider: 'chatgpt-web', model: 'chatgpt-web', effort: null};

function externalRun(overrides = {}) {
  const chatgpt = generator({
    run_id: 'wf_gen_chatgpt', model: chatgptSnapshot,
    value: {response: 'ChatGPT response.', text: {format_version: 2, source_format: 'markdown', markdown: '# ChatGPT Canvas'},
      generated_files: [{file_id: 'external-file-1', filename: 'report.md', file_size: 12, sha256: 'abc'}]}
  });
  return run({
    run_id: 'wf_gpt_compare', generators: [generator(), chatgpt],
    status: 'completed', ready: true, generators_completed: true,
    ...overrides
  });
}

test('external comparisons require discard instead of manual Output adoption after auto-adoption failure', () => {
  const discard = jest.fn(), select = jest.fn();
  renderView({
    onDiscard: discard, onSelect: select,
    run: externalRun({status: 'failed', selection: null, error: 'Output changed while the comparison was running.'})
  });
  expect(screen.getByRole('heading', {name: 'Automatic Output adoption failed'})).toBeInTheDocument();
  expect(screen.getByRole('alert')).toHaveTextContent('Output changed while the comparison was running.');
  expect(screen.queryByRole('button', {name: 'Use this Output'})).not.toBeInTheDocument();
  expect(screen.queryByRole('radio')).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', {name: 'Discard comparison'}));
  expect(discard).toHaveBeenCalled();
  expect(select).not.toHaveBeenCalled();
});

test('external comparisons show automatic adoption and advisory ChatGPT deliverables', () => {
  const open = jest.fn();
  renderView({
    onOpenOutput: open,
    run: externalRun({
      selection: {kind: 'adopted', generator_run_id: 'wf_gen_a', automatic: true}
    })
  });
  expect(screen.getByText('Final Output: OpenAI GPT-6.1 Sol')).toBeInTheDocument();
  expect(screen.getByText(/Result A was adopted automatically\. ChatGPT \(Web\) results remain advisory/)).toBeInTheDocument();
  expect(screen.getByText('Final Output adopted automatically')).toBeInTheDocument();
  expect(screen.queryByText('Final Output chosen')).not.toBeInTheDocument();
  expect(screen.queryByRole('button', {name: 'Use this Output'})).not.toBeInTheDocument();
  expect(screen.queryByText('Choose the final Output')).not.toBeInTheDocument();
  expect(screen.getByText('ChatGPT response.')).toBeInTheDocument();
  expect(screen.getByRole('button', {name: 'Download report.md'})).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', {name: 'ChatGPT (Web) Output'}));
  expect(open).toHaveBeenCalledWith(expect.objectContaining({run_id: 'wf_gen_chatgpt'}));
});

test('renders consistent and misaligned findings with reversed candidate labels', () => {
  renderView({
    run: run({judges: [judge({calls: [{
      call_id: 'combined-original', scope: 'combined', reverse: true, state: 'ready',
      mapping: {A: 'wf_gen_b', B: 'wf_gen_a'}, result: {
        choice: 'A', difference_tier: 'moderately_different',
        explanation: 'Candidate A is more specific.',
        consistent_findings: ['Candidate B agrees on the filing deadline.'],
        inconsistent_or_misaligned: ['Candidate A cites an external case; Candidate B does not.'],
        remaining_issues: ['Candidate B needs a source check.']
      }
    }]})]})
  });
  expect(screen.getByText('Consistent findings')).toBeInTheDocument();
  expect(screen.getByText('OpenAI GPT-6.1 Sol agrees on the filing deadline.')).toBeVisible();
  expect(screen.getByText('Inconsistent or misaligned')).toBeInTheDocument();
  expect(screen.getByText('DeepSeek V4.1 Flash cites an external case; OpenAI GPT-6.1 Sol does not.')).toBeVisible();
  expect(screen.getByText('Remaining issues')).toBeInTheDocument();
  expect(screen.getByText('OpenAI GPT-6.1 Sol needs a source check.')).toBeVisible();
  expect(screen.getByText('DeepSeek V4.1 Flash is more specific.')).toBeVisible();
  expect(screen.getByText('Candidate A: DeepSeek V4.1 Flash · Candidate B: OpenAI GPT-6.1 Sol')).toBeVisible();
});

test('surfaces response-only fallback omissions and all judge errors', () => {
  const fallback = {
    used: true, compared_scope: 'response', reason: 'combined_deliverable_exceeds_judge_limit',
    message: 'The complete deliverable package was too large for the judge context window. Only the final responses from both models were compared.',
    omitted: [
      {label: 'A', generator_run_id: 'wf_gen_a', output_omitted: true, output_title: 'Chosen', generated_files_omitted: []},
      {label: 'B', generator_run_id: 'wf_gen_chatgpt', output_omitted: true, output_title: 'ChatGPT Canvas',
        generated_files_omitted: ['report.md']}
    ]
  };
  renderView({
    run: externalRun({
      selection: {kind: 'adopted', generator_run_id: 'wf_gen_a', automatic: true},
      judges: [
        judge({
          fallback, compared_scope: 'response',
          calls: [
            {call_id: 'combined-original', scope: 'combined', state: 'superseded',
              mapping: {A: 'wf_gen_a', B: 'wf_gen_chatgpt'},
              error: 'The complete deliverable package was too large for the judge context window.'},
            {call_id: 'response-original', scope: 'response', state: 'ready', mapping: {A: 'wf_gen_a', B: 'wf_gen_chatgpt'},
              fallback, tokens: 50, budget: 100,
              result: {choice: 'A', difference_tier: 'very_similar', explanation: 'Responses compared.', remaining_issues: []}}
          ]
        }),
        judge({
          run_id: 'wf_judge_failed', model: {key: 'deepseek-flash', label: 'DeepSeek V4.1 Flash'}, status: 'failed',
          error: 'Some judge comparisons failed. Retry resumes only failed work.',
          calls: [{call_id: 'response-original', scope: 'response', state: 'failed',
            mapping: {A: 'wf_gen_a', B: 'wf_gen_chatgpt'}, error: 'This comparison exceeds the judge input limit.',
            failure_type: 'context_budget_exceeded'}]
        })
      ]
    })
  });
  expect(screen.getByText(/Only the final responses from both models were compared/)).toBeInTheDocument();
  expect(screen.getByText(/Omitted: OpenAI GPT-6.1 Sol — Output “Chosen” · ChatGPT \(Web\) — Output “ChatGPT Canvas”; files: report\.md/)).toBeInTheDocument();
  expect(screen.getByText('Superseded')).toBeInTheDocument();
  expect(screen.getAllByText(/final responses only/i)).not.toHaveLength(0);
  expect(screen.getByText(/Some judge comparisons failed/)).toBeInTheDocument();
  expect(screen.getByText(/This comparison exceeds the judge input limit/)).toBeInTheDocument();
  expect(screen.getAllByRole('button', {name: 'Retry judge'})).toHaveLength(1);
});

test('identifies a judge rerun while preserving the earlier verdict', () => {
  renderView({run: run({judges: [
    judge({calls: [{scope: 'combined', state: 'ready', mapping: {A: 'wf_gen_a', B: 'wf_gen_b'},
      result: {choice: 'B', difference_tier: 'significantly_different', explanation: 'Earlier saved verdict.'}}]}),
    judge({run_id: 'wf_judge_rerun', rerun_of: 'wf_judge', calls: [{scope: 'combined', state: 'ready',
      mapping: {A: 'wf_gen_a', B: 'wf_gen_b'},
      result: {choice: 'A', difference_tier: 'moderately_different', explanation: 'New saved verdict.'}}]})
  ]})});
  expect(screen.getByText('Earlier saved verdict.')).toBeVisible();
  expect(screen.getByText('New saved verdict.')).toBeVisible();
  expect(screen.getByText(/Judge rerun using the same saved generator results/)).toBeVisible();
});
