import {useCallback, useEffect, useRef, useState} from 'react';
import {BASE_PATH} from '../Constants';
import {readChoice, rememberChoice, workspaceApi as api} from './workspaceApi';
import {routeFromPath, routePath} from './workspaceRoute';

function savedExpansion() {
  try { const value = JSON.parse(readChoice('workspace.expanded', '[]')); return Array.isArray(value) ? value.map(String) : []; } catch { return []; }
}

export function useProjectNavigation({beforeNavigate, onError}) {
  const [projects, setProjects] = useState([]), [project, setProject] = useState(''), [chat, setChat] = useState('');
  const [lists, setLists] = useState({}), [expanded, setExpanded] = useState(savedExpansion), [loading, setLoading] = useState({}), [listErrors, setListErrors] = useState({}), [creating, setCreating] = useState({});
  const [notice, setNotice] = useState('');
  const live = useRef(true), cache = useRef({}), generations = useRef({}), requests = useRef(new Map()), selection = useRef({project: '', chat: '', epoch: 0});
  const applied = useRef({project: '', chat: '', path: ''}), bootstrapped = useRef(false), popSequence = useRef(0);
  const projectRef = useRef([]), gate = useRef(beforeNavigate), error = useRef(onError);
  gate.current = beforeNavigate; error.current = onError; projectRef.current = projects;
  const applySelection = useCallback((pid, cid = '', {history = 'none'} = {}) => {
    pid = String(pid || ''); cid = String(cid || '');
    popSequence.current += 1;
    selection.current = {project: pid, chat: cid, epoch: selection.current.epoch + 1};
    setProject(pid); setChat(cid);
    rememberChoice('workspace.project', pid); rememberChoice('workspace.conversation', cid);
    const path = routePath({projectId: pid, conversationId: cid}, BASE_PATH);
    let written = path;
    if (history === 'none') written = window.location.pathname;
    else {
      try {
        if (window.location.pathname !== path) {
          const method = history === 'push' ? 'pushState' : 'replaceState';
          window.history[method]({project: pid, conversation: cid}, '', path);
        }
      } catch { written = window.location.pathname; }
    }
    applied.current = {project: pid, chat: cid, path: written};
    setNotice('');
  }, []);
  const expand = useCallback(pid => setExpanded(v => v.includes(String(pid)) ? v : [...v, String(pid)]), []);
  const load = useCallback(async (pid, force = false) => {
    pid = String(pid);
    if (!force && cache.current[pid]) return cache.current[pid];
    if (!force && requests.current.has(pid)) return requests.current.get(pid);
    const generation = generations.current[pid] = (generations.current[pid] || 0) + 1;
    setLoading(v => ({...v, [pid]: true})); setListErrors(v => ({...v, [pid]: ''}));
    const work = (async () => {
      try {
        const value = await api('get', `projects/${pid}/conversations`);
        if (!live.current || generations.current[pid] !== generation) return null;
        cache.current[pid] = value.conversations;
        setLists(v => ({...v, [pid]: value.conversations}));
        return value.conversations;
      } catch (failure) {
        if (live.current && generations.current[pid] === generation) setListErrors(v => ({...v, [pid]: 'Could not load conversations.'}));
        throw failure;
      } finally {
        if (live.current && generations.current[pid] === generation) setLoading(v => ({...v, [pid]: false}));
        if (requests.current.get(pid) === work) requests.current.delete(pid);
      }
    })();
    requests.current.set(pid, work);
    return work;
  }, []);
  const resolveRoute = useCallback(async route => {
    const rows = projectRef.current;
    const exists = id => !!id && rows.some(p => String(p.id) === String(id));
    const rememberedProject = readChoice('workspace.project'), rememberedChat = readChoice('workspace.conversation');
    const urlProject = route.kind === 'project' || route.kind === 'conversation' ? String(route.projectId) : '';
    const urlChat = route.kind === 'conversation' ? String(route.conversationId) : '';
    const urlProjectValid = exists(urlProject);
    const pid = urlProjectValid ? urlProject : exists(rememberedProject) ? String(rememberedProject) : String(rows[0]?.id || '');
    let message = '';
    if (route.kind === 'unknown') message = 'That link is not available.';
    else if (urlProject && !urlProjectValid) message = 'That project is no longer available.';
    if (!pid) return {pid: '', cid: '', message};
    let conversations = cache.current[pid];
    if (!conversations) {
      try { conversations = await load(pid); } catch { conversations = null; }
    }
    const urlChatValid = !!urlChat && !!conversations && conversations.some(c => c.id === urlChat);
    const cid = urlChatValid ? urlChat
      : urlProjectValid ? conversations?.[0]?.id || ''
      : (rememberedChat && conversations?.some(c => c.id === rememberedChat) ? rememberedChat : conversations?.[0]?.id) || '';
    if (!message && urlChat && !urlChatValid) message = 'That conversation is no longer available.';
    return {pid, cid, message};
  }, [load]);
  const restoreApplied = useCallback(() => {
    try { window.history.replaceState(window.history.state, '', applied.current.path || '/'); } catch { /* optional */ }
  }, []);
  const applyRoute = useCallback(async (route, token, mode = 'auto') => {
    const resolved = await resolveRoute(route);
    if (!live.current || token !== popSequence.current) return;
    const path = routePath({projectId: resolved.pid, conversationId: resolved.cid}, BASE_PATH);
    const history = mode === 'push' ? 'push' : window.location.pathname === path ? 'none' : 'replace';
    applySelection(resolved.pid, resolved.cid, {history});
    if (resolved.message) setNotice(resolved.message);
  }, [applySelection, resolveRoute]);
  useEffect(() => {
    live.current = true;
    const route = routeFromPath(window.location.pathname, BASE_PATH);
    const rememberedProject = readChoice('workspace.project'), rememberedChat = readChoice('workspace.conversation');
    api('get', 'projects').then(async value => {
      if (!live.current) return;
      const rows = value.projects || [];
      projectRef.current = rows; setProjects(rows);
      const exists = id => !!id && rows.some(p => String(p.id) === String(id));
      const urlProject = route.kind === 'project' || route.kind === 'conversation' ? String(route.projectId) : '';
      const urlChat = route.kind === 'conversation' ? String(route.conversationId) : '';
      const urlProjectValid = exists(urlProject);
      const pid = urlProjectValid ? urlProject : exists(rememberedProject) ? String(rememberedProject) : String(rows[0]?.id || '');
      const expandedIds = savedExpansion().map(String).filter(id => rows.some(p => String(p.id) === id));
      setExpanded([...new Set([...expandedIds, ...(pid ? [pid] : [])])]);
      let message = '';
      if (route.kind === 'unknown') message = 'That link is not available.';
      else if (urlProject && !urlProjectValid) message = 'That project is no longer available.';
      if (!pid) {
        applySelection('', '', {history: 'replace'});
        if (message) setNotice(message);
        bootstrapped.current = true;
        return;
      }
      applySelection(pid, '', {history: 'replace'});
      const epoch = selection.current.epoch;
      expandedIds.filter(id => id !== pid).forEach(id => load(id).catch(() => {}));
      const conversations = await load(pid);
      if (!live.current || selection.current.epoch !== epoch) return;
      const urlChatValid = !!urlChat && !!conversations && conversations.some(c => c.id === urlChat);
      const cid = urlChatValid ? urlChat
        : urlProjectValid ? conversations?.[0]?.id || ''
        : (rememberedChat && conversations?.some(c => c.id === rememberedChat) ? rememberedChat : conversations?.[0]?.id) || '';
      applySelection(pid, cid, {history: 'replace'});
      if (!message && urlChat && !urlChatValid) message = 'That conversation is no longer available.';
      if (message) setNotice(message);
      bootstrapped.current = true;
    }).catch(failure => {
      if (live.current) { error.current(failure); bootstrapped.current = true; }
    });
    return () => { live.current = false; };
  }, [applySelection, load]);
  useEffect(() => {
    const onPop = () => {
      if (!bootstrapped.current) return;
      const route = routeFromPath(window.location.pathname, BASE_PATH);
      const token = ++popSequence.current;
      let blocked = false;
      const proceed = () => applyRoute(route, token, blocked ? 'push' : 'auto');
      const cancel = () => restoreApplied();
      blocked = !!gate.current(proceed, cancel);
      if (blocked) restoreApplied();
    };
    window.addEventListener('popstate', onPop);
    return () => window.removeEventListener('popstate', onPop);
  }, [applyRoute, restoreApplied]);
  useEffect(() => rememberChoice('workspace.expanded', JSON.stringify(expanded)), [expanded]);

  const selectProject = useCallback(pid => gate.current(async () => {
    pid = String(pid); applySelection(pid, '', {history: 'replace'}); expand(pid);
    const epoch = selection.current.epoch;
    try {
      const rows = await load(pid);
      if (live.current && rows && selection.current.epoch === epoch) applySelection(pid, rows[0]?.id || '', {history: 'push'});
    } catch (failure) { if (live.current && selection.current.epoch === epoch) error.current(failure); }
  }), [applySelection, expand, load]);
  const selectChat = useCallback((pid, cid) => gate.current(() => { expand(pid); applySelection(pid, cid, {history: 'push'}); }), [applySelection, expand]);
  const toggle = useCallback(pid => {
    pid = String(pid);
    setExpanded(v => v.includes(pid) ? v.filter(id => id !== pid) : [...v, pid]);
    load(pid).catch(() => {});
  }, [load]);
  const createProject = useCallback(async name => {
    const value = await api('post', 'projects', {name});
    if (!live.current) return;
    generations.current[value.id] = (generations.current[value.id] || 0) + 1;
    cache.current[value.id] = [];
    setLists(v => ({...v, [value.id]: []}));
    setProjects(v => [...v, value]); projectRef.current = [...projectRef.current, value];
    gate.current(() => { expand(value.id); applySelection(value.id, '', {history: 'push'}); });
  }, [applySelection, expand]);
  const createChat = useCallback(pid => gate.current(async () => {
    pid = String(pid);
    if (requests.current.has(`create:${pid}`)) return;
    const epoch = selection.current.epoch;
    setCreating(v => ({...v, [pid]: true}));
    const work = (async () => { await load(pid); return api('post', `projects/${pid}/conversations`, {name:'New conversation'}); })();
    requests.current.set(`create:${pid}`, work);
    try {
      const value = await work;
      if (!live.current) return;
      generations.current[pid] = (generations.current[pid] || 0) + 1;
      const rows = [value, ...(cache.current[pid] || [])]; cache.current[pid] = rows;
      setLists(v => ({...v, [pid]: rows})); setLoading(v => ({...v, [pid]: false}));
      if (selection.current.epoch === epoch) { expand(pid); applySelection(pid, value.id, {history: 'push'}); }
    } catch (failure) { if (live.current && selection.current.epoch === epoch) error.current(failure); }
    finally { requests.current.delete(`create:${pid}`); if (live.current) setCreating(v => ({...v, [pid]: false})); }
  }), [applySelection, expand, load]);
  const renameProject = useCallback(async (pid, name) => {
    const value = await api('patch', `projects/${pid}`, {name});
    if (live.current) setProjects(v => v.map(p => String(p.id) === String(pid) ? value : p));
  }, []);
  const renameChat = useCallback(async (pid, cid, name) => {
    await api('patch', `conversations/${cid}`, {name});
    if (!live.current) return;
    const rows = (cache.current[pid] || []).map(c => c.id === cid ? {...c, name} : c);
    cache.current[pid] = rows; setLists(v => ({...v, [pid]: rows}));
  }, []);
  const deleteProject = useCallback(async pid => {
    pid = String(pid);
    await api('delete', `projects/${pid}`);
    if (!live.current) return;
    const remaining = projectRef.current.filter(p => String(p.id) !== pid);
    projectRef.current = remaining; setProjects(remaining);
    generations.current[pid] = (generations.current[pid] || 0) + 1;
    delete cache.current[pid]; setLists(v => { const next = {...v}; delete next[pid]; return next; });
    setExpanded(v => v.filter(id => id !== pid));
    if (selection.current.project === pid) {
      const next = String(remaining[0]?.id || ''); applySelection(next, '', {history: 'replace'});
      if (next) {
        expand(next); const epoch = selection.current.epoch;
        try {
          const rows = await load(next);
          if (live.current && rows && selection.current.epoch === epoch) applySelection(next, rows[0]?.id || '', {history: 'replace'});
        } catch (failure) { if (live.current) error.current(failure); }
      }
    }
  }, [applySelection, expand, load]);
  return {projects, project, chat, lists, expanded, loading, listErrors, creating, notice, clearNotice: () => setNotice(''), selectProject, selectChat, toggle, createProject, createChat, renameProject, renameChat, deleteProject, retryList: id => load(id, true).catch(() => {})};
}
