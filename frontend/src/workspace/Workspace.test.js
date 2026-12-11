import React from 'react';
import { act, render, screen, fireEvent, waitFor } from '@testing-library/react';
import axios from 'axios';
import Workspace from './Workspace';
jest.mock('axios', () => Object.assign(jest.fn(), {
  get: jest.fn(),
  post: jest.fn()
}));
jest.mock('../auth/useSetHeaders', () => ({
  ensureHeaders: jest.fn().mockResolvedValue()
}));
jest.mock('../upload/useDocumentPreparation', () => ({
  useDocumentPreparation: () => ({
    documents: [],
    excludedIds: new Set(),
    blocked: false,
    transferring: 0,
    clearExclusions: jest.fn(),
    refresh: async () => ({
      documents: []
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
beforeEach(() => {
  jest.clearAllMocks();
  localStorage.clear();
  sessionStorage.clear();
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
