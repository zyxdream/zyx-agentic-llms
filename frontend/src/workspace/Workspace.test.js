import React from 'react';
import { act, render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import axios from 'axios';
import Workspace from './Workspace';
let mockPreparedDocuments = [];
jest.mock('axios', () => Object.assign(jest.fn(), {
  get: jest.fn(),
  post: jest.fn()
}));
jest.mock('../auth/useSetHeaders', () => ({
  ensureHeaders: jest.fn().mockResolvedValue()
}));
jest.mock('../upload/useDocumentPreparation', () => ({
  useDocumentPreparation: () => ({
    documents: mockPreparedDocuments,
    excludedIds: new Set(),
    blocked: false,
    transferring: 0,
    clearExclusions: jest.fn(),
    refresh: async () => ({
      documents: mockPreparedDocuments
    })
  })
}));
jest.mock('./AgentProgress', () => () => null);
jest.mock('./documentMarkdown', () => ({
  renderDocumentMarkdown: text => text
}));
const state = {
  id: 'chat',
  name: 'Review',
  document_id: 'authored',
  document_version: 1,
  document: {
    title: 'Notes',
    format_version: 2,
    source_format: 'markdown',
    markdown: '# Original'
  },
  history: [],
  active_run: null
};
const catalog = [
  {key: 'openai-sol', label: 'OpenAI GPT-6.1 Sol', provider: 'openai', available: true},
  {key: 'deepseek-flash', label: 'DeepSeek V4.1 Flash', provider: 'deepseek', available: true},
  {key: 'subq-savant', label: 'SubQ Savant 1.4', provider: 'subq', available: false}
];
const judges = [...catalog];
const externalGenerators = [
  {key: 'chatgpt-web', label: 'ChatGPT (Web)', provider: 'chatgpt-web', model: 'chatgpt-web', available: true}
];
const chatgptSnapshot = {key: 'chatgpt-web', label: 'ChatGPT (Web)', provider: 'chatgpt-web', model: 'chatgpt-web', effort: null};
const snapshots = {
  'openai-sol': {key: 'openai-sol', label: 'OpenAI GPT-6.1 Sol', provider: 'openai', model: 'gpt-6.1-sol', effort: 'high'},
  'deepseek-flash': {key: 'deepseek-flash', label: 'DeepSeek V4.1 Flash', provider: 'deepseek', model: 'deepseek-v4.1-flash', effort: 'high'}
};
function comparison(overrides = {}) {
  return {
    run_id: 'wf_compare', comparison: true, status: 'running', phase: 'preparing',
    ready: false, successful: false, generators_completed: false,
    generators: [
      {run_id: 'wf_gen_a', model: snapshots['openai-sol'], status: 'running', ready: false, successful: false,
        info: {status: 'Drafting'}, value: null},
      {run_id: 'wf_gen_b', model: snapshots['deepseek-flash'], status: 'running', ready: false, successful: false,
        info: {status: 'Drafting'}, value: null}
    ],
    judges: [],
    ...overrides
  };
}
beforeEach(() => {
  jest.clearAllMocks();
  window.history.replaceState({}, '', '/');
  localStorage.clear();
  sessionStorage.clear();
  mockPreparedDocuments = [];
  axios.mockImplementation(async ({
    url,
    method,
    data
  }) => {
    if (url.endsWith('/projects')) return {
      data: {
        projects: [{
          id: 1,
          name: 'Research'
        }]
      }
    };
    if (url.endsWith('/projects/1/conversations')) return {
      data: {
        conversations: [{
          id: 'chat',
          name: 'Review'
        }]
      }
    };
    if (url.endsWith('/conversations/chat')) return {
      data: state
    };
    throw new Error(`Unexpected ${method} ${url}`);
  });
});
test('shows a saved citation audit outside the conversation reply body', async () => {
  const request = axios.getMockImplementation();
  axios.mockImplementation(options => options.url.endsWith('/conversations/chat')
    ? Promise.resolve({data: {...state, history: [{
      id: 'turn', query: 'Check the opinion.', response: 'I saved the findings.', status: 'completed',
      metadata: {citation_review: {
        presentation: 'details', review_scope_ids: ['scope'],
        review_items: [{review_item_id: 'cite', citation: '123 U.S. 456'}],
        results: [{review_item_id: 'cite', status: 'assessed', finding: 'The opinion supports the point.'}]
      }}
    }]}})
    : request(options));
  render(<Workspace />);
  const reply = await screen.findByText('I saved the findings.');
  const audit = screen.getByText('Citation audit · 1 item').closest('details');
  expect(audit).not.toHaveAttribute('open');
  expect(reply).not.toContainElement(screen.getByText('The opinion supports the point.'));
  expect(audit).toContainElement(screen.getByText('123 U.S. 456'));
});

test('restores a conversation and preserves unsaved edits after a version conflict', async () => {
  render(<Workspace />);
  await screen.findByRole('heading', {
    name: 'Review'
  });
  await waitFor(() => expect(screen.getByRole('button', {name:'Output',exact:true})).toBeEnabled());
  fireEvent.click(screen.getByRole('button', {name:'Output',exact:true}));
  fireEvent.click(screen.getByText('Edit Markdown'));
  const editor = screen.getByLabelText('Output Markdown');
  fireEvent.change(editor, {
    target: {
      value: '# My unsaved edits'
    }
  });
  axios.mockImplementationOnce(async () => {
    throw {
      response: {
        data: {
          msg: 'The document changed elsewhere. Your edits have been kept.'
        }
      }
    };
  });
  fireEvent.click(screen.getByText('Save output'));
  await screen.findByRole('alert');
  expect(editor.value).toBe('# My unsaved edits');
  const call = axios.mock.calls.at(-1)[0];
  expect(call.url).toContain('/documents/authored');
  expect(call.data.expected_version).toBe(1);
});
test('restores a saved clarification and sends the answer to that run', async () => {
  axios.mockImplementation(async ({
    url
  }) => {
    if (url.endsWith('/projects')) return {
      data: {
        projects: [{
          id: 1,
          name: 'Research'
        }]
      }
    };
    if (url.endsWith('/projects/1/conversations')) return {
      data: {
        conversations: [{
          id: 'chat',
          name: 'Review'
        }]
      }
    };
    if (url.endsWith('/conversations/chat')) return {
      data: {
        ...state,
        active_run: {
          run_id: 'wf_question',
          status: 'awaiting_user_confirmation',
          info: {
            status: 'Waiting'
          },
          value: {
            confirmation: {
              kind: 'agent_question',
              message: 'Which period?',
              options: []
            }
          }
        }
      }
    };
    if (url.endsWith('/runs/wf_question/confirm')) return {
      data: {
        run_id: 'wf_question'
      }
    };
    throw new Error(url);
  });
  render(<Workspace />);
  await screen.findByText('Which period?');
  fireEvent.change(screen.getByLabelText('Your answer'), {
    target: {
      value: 'Last quarter'
    }
  });
  fireEvent.click(screen.getByText('Continue'));
  await waitFor(() => expect(axios).toHaveBeenCalledWith(expect.objectContaining({
    method: 'post',
    url: expect.stringContaining('runs/wf_question/confirm'),
    data: {
      decision: {
        answer: 'Last quarter'
      }
    }
  })));
});
test('reuses a submission identity when the HTTP response is lost', async () => {
  let sent = 0;
  const normal = axios.getMockImplementation();
  axios.mockImplementation(async request => {
    if (request.url.endsWith('/runs')) {
      sent++;
      if (sent === 1) throw new Error('Connection lost');
      return {
        data: {
          run_id: request.data.run_id,
          status: 'running',
          info: {
            status: 'Working'
          }
        }
      };
    }
    return normal(request);
  });
  Object.defineProperty(window, 'crypto', {
    configurable: true,
    value: {randomUUID: jest.fn().mockReturnValueOnce('first-id').mockReturnValueOnce('second-id')}
  });
  render(<Workspace />);
  await screen.findByRole('heading', {
    name: 'Review'
  });
  fireEvent.change(await screen.findByLabelText('Message'), {
    target: {
      value: 'Draft a summary'
    }
  });
  fireEvent.click(screen.getByRole('button',{name:'Send',exact:true}));
  await screen.findByRole('alert');
  fireEvent.click(screen.getByRole('button',{name:'Send',exact:true}));
  await waitFor(() => expect(sent).toBe(2));
  const calls = axios.mock.calls.map(c => c[0]).filter(c => c.url.endsWith('/runs'));
  expect(calls[0].data.run_id).toBe(calls[1].data.run_id);
  for (const call of calls) {
    for (const key of ['assistant_mode','model','selected_model']) expect(call.data).not.toHaveProperty(key);
  }
});

test('empty conversations show only the short welcome and generic Message input', async () => {
  render(<Workspace/>);
  const input=await screen.findByRole('textbox',{name:'Message',exact:true});
  expect(input).toHaveAttribute('placeholder','Message Workspace…');
  expect(screen.getByRole('heading',{name:'What’s next?',exact:true})).toBeVisible();
  expect(document.querySelector('.conversation-welcome')).toHaveTextContent(/^What’s next\?$/);
  expect(screen.queryByRole('combobox',{name:'Reasoning mode'})).toBeNull();
  expect(screen.queryByText('Fast',{exact:true})).toBeNull();
  expect(screen.queryByText('Deep',{exact:true})).toBeNull();
});

test('renders live step activity and reuses the last progress revision', async () => {
  jest.useFakeTimers();
  try {
    const running = {
      run_id: 'wf_live', status: 'running', revision: '0123456789abcdef',
      info: { status: 'Analyzing material', agent: { current: {
        step_id: 's1', operation: 'analyze_material', state: 'running', elapsed_seconds: 37,
        preview: { purpose: 'Compare indemnification caps', targets: ['MSA.pdf'], target_count: 2 },
        live: { kind: 'reasoning', text: 'checking clause 4' } } } }
    };
    const cheap = { run_id: 'wf_live', status: 'running', phase: 'agent',
      revision: '0123456789abcdef', unchanged: true };
    axios.mockImplementation(async ({url}) => {
      if (url.endsWith('/projects')) return {data:{projects:[{id:1,name:'Research'}]}};
      if (url.endsWith('/projects/1/conversations')) return {data:{conversations:[{id:'chat',name:'Review'}]}};
      if (url.endsWith('/conversations/chat')) return {data:{...state, active_run: running}};
      if (url.includes('/runs/wf_live')) return {data: url.includes('?revision=') ? cheap : running};
      throw new Error(url);
    });
    render(<Workspace />);
    await act(async () => { await Promise.resolve(); });
    await act(async () => { jest.advanceTimersByTime(1200); });
    await act(async () => { await Promise.resolve(); });
    expect(screen.getByText(/Compare indemnification caps/)).toBeTruthy();
    expect(screen.getByText(/checking clause 4/)).toBeTruthy();
    expect(screen.getByText(/37s/)).toBeTruthy();
    await act(async () => { jest.advanceTimersByTime(3200); });
    await act(async () => { await Promise.resolve(); });
    const polling = axios.mock.calls.map(call => call[0].url)
      .filter(url => url.includes('/runs/wf_live'));
    expect(polling.some(url => url.includes('?revision=0123456789abcdef'))).toBe(true);
  } finally {
    jest.useRealTimers();
  }
});


test('sends the selected model with the prompt', async () => {
  const normal = axios.getMockImplementation();
  axios.mockImplementation(async request => {
    if (request.url.endsWith('/models')) return {
      data: {
        default: 'openai-sol',
        models: [
          {key:'openai-sol',label:'OpenAI GPT-6.1 Sol',provider:'openai',available:true},
          {key:'deepseek-flash',label:'DeepSeek V4.1 Flash',provider:'deepseek',available:true},
          {key:'subq-savant',label:'SubQ Savant 1.4',provider:'subq',available:true}
        ]
      }
    };
    if (request.url.endsWith('/runs')) return {
      data: {run_id: request.data.run_id, status: 'running', info: {status: 'Working'}}
    };
    return normal(request);
  });
  render(<Workspace />);
  await screen.findByRole('heading', {name: 'Review'});
  const current = await screen.findByRole('button', {name: 'Model: OpenAI GPT-6.1 Sol'});
  fireEvent.click(current);
  fireEvent.click(screen.getByRole('option', {name: /DeepSeek V4.1 Flash/}));
  expect(screen.getByRole('button', {name: 'Model: DeepSeek V4.1 Flash'})).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText('Message'), {target: {value: 'Draft a summary'}});
  fireEvent.click(screen.getByRole('button', {name: 'Send', exact: true}));
  await waitFor(() => expect(axios.mock.calls.map(call => call[0])
    .some(call => call.url.endsWith('/runs'))).toBe(true));
  const submitted = axios.mock.calls.map(call => call[0])
    .filter(call => call.url.endsWith('/runs')).at(-1);
  expect(submitted.data.model_selection).toBe('deepseek-flash');
  expect(sessionStorage.getItem('workspace.model')).toBe('deepseek-flash');
});


