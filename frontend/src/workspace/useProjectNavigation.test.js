import {act, renderHook, waitFor} from '@testing-library/react';
import {useProjectNavigation} from './useProjectNavigation';
import {workspaceApi as api} from './workspaceApi';

jest.mock('./workspaceApi', () => ({
  readChoice: (key, fallback = '') => {
    try { return globalThis.sessionStorage.getItem(key) ?? fallback; } catch { return fallback; }
  },
  rememberChoice: (key, value) => {
    try { globalThis.sessionStorage.setItem(key, value); } catch { /* optional */ }
  },
  workspaceApi: jest.fn(),
}));

const projects = [
  {id: 1, name: 'One'},
  {id: 2, name: 'Two'},
  {id: 3, name: 'Empty'},
];
const conversations = {
  1: [{id: 'a', name: 'A'}, {id: 'b', name: 'B'}],
  2: [{id: 'c', name: 'C'}],
  3: [],
};

beforeEach(() => {
  jest.clearAllMocks();
  sessionStorage.clear();
  window.history.replaceState({}, '', '/');
  api.mockImplementation(async (method, path) => {
    if (method === 'get' && path === 'projects') return {projects};
    const match = path.match(/^projects\/(\d+)\/conversations$/);
    if (method === 'get' && match) return {conversations: conversations[match[1]] || []};
    throw new Error(`Unexpected ${method} ${path}`);
  });
});

function mount() {
  const onError = jest.fn();
  const hook = renderHook(() => useProjectNavigation({beforeNavigate: fn => fn(), onError}));
  return {...hook, onError};
}

test('the URL conversation wins over sessionStorage and is kept canonical', async () => {
  window.history.replaceState({}, '', '/projects/2/conversations/c');
  sessionStorage.setItem('workspace.project', '1');
  sessionStorage.setItem('workspace.conversation', 'a');
  const {result} = mount();
  await waitFor(() => expect(result.current.chat).toBe('c'));
  expect(result.current.project).toBe('2');
  expect(window.location.pathname).toBe('/projects/2/conversations/c');
});

test('the root path resolves the remembered selection without adding history entries', async () => {
  sessionStorage.setItem('workspace.project', '1');
  sessionStorage.setItem('workspace.conversation', 'b');
  const before = window.history.length;
  const {result} = mount();
  await waitFor(() => expect(result.current.chat).toBe('b'));
  expect(result.current.project).toBe('1');
  expect(window.location.pathname).toBe('/projects/1/conversations/b');
  expect(window.history.length).toBe(before);
});

test('a project-only URL selects its first conversation', async () => {
  window.history.replaceState({}, '', '/projects/2');
  const {result} = mount();
  await waitFor(() => expect(result.current.chat).toBe('c'));
  expect(result.current.project).toBe('2');
  expect(window.location.pathname).toBe('/projects/2/conversations/c');
});

test('a project without conversations keeps the canonical project URL', async () => {
  window.history.replaceState({}, '', '/projects/3');
  const {result} = mount();
  await waitFor(() => expect(result.current.project).toBe('3'));
  expect(result.current.chat).toBe('');
  expect(result.current.notice).toBe('');
  expect(window.location.pathname).toBe('/projects/3');
});

test('a missing conversation falls back to the first chat and shows a notice', async () => {
  window.history.replaceState({}, '', '/projects/1/conversations/missing');
  const {result} = mount();
  await waitFor(() => expect(result.current.chat).toBe('a'));
  expect(result.current.notice).toBe('That conversation is no longer available.');
  expect(window.location.pathname).toBe('/projects/1/conversations/a');
});

test('a missing project falls back to the remembered project and chat', async () => {
  window.history.replaceState({}, '', '/projects/404/conversations/z');
  sessionStorage.setItem('workspace.project', '2');
  sessionStorage.setItem('workspace.conversation', 'c');
  const {result} = mount();
  await waitFor(() => expect(result.current.chat).toBe('c'));
  expect(result.current.project).toBe('2');
  expect(result.current.notice).toBe('That project is no longer available.');
  expect(window.location.pathname).toBe('/projects/2/conversations/c');
});

test('an unknown path falls back to the default route and shows a notice', async () => {
  window.history.replaceState({}, '', '/not-a-workspace-route');
  const {result} = mount();
  await waitFor(() => expect(result.current.chat).toBe('a'));
  expect(result.current.notice).toBe('That link is not available.');
  expect(window.location.pathname).toBe('/projects/1/conversations/a');
});

test('with no projects the app stays at the root and reports the missing project', async () => {
  api.mockImplementation(async (method, path) => {
    if (method === 'get' && path === 'projects') return {projects: []};
    throw new Error(`Unexpected ${method} ${path}`);
  });
  window.history.replaceState({}, '', '/projects/1/conversations/a');
  const {result} = mount();
  await waitFor(() => expect(result.current.notice).toBe('That project is no longer available.'));
  expect(result.current.project).toBe('');
  expect(result.current.chat).toBe('');
  expect(window.location.pathname).toBe('/');
});

test('a successful selection clears the notice', async () => {
  window.history.replaceState({}, '', '/projects/1/conversations/missing');
  const {result} = mount();
  await waitFor(() => expect(result.current.notice).toBe('That conversation is no longer available.'));
  act(() => result.current.clearNotice());
  expect(result.current.notice).toBe('');
});