test('submits a comparison, renders both generators and stops through the comparison route', async () => {
  const normal = axios.getMockImplementation();
  let cancelled = false;
  const running = comparison();
  axios.mockImplementation(async request => {
    if (request.url.endsWith('/models')) return {data: {default: 'openai-sol', models: catalog, judge_models: judges}};
    if (request.url.endsWith('/comparisons')) return {data: running};
    if (request.url.endsWith('/comparisons/wf_compare/cancel')) {
      cancelled = true;
      return {data: {...running, status: 'cancelled', ready: true}};
    }
    if (request.url.endsWith('/comparisons/wf_compare')) {
      return {data: cancelled ? {...running, status: 'cancelled', ready: true} : running};
    }
    return normal(request);
  });
  render(<Workspace />);
  await screen.findByRole('heading', {name: 'Review'});
  fireEvent.click(await screen.findByRole('button', {name: 'Model: OpenAI GPT-6.1 Sol'}));
  fireEvent.click(screen.getByRole('option', {name: 'Compare models'}));
  fireEvent.click(screen.getAllByRole('button', {name: 'Model: Select model'})[0]);
  fireEvent.click(screen.getByRole('option', {name: /OpenAI GPT-6.1 Sol/}));
  fireEvent.click(screen.getByRole('button', {name: 'Model: Select model'}));
  fireEvent.click(screen.getByRole('option', {name: /DeepSeek V4.1 Flash/}));
  fireEvent.click(screen.getByRole('checkbox', {name: /DeepSeek V4.1 Flash/}));
  fireEvent.change(screen.getByLabelText('Message'), {target: {value: 'Draft a summary'}});
  fireEvent.click(screen.getByRole('button', {name: 'Send', exact: true}));
  await screen.findByText('Comparing models');
  const submitted = axios.mock.calls.map(call => call[0])
    .find(call => call.method === 'post' && call.url.endsWith('/comparisons'));
  expect(submitted.data.generator_models).toEqual(['openai-sol', 'deepseek-flash']);
  expect(submitted.data.judge_models).toEqual(['deepseek-flash']);
  expect(submitted.data).not.toHaveProperty('model_selection');
  expect(submitted.data.query).toBe('Draft a summary');
  expect(await screen.findAllByText('Running')).not.toHaveLength(0);
  expect(screen.getAllByText('OpenAI GPT-6.1 Sol').length).toBeGreaterThan(0);
  expect(screen.getAllByText('DeepSeek V4.1 Flash').length).toBeGreaterThan(0);
  fireEvent.click(screen.getByRole('button', {name: 'Stop comparison'}));
  await waitFor(() => expect(axios.mock.calls.map(call => call[0])
    .some(call => call.method === 'post' && call.url.endsWith('/comparisons/wf_compare/cancel'))).toBe(true));
  await screen.findByText(/Cancelled/);
});

test('switches comparison modes with a staged attachment and submits a product comparison', async () => {
  sessionStorage.setItem('workspace.model', 'deepseek-flash');
  mockPreparedDocuments = [{document_id: 'source-1', filename: 'source.pdf', scope: 'chat',
    status: 'ready', committed: false, generation: 1, artifact_id: 'prepared-1'}];
  const normal = axios.getMockImplementation();
  const running = comparison({generators: [
    comparison().generators[0],
    {run_id: 'wf_gen_chatgpt', model: chatgptSnapshot, status: 'running', ready: false, successful: false,
      info: {status: 'Running ChatGPT (Web)'}, value: null}
  ]});
  axios.mockImplementation(async request => {
    if (request.url.endsWith('/models')) return {data: {default: 'openai-sol', models: catalog, judge_models: judges,
      external_generators: externalGenerators}};
    if (request.url.endsWith('/comparisons')) return {data: running};
    if (request.url.endsWith('/comparisons/wf_compare')) return {data: running};
    return normal(request);
  });
  render(<Workspace />);
  await screen.findByRole('heading', {name: 'Review'});
  const prompt = 'Compare our draft with ChatGPT';
  fireEvent.change(await screen.findByRole('textbox', {name: 'Message'}), {target: {value: prompt}});
  fireEvent.click(await screen.findByRole('button', {name: 'Model: DeepSeek V4.1 Flash'}));
  fireEvent.click(screen.getByRole('option', {name: 'Compare products'}));
  const productPicker = screen.getByRole('region', {name: 'Compare products'});
  fireEvent.click(within(productPicker).getByRole('button', {name: 'Model: DeepSeek V4.1 Flash'}));
  fireEvent.click(screen.getByRole('option', {name: /OpenAI GPT-6.1 Sol/}));
  fireEvent.click(screen.getByRole('checkbox', {name: /OpenAI GPT-6.1 Sol/}));
  fireEvent.click(screen.getByRole('checkbox', {name: /DeepSeek V4.1 Flash/}));
  expect(screen.getByRole('button', {name: 'Send', exact: true})).toBeDisabled();
  fireEvent.click(screen.getByRole('button', {name: 'Product: Select product'}));
  fireEvent.click(screen.getByRole('option', {name: /ChatGPT \(Web\)/}));
  expect(screen.getByText(/ChatGPT \(Web\) selects GPT-6.2 Sol with Medium reasoning/)).toBeInTheDocument();

  fireEvent.click(screen.getByRole('button', {name: 'Model: Compare products'}));
  fireEvent.click(screen.getByRole('option', {name: 'Compare models'}));
  const modelPicker = screen.getByRole('region', {name: 'Compare models'});
  expect(within(modelPicker).getAllByRole('button', {name: 'Model: Select model'})).toHaveLength(2);
  fireEvent.click(within(modelPicker).getAllByRole('button', {name: 'Model: Select model'})[0]);
  fireEvent.click(screen.getByRole('option', {name: /DeepSeek V4.1 Flash/}));
  fireEvent.click(screen.getByRole('button', {name: 'Model: Compare models'}));
  fireEvent.click(screen.getByRole('option', {name: 'Compare products'}));
  expect(screen.getByLabelText('Message')).toHaveValue(prompt);
  expect(screen.getByRole('button', {name: /^source\.pdf/})).toBeVisible();
  expect(screen.getByRole('checkbox', {name: /DeepSeek V4.1 Flash/})).toBeChecked();
  expect(screen.getByRole('button', {name: 'Product: ChatGPT (Web)'})).toBeVisible();
  expect(screen.getByRole('button', {name: 'Model: OpenAI GPT-6.1 Sol'})).toBeVisible();
  fireEvent.click(screen.getByRole('button', {name: 'Send', exact: true}));
  await screen.findByRole('heading', {name: 'Comparing products'});
  const submitted = axios.mock.calls.map(call => call[0])
    .filter(call => call.method === 'post' && call.url.endsWith('/comparisons')).at(-1);
  expect(submitted.data.generator_models).toEqual(['openai-sol', 'chatgpt-web']);
  expect(submitted.data.judge_models).toEqual(['openai-sol', 'deepseek-flash']);
  expect(submitted.data.query).toBe(prompt);
  expect(submitted.data.promptAttachments).toEqual([{file_id: 'source-1', filename: 'source.pdf'}]);
  expect(sessionStorage.getItem('workspace.comparison.models.a')).toBe('deepseek-flash');
  expect(sessionStorage.getItem('workspace.comparison.products.b')).toBe('chatgpt-web');
});

test.each([
  ['openai-sol', 'Compare models', 'Model: OpenAI GPT-6.1 Sol'],
  ['chatgpt-web', 'Compare products', 'Product: ChatGPT (Web)'],
])('restores the legacy comparison with Result B %s into its own mode', async (legacyB, label, resultB) => {
  sessionStorage.setItem('workspace.mode', 'compare');
  sessionStorage.setItem('workspace.generatorA', 'deepseek-flash');
  sessionStorage.setItem('workspace.generatorB', legacyB);
  sessionStorage.setItem('workspace.judges', JSON.stringify(['openai-sol']));
  const normal = axios.getMockImplementation();
  axios.mockImplementation(async request => request.url.endsWith('/models')
    ? {data: {default: 'openai-sol', models: catalog, judge_models: judges, external_generators: externalGenerators}}
    : normal(request));
  render(<Workspace />);
  const picker = await screen.findByRole('region', {name: label});
  expect(await within(picker).findByRole('button', {name: resultB})).toBeVisible();
  expect(within(picker).getByRole('button', {name: 'Model: DeepSeek V4.1 Flash'})).toBeVisible();
  expect(within(picker).getByRole('checkbox', {name: 'OpenAI GPT-6.1 Sol'})).toBeChecked();
});

test('shows external auto-adoption, Canvas output and downloadable ChatGPT files', async () => {
  const normal = axios.getMockImplementation();
  const finished = comparison({
    run_id: 'wf_gpt', status: 'completed', phase: 'finalize', ready: true, successful: true,
    generators_completed: true, selection: {kind: 'adopted', generator_run_id: 'wf_gen_a', automatic: true},
    generators: [
      {run_id: 'wf_gen_a', model: snapshots['openai-sol'], status: 'completed', ready: true, successful: true,
        info: {status: 'Finished'}, value: {response: 'Our agent response.', text: {markdown: '# Our Output'}, output_files: []}},
      {run_id: 'wf_gen_chatgpt', model: chatgptSnapshot, status: 'completed', ready: true, successful: true,
        info: {status: 'Finished'}, value: {response: 'ChatGPT response.',
          text: {format_version: 2, source_format: 'markdown', title: 'Canvas', markdown: '# ChatGPT Canvas'},
          generated_files: [{file_id: 'external-file-1', filename: 'report.md', file_size: 12, sha256: 'abc'}]}}
    ],
    judges: []
  });
  axios.mockImplementation(async request => {
    if (request.url.endsWith('/models')) return {data: {default: 'openai-sol', models: catalog, judge_models: judges,
      external_generators: externalGenerators}};
    if (request.url.endsWith('/conversations/chat')) return {data: {...state, active_run: finished}};
    return normal(request);
  });
  render(<Workspace />);
  expect(await screen.findByText('Final Output: OpenAI GPT-6.1 Sol')).toBeInTheDocument();
  expect(screen.getByRole('region', {name: 'Product comparison'})).toBeVisible();
  expect(screen.getByText(/Result A was adopted automatically/)).toBeInTheDocument();
  expect(screen.queryByRole('button', {name: 'Use this Output'})).not.toBeInTheDocument();
  expect(screen.getByText('ChatGPT response.')).toBeInTheDocument();
  expect(screen.getByRole('button', {name: 'Download report.md'})).toBeInTheDocument();
  expect(screen.getByLabelText('Message')).not.toBeDisabled();
  fireEvent.click(screen.getByRole('button', {name: 'ChatGPT (Web) Output'}));
  expect(await screen.findByRole('tab', {name: 'ChatGPT (Web) Output'})).toBeInTheDocument();
  expect(screen.getByText('Advisory ChatGPT (Web) result. It is not adopted as Workspace Output.')).toBeInTheDocument();
  expect(screen.getByText('# ChatGPT Canvas')).toBeInTheDocument();
});

test('restores a failed ChatGPT download and retries through its saved comparison route', async () => {
  const normal = axios.getMockImplementation();
  const chatgpt = {run_id: 'wf_chatgpt', model: chatgptSnapshot, status: 'failed',
    ready: true, value: {capture_outcome: 'capture_failed'}, retry_mode: 'capture'};
  const workspace = {run_id: 'wf_workspace', model: snapshots['openai-sol'], status: 'completed',
    ready: true, value: {response: 'Preserved Workspace answer.'}};
  const failed = comparison({status: 'failed', ready: true, generators_completed: false,
    generators: [workspace, chatgpt]});
  const recovered = {...failed, status: 'completed', generators_completed: true,
    selection: {kind: 'adopted', automatic: true, generator_run_id: workspace.run_id},
    generators: [workspace, {...chatgpt, status: 'completed', retry_mode: null, value: {
      response: 'Recovered ChatGPT answer.',
      generated_files: [{file_id: 'gpt-file', filename: 'register.md', file_size: 12}]
    }}]};
  const retryPath = '/comparisons/wf_compare/generators/wf_chatgpt/retry';
  const newer = {...failed, run_id: 'wf_newer', generators: [
    {...workspace, run_id: 'wf_newer_workspace', value: {response: 'Later saved answer.'}},
    {...chatgpt, run_id: 'wf_newer_chatgpt'}]};
  const stopped = {...failed, run_id: 'wf_stopped', status: 'cancelled', generators: []};
  const submitted = (run, query) => ({id: run.run_id, run_id: run.run_id, query, response: null,
    metadata: {comparison_id: run.run_id, comparison_models: ['openai-sol', 'chatgpt-web']}});
  let retried = false;
  axios.mockImplementation(async request => {
    if (request.url.endsWith('/conversations/chat')) return {data: {...state, active_run: null,
      history: [retried ? {...submitted(recovered, 'Original comparison prompt.'),
        response: 'Preserved Workspace answer.', metadata: {adopted_comparison_id: recovered.run_id}}
        : submitted(failed, 'Original comparison prompt.'), submitted(newer, 'Later comparison prompt.'),
        submitted(stopped, 'Stopped comparison prompt.')],
      comparisons: [stopped, {...newer, download_retry_available: true}, {...failed, download_retry_available: true}]}};
    if (request.url.endsWith(retryPath)) {
      retried = true;
      return {data: recovered.generators[1]};
    }
    if (request.url.endsWith('/comparisons/wf_compare')) return {data: retried ? recovered : failed};
    if (request.url.endsWith('/comparisons/wf_newer')) return {data: newer};
    if (request.url.endsWith('/comparisons/wf_stopped')) return {data: stopped};
    return normal(request);
  });
  render(<Workspace />);
  expect(await screen.findByText('Preserved Workspace answer.')).toBeInTheDocument();
  const original = screen.getByText('Original comparison prompt.').closest('article');
  expect(within(original).getByText('Preserved Workspace answer.')).toBeInTheDocument();
  expect(within(original).getByRole('button', {name: 'OpenAI GPT-6.1 Sol Output'})).toBeInTheDocument();
  expect(await screen.findByText('Later saved answer.')).toBeInTheDocument();
  const cancelled = screen.getByText('Stopped comparison prompt.').closest('article');
  expect(await within(cancelled).findByText('Cancelled')).toBeInTheDocument();
  expect(within(cancelled).queryByRole('heading', {name: 'Workspace result'})).not.toBeInTheDocument();
  fireEvent.click(within(original).getByRole('button', {name: 'Retry download'}));
  expect(await within(original).findByRole('heading', {name: 'Final response'})).toBeInTheDocument();
  fireEvent.click(within(original).getByText(/Comparing products · Final Output/));
  expect(await within(original).findByRole('button', {name: 'Download register.md'})).toBeInTheDocument();
  expect(screen.getAllByText('Original comparison prompt.')).toHaveLength(1);
  expect(within(original.querySelector('.assistant-message')).getByText('Preserved Workspace answer.')).toBeInTheDocument();
  const posts = axios.mock.calls.map(([request]) => request).filter(request => request.method === 'post');
  expect(posts).toHaveLength(1);
  expect(posts[0].url).toMatch(new RegExp(`${retryPath}$`));
  expect(posts[0].data).toEqual({});
});

test('retries Workspace in the latest failed product comparison after reload', async () => {
  const normal = axios.getMockImplementation();
  const workspace = {run_id: 'wf_workspace', model: snapshots['openai-sol'], status: 'failed',
    ready: true, value: {error_message: 'Draft check failed.'}};
  const chatgpt = {run_id: 'wf_chatgpt', model: chatgptSnapshot, status: 'completed',
    ready: true, value: {response: 'Preserved ChatGPT reply.'}};
  const failed = comparison({status: 'failed', ready: true, generators_completed: false,
    models: ['openai-sol', 'chatgpt-web'], generators: [workspace, chatgpt], judges: []});
  const older = {...failed, run_id: 'wf_older'};
  const submitted = (run, query) => ({id: run.run_id, run_id: run.run_id, query,
    metadata: {comparison_id: run.run_id, comparison_models: ['openai-sol', 'chatgpt-web']}});
  const retryPath = '/comparisons/wf_compare/generators/wf_workspace/retry';
  const runningWorkspace = {...workspace, status: 'running', ready: false, value: null};
  let retried = false;
  axios.mockImplementation(async request => {
    if (request.url.endsWith('/conversations/chat')) return {data: {...state, active_run: null,
      history: [submitted(older, 'Earlier failed comparison.'), submitted(failed, 'Latest failed comparison.')],
      comparisons: [failed, older]}};
    if (request.url.endsWith(retryPath)) {
      retried = true;
      return {data: runningWorkspace};
    }
    if (request.url.endsWith('/comparisons/wf_compare')) return {data: retried
      ? {...failed, status: 'running', ready: false, generators: [runningWorkspace, chatgpt]} : failed};
    if (request.url.endsWith('/comparisons/wf_older')) return {data: older};
    return normal(request);
  });
  render(<Workspace />);
  const latest = (await screen.findByText('Latest failed comparison.')).closest('article');
  const earlier = screen.getByText('Earlier failed comparison.').closest('article');
  const label = 'Retry OpenAI GPT-6.1 Sol';
  const retry = await within(latest).findByRole('button', {name: label});
  expect(within(earlier).queryByRole('button', {name: label})).not.toBeInTheDocument();
  fireEvent.click(retry);
  await within(latest).findAllByText('Running');
  expect(within(latest).getByText('Preserved ChatGPT reply.')).toBeInTheDocument();
  const posts = axios.mock.calls.map(([request]) => request).filter(request => request.method === 'post');
  expect(posts).toHaveLength(1);
  expect(posts[0].url).toMatch(new RegExp(`${retryPath}$`));
});

test('blocks external auto-adoption conflicts with discard-only recovery', async () => {
  const normal = axios.getMockImplementation();
  const finished = comparison({
    run_id: 'wf_compare', status: 'failed', phase: 'finalize', ready: true, successful: false,
    generators_completed: true, selection: null, error: 'Output changed while the comparison was running.',
    generators: [
      {run_id: 'wf_gen_a', model: snapshots['openai-sol'], status: 'completed', ready: true, successful: true,
        info: {status: 'Finished'}, value: {response: 'A summary.', output_files: []}},
      {run_id: 'wf_gen_chatgpt', model: chatgptSnapshot, status: 'completed', ready: true, successful: true,
        info: {status: 'Finished'}, value: {response: 'ChatGPT summary.', generated_files: []}}
    ],
    judges: []
  });
  let discarded = false;
  axios.mockImplementation(async request => {
    if (request.url.endsWith('/models')) return {data: {default: 'openai-sol', models: catalog, judge_models: judges,
      external_generators: externalGenerators}};
    if (request.url.endsWith('/conversations/chat')) return {data: {...state, active_run: null,
      pending_comparison_id: discarded ? null : 'wf_compare',
      comparisons: [{run_id: 'wf_compare', status: 'failed',
        selection: discarded ? {kind: 'discarded'} : null, decision_required: !discarded}]}};
    if (request.url.endsWith('/comparisons/wf_compare/discard')) {
      discarded = true;
      return {data: {...finished, selection: {kind: 'discarded'}}};
    }
    if (request.url.endsWith('/comparisons/wf_compare')) {
      return {data: discarded ? {...finished, selection: {kind: 'discarded'}} : finished};
    }
    return normal(request);
  });
  render(<Workspace />);
  expect(await screen.findByRole('heading', {name: 'Automatic Output adoption failed'})).toBeInTheDocument();
  expect(screen.getByText('Discard the failed comparison before sending another message.')).toBeInTheDocument();
  expect(screen.queryByRole('button', {name: 'Use this Output'})).not.toBeInTheDocument();
  expect(screen.getByRole('button', {name: 'Send', exact: true})).toBeDisabled();
  fireEvent.click(screen.getByRole('button', {name: 'Discard comparison'}));
  expect(await screen.findByText('Comparison discarded. Output is unchanged.')).toBeInTheDocument();
  expect(screen.queryByText('Discard the failed comparison before sending another message.')).not.toBeInTheDocument();
});

test('sends a generator clarification to the nested comparison route', async () => {
  const normal = axios.getMockImplementation();
  const waiting = comparison({
    status: 'awaiting_user_confirmation', phase: 'confirm',
    generators: [
      {run_id: 'wf_gen_a', model: snapshots['openai-sol'], status: 'awaiting_user_confirmation', ready: false,
        successful: false, info: {status: 'Waiting'}, value: {confirmation: {kind: 'agent_question', message: 'Which period?', options: []}}},
      {run_id: 'wf_gen_b', model: snapshots['deepseek-flash'], status: 'running', ready: false,
        successful: false, info: {status: 'Drafting'}, value: null}
    ]
  });
  axios.mockImplementation(async request => {
    if (request.url.endsWith('/models')) return {data: {default: 'openai-sol', models: catalog, judge_models: judges}};
    if (request.url.endsWith('/conversations/chat')) return {data: {...state, active_run: waiting}};
    if (request.url.endsWith('/comparisons/wf_compare/generators/wf_gen_a/confirm')) return {data: waiting.generators[0]};
    if (request.url.endsWith('/comparisons/wf_compare')) return {data: comparison()};
    return normal(request);
  });
  render(<Workspace />);
  await screen.findByText('Which period?');
  fireEvent.change(screen.getByLabelText('Your answer'), {target: {value: 'Last quarter'}});
  fireEvent.click(screen.getByText('Continue'));
  await waitFor(() => expect(axios.mock.calls.map(call => call[0])
    .some(call => call.method === 'post' && call.url.endsWith('/comparisons/wf_compare/generators/wf_gen_a/confirm'))).toBe(true));
  const confirmed = axios.mock.calls.map(call => call[0])
    .find(call => call.method === 'post' && call.url.endsWith('/confirm'));
  expect(confirmed.data).toEqual({decision: {answer: 'Last quarter'}});
});

test('polls the comparison endpoint instead of the single-run endpoint', async () => {
  jest.useFakeTimers();
  try {
    const normal = axios.getMockImplementation();
    axios.mockImplementation(async request => {
      if (request.url.endsWith('/models')) return {data: {default: 'openai-sol', models: catalog, judge_models: judges}};
      if (request.url.endsWith('/conversations/chat')) return {data: {...state, active_run: comparison()}};
      if (request.url.includes('/comparisons/wf_compare')) return {data: comparison()};
      return normal(request);
    });
    render(<Workspace />);
    await act(async () => { await Promise.resolve(); });
    await act(async () => { jest.advanceTimersByTime(1200); });
    await act(async () => { await Promise.resolve(); });
    const urls = axios.mock.calls.map(call => call[0].url);
    expect(urls.some(url => url.includes('/comparisons/wf_compare'))).toBe(true);
    expect(urls.some(url => url.includes('/runs/wf_compare'))).toBe(false);
  } finally {
    jest.useRealTimers();
  }
});

test('clears a recovered temporary progress error after a successful poll', async () => {
  jest.useFakeTimers();
  try {
    const normal = axios.getMockImplementation();
    let polls = 0;
    axios.mockImplementation(async request => {
      if (request.url.endsWith('/models')) return {data: {default: 'openai-sol', models: catalog, judge_models: judges}};
      if (request.url.endsWith('/conversations/chat')) return {data: {...state, active_run: comparison()}};
      if (request.url.includes('/comparisons/wf_compare')) {
        polls += 1;
        if (polls === 1) throw {response: {status: 503, data: {
          code: 'progress_unavailable',
          msg: 'Request progress is temporarily unavailable. Retry in a moment.'
        }}};
        return {data: comparison()};
      }
      return normal(request);
    });
    render(<Workspace />);
    await act(async () => { await Promise.resolve(); });
    await act(async () => { jest.advanceTimersByTime(1200); });
    await act(async () => { await Promise.resolve(); });
    expect(screen.getByText('Request progress is temporarily unavailable. Retry in a moment.')).toBeInTheDocument();
    await act(async () => { jest.advanceTimersByTime(5000); });
    await act(async () => { await Promise.resolve(); });
    expect(screen.queryByText('Request progress is temporarily unavailable. Retry in a moment.')).not.toBeInTheDocument();
  } finally {
    jest.useRealTimers();
  }
});

test('renders completed comparison results and the combined judge verdict', async () => {
  const normal = axios.getMockImplementation();
  const finished = comparison({
    status: 'completed', phase: 'finalize', ready: true, successful: true, generators_completed: true,
    generators: [
      {run_id: 'wf_gen_a', model: snapshots['openai-sol'], status: 'completed', ready: true, successful: true,
        info: {status: 'Finished'}, value: {response: 'OpenAI summary.', output_files: []}},
      {run_id: 'wf_gen_b', model: snapshots['deepseek-flash'], status: 'completed', ready: true, successful: true,
        info: {status: 'Finished'}, value: {response: 'DeepSeek summary.', output_files: []}}
    ],
    judges: [{
      run_id: 'wf_judge', model: {key: 'deepseek-flash', label: 'DeepSeek V4.1 Flash'},
      status: 'completed', ready: true, successful: true, partial: false,
      calls: [{scope: 'combined', state: 'ready', mapping: {A: 'wf_gen_a', B: 'wf_gen_b'},
        result: {choice: 'A', difference_tier: 'very_similar', explanation: 'OpenAI follows the request more closely.',
          remaining_issues: ['Neither cites a source.']}}],
      results: [], error: null, order_disagreement: [], response_output_disagreement: false
    }]
  });
  axios.mockImplementation(async request => {
    if (request.url.endsWith('/models')) return {data: {default: 'openai-sol', models: catalog, judge_models: judges}};
    if (request.url.endsWith('/conversations/chat')) return {data: {...state, active_run: finished}};
    return normal(request);
  });
  render(<Workspace />);
  expect(await screen.findByText('OpenAI GPT-6.1 Sol result')).toBeInTheDocument();
  expect(screen.getByText('DeepSeek V4.1 Flash result')).toBeInTheDocument();
  expect(screen.getByText('OpenAI summary.')).toBeInTheDocument();
  expect(screen.getByText('DeepSeek summary.')).toBeInTheDocument();
  expect(screen.getByText(/OpenAI follows the request more closely/)).toBeInTheDocument();
  expect(screen.getByText('Neither cites a source.')).toBeInTheDocument();
  expect(screen.getByText(/very similar/i)).toBeInTheDocument();
});

test('restores a completed comparison after reopening the conversation', async () => {
  const normal = axios.getMockImplementation();
  const finished = comparison({
    status: 'completed', phase: 'finalize', ready: true, successful: true, generators_completed: true,
    generators: [
      {run_id: 'wf_gen_a', model: snapshots['openai-sol'], status: 'completed', ready: true, successful: true,
        info: {status: 'Finished'}, value: {response: 'Saved A summary.', output_files: []}},
      {run_id: 'wf_gen_b', model: snapshots['deepseek-flash'], status: 'completed', ready: true, successful: true,
        info: {status: 'Finished'}, value: {response: 'Saved B summary.', output_files: []}}
    ],
    judges: []
  });
  axios.mockImplementation(async request => {
    if (request.url.endsWith('/models')) return {data: {default: 'openai-sol', models: catalog, judge_models: judges}};
    if (request.url.endsWith('/conversations/chat')) return {data: {...state, active_run: null,
      comparisons: [{run_id: 'wf_compare', status: 'completed', phase: 'finalize',
        models: ['openai-sol', 'deepseek-flash'], created_at: '2026-12-13T08:00:00'}]}};
    if (request.url.endsWith('/comparisons/wf_compare')) return {data: finished};
    return normal(request);
  });
  render(<Workspace />);
  expect(await screen.findByText('Saved A summary.')).toBeInTheDocument();
  expect(screen.getByText('Saved B summary.')).toBeInTheDocument();
  expect(axios.mock.calls.map(call => call[0])
    .some(call => call.method === 'get' && call.url.endsWith('/comparisons/wf_compare'))).toBe(true);
});

test('requires a final Output choice before sending in a completed comparison', async () => {
  const normal = axios.getMockImplementation();
  const finished = comparison({
    status: 'completed', phase: 'finalize', ready: true, successful: true, generators_completed: true,
    selection: null,
    generators: [
      {run_id: 'wf_gen_a', model: snapshots['openai-sol'], status: 'completed', ready: true, successful: true,
        info: {status: 'Finished'}, value: {response: 'OpenAI summary.', output_files: []}},
      {run_id: 'wf_gen_b', model: snapshots['deepseek-flash'], status: 'completed', ready: true, successful: true,
        info: {status: 'Finished'}, value: {response: 'DeepSeek summary.', output_files: []}}
    ],
    judges: []
  });
  let selected = null;
  axios.mockImplementation(async request => {
    if (request.url.endsWith('/models')) return {data: {default: 'openai-sol', models: catalog, judge_models: judges}};
    if (request.url.endsWith('/conversations/chat')) return {data: {...state, active_run: null,
      pending_comparison_id: selected ? null : 'wf_compare',
      comparisons: [{run_id: 'wf_compare', status: 'completed', decision_required: !selected, selection: selected}]}};
    if (request.url.endsWith('/comparisons/wf_compare/select')) {
      selected = {kind: 'adopted', generator_run_id: request.data.generator_run_id};
      return {data: {...finished, selection: selected}};
    }
    if (request.url.endsWith('/comparisons/wf_compare')) return {data: {...finished, selection: selected}};
    return normal(request);
  });
  render(<Workspace />);
  expect(await screen.findByText('This comparison is unfinished until you choose one result.')).toBeInTheDocument();
  expect(screen.getByText('Choose the final Output or discard this comparison before sending another message.')).toBeInTheDocument();
  expect(screen.getByRole('button', {name: 'Send'})).toBeDisabled();
  await waitFor(() => expect(screen.getByRole('button', {name: 'Use this Output'})).toBeEnabled());
  fireEvent.click(screen.getByRole('button', {name: 'Use this Output'}));
  expect(await screen.findByText('Final Output: OpenAI GPT-6.1 Sol')).toBeInTheDocument();
  const call = axios.mock.calls.map(entry => entry[0])
    .find(entry => entry.method === 'post' && entry.url.endsWith('/comparisons/wf_compare/select'));
  expect(call.data).toEqual({generator_run_id: 'wf_gen_a'});
  expect(screen.queryByText(/Choose the final Output or discard this comparison/)).not.toBeInTheDocument();
});

test('opens each comparison Output in its own read-only right-panel tab', async () => {
  const normal = axios.getMockImplementation();
  const finished = comparison({
    status: 'completed', phase: 'finalize', ready: true, successful: true, generators_completed: true,
    selection: {kind: 'adopted', generator_run_id: 'wf_gen_a'},
    generators: [
      {run_id: 'wf_gen_a', model: snapshots['openai-sol'], status: 'completed', ready: true, successful: true,
        info: {status: 'Finished'}, value: {response: 'OpenAI summary.',
          text: {format_version: 2, source_format: 'markdown', markdown: '# OpenAI draft'}, output_files: []}},
      {run_id: 'wf_gen_b', model: snapshots['deepseek-flash'], status: 'completed', ready: true, successful: true,
        info: {status: 'Finished'}, value: {response: 'DeepSeek summary.',
          text: {format_version: 2, source_format: 'markdown', markdown: '# DeepSeek draft'}, output_files: []}}
    ],
    judges: []
  });
  axios.mockImplementation(async request => {
    if (request.url.endsWith('/models')) return {data: {default: 'openai-sol', models: catalog, judge_models: judges}};
    if (request.url.endsWith('/conversations/chat')) return {data: {...state, active_run: null,
      pending_comparison_id: null,
      comparisons: [{run_id: 'wf_compare', status: 'completed', decision_required: false, selection: finished.selection}]}};
    if (request.url.endsWith('/comparisons/wf_compare')) return {data: finished};
    return normal(request);
  });
  render(<Workspace />);
  await screen.findByText('OpenAI summary.');
  fireEvent.click(screen.getByRole('button', {name: 'OpenAI GPT-6.1 Sol Output'}));
  expect(await screen.findByRole('tab', {name: 'OpenAI GPT-6.1 Sol Output'})).toBeInTheDocument();
  expect(screen.getByText('Saved comparison result. Read-only until you adopt it.')).toBeInTheDocument();
  expect(screen.getByText('# OpenAI draft')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', {name: 'DeepSeek V4.1 Flash Output'}));
  expect(await screen.findByRole('tab', {name: 'DeepSeek V4.1 Flash Output'})).toBeInTheDocument();
  expect(screen.getAllByRole('tab')).toHaveLength(2);
  expect(screen.getByText('# DeepSeek draft')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', {name: 'OpenAI GPT-6.1 Sol Output'}));
  expect(screen.getAllByRole('tab')).toHaveLength(2);
});

test('opens a read-only Output snapshot from an earlier turn', async () => {
  const history = [{
    id: 't1', run_id: 'wf_s1', query: 'Review the motion',
    response: 'Done', created_at: '2026-12-10T16:51:42Z',
    metadata: {candidate_id: 'c1', draft_version: 2}
  }];
  axios.mockImplementation(async ({url}) => {
    if (url.endsWith('/projects')) return {data: {projects: [{id: 1, name: 'Research'}]}};
    if (url.endsWith('/projects/1/conversations')) return {
      data: {conversations: [{id: 'chat', name: 'Review'}]}
    };
    if (url.endsWith('/conversations/chat')) return {data: {...state, history}};
    if (url.endsWith('/conversations/chat/turns/t1/output')) return {
      data: {turn_id: 't1', draft_version: 2, title: 'Risk register',
             markdown: '# Risk register\n\nEarlier output.'}
    };
    throw new Error(`Unexpected ${url}`);
  });
  render(<Workspace />);
  await screen.findByRole('heading', {name: 'Review'});
  fireEvent.click(await screen.findByRole('button', {name: /Output at this prompt · v2/}));
  const dialog = await screen.findByRole('dialog');
  expect(dialog).toHaveTextContent('Risk register');
  expect(dialog).toHaveTextContent('Earlier output.');
  expect(dialog).toHaveTextContent('Read-only snapshot');
});

function savedHistoryComparison(id, version) {
  const a = `${id}_a`, b = `${id}_b`;
  return comparison({run_id: id, status: 'completed', ready: true, generators_completed: true,
    selection: {kind: 'adopted', generator_run_id: a},
    generators: [
      {run_id: a, model: snapshots['openai-sol'], status: 'completed', value: {
        response: `Chosen response ${version}`, text: {markdown: `# Saved Output ${version}`}}},
      {run_id: b, model: snapshots['deepseek-flash'], status: 'completed', value: {
        response: `Other response ${version}`, text: {markdown: `# Other Output ${version}`}}}
    ], judges: [{run_id: `${id}_judge`, model: {label: 'Savant'}, status: 'completed', calls: [{
      call_id: 'combined-original', scope: 'combined', state: 'ready', mapping: {A: a, B: b},
      result: {choice: 'A', difference_tier: 'very_similar', explanation: `Saved judge explanation ${version}`}}]}]});
}

function savedHistoryTurn(detail, version) {
  return {id: `turn_${version}`, run_id: detail.run_id, query: `Prompt ${version}`,
    response: `Chosen response ${version}`, metadata: {adopted_comparison_id: detail.run_id,
      adopted_generator_run_id: detail.selection.generator_run_id, candidate_id: `draft_${version}`,
      output_run_id: detail.selection.generator_run_id, draft_version: version,
      comparison_models: detail.generators.map(generator => generator.model.key)}};
}

test.each([false, true])('preserves all chosen comparisons in their turns with a later active comparison: %s', async active => {
  const normal = axios.getMockImplementation();
  const first = savedHistoryComparison('wf_first', 2), second = savedHistoryComparison('wf_second', 3);
  second.generators[1].model = chatgptSnapshot;
  second.selection.automatic = true;
  const latest = active ? comparison({run_id: 'wf_live'}) : null;
  axios.mockImplementation(async request => {
    if (request.url.endsWith('/models')) return {data: {models: catalog, judge_models: judges}};
    if (request.url.endsWith('/conversations/chat')) return {data: {...state, active_run: latest,
      history: [savedHistoryTurn(first, 2), savedHistoryTurn(second, 3)],
      comparisons: [{run_id: second.run_id, status: 'completed'}, {run_id: first.run_id, status: 'completed'}]}};
    if (request.url.endsWith('/comparisons/wf_first')) return {data: first};
    if (request.url.endsWith('/comparisons/wf_second')) return {data: second};
    if (request.url.endsWith('/comparisons/wf_live')) return {data: latest};
    return normal(request);
  });
  const {container} = render(<Workspace />);
  await screen.findByText('Saved judge explanation 2');
  await screen.findByText('Saved judge explanation 3');
  expect(screen.getAllByRole('region', {name: 'Model comparison', hidden: true})).toHaveLength(active ? 2 : 1);
  expect(screen.getAllByRole('region', {name: 'Product comparison', hidden: true})).toHaveLength(1);
  expect(screen.getByText('Comparing models · Final Output: OpenAI GPT-6.1 Sol')).toBeVisible();
  expect(screen.getByText('Comparing products · Final Output: OpenAI GPT-6.1 Sol')).toBeVisible();
  const turns = container.querySelectorAll('.history > .conversation-turn');
  for (const [index, version] of [2, 3].entries()) {
    const block = turns[index].querySelector('.comparison-view');
    const response = turns[index].querySelector('.assistant-message');
    expect(turns[index].querySelector('.comparison-history').open).toBe(false);
    expect(block.compareDocumentPosition(response) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(within(response).getByRole('heading', {name: 'Final response'})).toBeInTheDocument();
    expect(within(response).getByText(`Chosen response ${version}`)).toBeVisible();
    expect(within(response).getByText(`Final Output · v${version}`)).toBeInTheDocument();
    expect(within(response).getByText(`# Saved Output ${version}`)).toBeInTheDocument();
    expect(within(block).queryByRole('button', {name: 'Use this Output'})).not.toBeInTheDocument();
  }
  fireEvent.click(turns[0].querySelector('.comparison-history > summary'));
  fireEvent.click(within(turns[0]).getByRole('button', {name: 'OpenAI GPT-6.1 Sol Output'}));
  expect(await screen.findByRole('tab', {name: 'OpenAI GPT-6.1 Sol Output'})).toBeInTheDocument();
  expect(screen.getByText('Saved comparison result. Read-only until you adopt it.')).toBeInTheDocument();
  expect(screen.getAllByText('# Saved Output 2')).toHaveLength(2);
});

test('an unavailable saved comparison leaves its chosen response and Output action visible', async () => {
  const normal = axios.getMockImplementation();
  const first = savedHistoryComparison('wf_first', 2);
  axios.mockImplementation(async request => {
    if (request.url.endsWith('/conversations/chat')) return {data: {...state,
      history: [savedHistoryTurn(first, 2)]}};
    if (request.url.endsWith('/comparisons/wf_first')) throw new Error('Unavailable');
    return normal(request);
  });
  render(<Workspace />);
  expect(await screen.findByText('Saved comparison details could not be loaded.')).toBeInTheDocument();
  expect(screen.getByText('Chosen response 2')).toBeInTheDocument();
  expect(screen.getByRole('button', {name: 'Open Output · v2'})).toBeInTheDocument();
});
