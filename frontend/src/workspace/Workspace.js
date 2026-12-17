import React, { useCallback, useEffect, useRef, useState } from 'react';
import axios from 'axios';
import { API_URL } from '../Constants';
import { ensureHeaders } from '../auth/useSetHeaders';
import { useDocumentPreparation } from '../upload/useDocumentPreparation';
import { uploadId } from '../upload/documentPreparation';
import ProjectSidebar from './ProjectSidebar';
import ConversationView from './ConversationView';
import WorkspaceComposer, {isComparisonReady} from './WorkspaceComposer';
import WorkspaceInspector from './WorkspaceInspector';
import {PanelDivider, usePanelLayout} from './PanelLayout';
import WorkspaceUploads from './WorkspaceUploads';
import {Icon, Modal} from './WorkspaceUI';
import {renderDocumentMarkdown} from './documentMarkdown';
import {useProjectNavigation} from './useProjectNavigation';
import {workspaceApi as api, readChoice, rememberChoice} from './workspaceApi';
import {comparisonOutputTab, isExternalComparison, modelLabel} from './comparisonOutput';
const terminal = v => ['completed', 'failed', 'cancelled'].includes(v?.status);
const RUN_POLL_MS = 3000;
const temporaryProgressError = e => e?.response?.status === 503;

function savedComparisonChoices() {
  const savedMode = readChoice('workspace.mode');
  const legacyA = readChoice('workspace.generatorA');
  const legacyB = readChoice('workspace.generatorB');
  const legacyProduct = legacyB === 'chatgpt-web';
  const mode = savedMode === 'compare' ? (legacyProduct ? 'products' : 'models') : savedMode;
  return {
    mode: mode === 'models' || mode === 'products' ? mode : null,
    models: {
      a: readChoice('workspace.comparison.models.a', legacyProduct ? '' : legacyA),
      b: readChoice('workspace.comparison.models.b', legacyProduct ? '' : legacyB),
    },
    products: {
      a: readChoice('workspace.comparison.products.a', legacyProduct ? legacyA : ''),
      b: readChoice('workspace.comparison.products.b', legacyProduct ? legacyB : ''),
    },
  };
}

export default function Workspace({
  onSignOut
}) {
  const [source, setSource] = useState({});
  const [content, setContent] = useState(null),
    [run, setRun] = useState(null),
    [query, setQuery] = useState('');
  const [models, setModels] = useState([]),
    [externalGenerators, setExternalGenerators] = useState([]),
    [model, setModel] = useState(() => readChoice('workspace.model') || '');
  const [judgeModels, setJudgeModels] = useState([]);
  const [comparisonChoices, setComparisonChoices] = useState(savedComparisonChoices);
  const mode = comparisonChoices.mode;
  const products = externalGenerators.filter(item => item.key === 'chatgpt-web');
  const selected = comparisonChoices[mode];
  const availableModels = models.filter(item => item.available);
  const availableModel = key => availableModels.find(item => item.key === key);
  const generatorA = availableModel(selected?.a)?.key || (mode === 'products'
    ? availableModel(model)?.key || availableModels[0]?.key : '') || '';
  const generatorB = (mode === 'products' ? products : availableModels)
    .find(item => item.key === selected?.b && item.available)?.key || '';
  const [judges, setJudges] = useState(() => {
    try {
      const saved = JSON.parse(readChoice('workspace.judges', '[]'));
      return Array.isArray(saved) ? saved.filter(key => typeof key === 'string') : [];
    } catch { return []; }
  });
  const [snapshot, setSnapshot] = useState(null);
  const [error, setError] = useState(''),
    [activity, setActivity] = useState(null);
  const [editing, setEditing] = useState(false),
    [editor, setEditor] = useState(''),
    [baseVersion, setBaseVersion] = useState(null),
    [format, setFormat] = useState('docx');
  const [discard, setDiscard] = useState(null);
  const [selectionBusy, setSelectionBusy] = useState(false);
  const [savedComparisons, setSavedComparisons] = useState({});
  const [sidebarExpanded, setSidebarExpanded] = useState(() => {
    const saved = readChoice('workspace.sidebar');
    return saved ? saved === 'expanded' : !window.matchMedia?.('(max-width: 767px)').matches;
  });
  const toggleSidebar = () => {
    layout.allowExpand();
    rememberChoice('workspace.sidebar', layout.expanded ? 'collapsed' : 'expanded');
    setSidebarExpanded(!layout.expanded);
  };
  const [panel, setPanel] = useState({key:'',open:false,tab:'output'});
  const uploads = useRef(null), dirtyRef = useRef(false);
  const markdown = content?.document?.markdown ?? (content?.document?.sections || []).map(s => `## ${s.section_name}\n\n${s.section_content}`).join('\n\n');
  dirtyRef.current = editing && editor !== markdown;
  const fail = useCallback(e => setError(e?.response?.data?.msg || e.message || 'The request could not be completed.'), []);
  const progressFailure = useRef('');
  const noteProgressFailure = useCallback(e => {
    if (!temporaryProgressError(e)) { fail(e); return; }
    const message = e?.response?.data?.msg || 'Request progress is temporarily unavailable. Retry in a moment.';
    progressFailure.current = message;
    setError(message);
  }, [fail]);
  const clearRecoveredProgressError = useCallback(() => {
    const message = progressFailure.current;
    if (!message) return;
    progressFailure.current = '';
    setError(current => current === message ? '' : current);
  }, []);
  const beforeNavigate = useCallback((proceed, cancel) => {
    if (!dirtyRef.current) { proceed(); return false; }
    setDiscard({proceed, cancel});
    return true;
  }, []);
  const nav = useProjectNavigation({beforeNavigate, onError:fail});
  const {project,chat} = nav;
  const panelKey = chat || `project:${project}`;
  const comparisonModels = [...models, ...externalGenerators];
  const comparisonOutputs = {}, comparisonLabels = {};
  const comparisonDetails = {...savedComparisons, ...(run?.comparison ? {[run.run_id]: run} : {})};
  for (const detail of Object.values(comparisonDetails)) {
    for (const generator of detail.generators || []) {
      if (generator.status !== 'completed' || !generator.value) continue;
      const id = comparisonOutputTab(detail.run_id, generator.run_id);
      comparisonOutputs[id] = {comparisonId: detail.run_id, generator};
      comparisonLabels[id] = `${modelLabel(comparisonModels, generator.model)} Output`;
    }
  }
  const panelLabel = tab => comparisonLabels[tab] || (tab === 'output' ? 'Output' : tab === 'attachments' ? 'Attachments' : 'Project documents');
  const panelWanted = panel.key === panelKey && panel.open;
  const layout = usePanelLayout(sidebarExpanded, panelWanted);
  const panelOpen = layout.visible;
  const savePanel = next => {setPanel(next);rememberChoice(`workspace.panel:${panelKey}`,JSON.stringify(next));};
  const showPanel = tab => {
    const next = {key:panelKey,open:true,tab,tabs:[...new Set([...(panel.key === panelKey ? panel.tabs || [] : []),tab])]}; setPanel(next);
    rememberChoice(`workspace.panel:${panelKey}`,JSON.stringify(next));
    // The shared hook owns reconnect notices and guards them by upload scope.
    if (!['output', ...Object.keys(comparisonOutputs)].includes(tab)) preparation.refresh().catch(() => {});
  };
  const closePanel = () => {
    const next = {...panel,key:panelKey,open:false};setPanel(next);
    rememberChoice(`workspace.panel:${panelKey}`,JSON.stringify(next));
    requestAnimationFrame(() => document.querySelector(`.workspace-main [aria-label="${panelLabel(panel.tab)}"]`)?.focus());
  };
  const closeTab = tab => {
    const tabs = (panel.tabs || []).filter(value => value !== tab);
    const index = (panel.tabs || []).indexOf(tab);
    savePanel({...panel,tabs,open:tabs.length > 0,tab:panel.tab === tab ? tabs[Math.max(0,index-1)] || 'output' : panel.tab});
  };
  useEffect(() => {
    let saved; try { saved = JSON.parse(readChoice(`workspace.panel:${panelKey}`,'null')); } catch { /* optional */ }
    const tabs = {sources:'project-documents', document:'output'};
    const tab = tabs[saved?.tab] || saved?.tab;
    const valid = value => ['project-documents','attachments','output'].includes(value)
      || (typeof value === 'string' && value.startsWith('comparison-output:'));
    const opened = Array.isArray(saved?.tabs) ? [...new Set(saved.tabs.filter(valid))] : saved ? [valid(tab) ? tab : 'output'] : [];
    setPanel({key:panelKey,open:!!saved?.open && opened.length > 0,tabs:opened,tab:opened.includes(tab) ? tab : opened[0] || 'output'});
  },[panelKey]);
  useEffect(() => {
    const warn = event => { if (dirtyRef.current) { event.preventDefault(); event.returnValue = ''; } };
    window.addEventListener('beforeunload',warn);
    return () => window.removeEventListener('beforeunload',warn);
  },[]);
  useEffect(() => {
    let alive = true;
    api('get', 'models').then(value => {
      if (!alive) return;
      const entries = value?.models || [];
      setModels(entries);
      setExternalGenerators(value?.external_generators || []);
      setJudgeModels(value?.judge_models || []);
      setModel(current => entries.some(item => item.key === current) ? current : value?.default || '');
    }).catch(() => { /* the composer keeps the default until the catalog loads */ });
    return () => { alive = false; };
  }, []);
  useEffect(() => {
    if (!judgeModels.length) return;
    setJudges(current => current.filter(key => judgeModels.some(item => item.key === key && item.available)));
  }, [judgeModels]);
  const chooseComparison = nextMode => {
    setComparisonChoices(current => ({...current, mode: nextMode}));
    rememberChoice('workspace.mode', nextMode || 'single');
  };
  const chooseModel = key => {
    setModel(key);
    chooseComparison(null);
    rememberChoice('workspace.model', key);
  };
  const chooseGenerator = (slot, key) => {
    setComparisonChoices(current => ({...current, [mode]: {...current[mode], [slot]: key}}));
    rememberChoice(`workspace.comparison.${mode}.${slot}`, key);
  };
  const toggleJudge = key => {
    const next = judges.includes(key) ? judges.filter(value => value !== key) : [...judges, key];
    setJudges(next);
    rememberChoice('workspace.judges', JSON.stringify(next));
  };
  const navigation = useRef({project,chat,epoch:0});
  if (navigation.current.chat !== chat || navigation.current.project !== project) navigation.current = {project,chat,epoch:navigation.current.epoch + 1};
  const activitySequence = useRef(0);
  const controlSequence = useRef(0);
  const busy = !!activity && activity.epoch === navigation.current.epoch && !(activity.runId && activity.wasActive && run?.run_id === activity.runId && terminal(run));
  const controlBusy = busy && activity?.runId === run?.run_id;
  function navigationGuard() {
    const epoch = navigation.current.epoch;
    return () => navigation.current.epoch === epoch;
  }
  const pending = useRef(null);
  const preparation = useDocumentPreparation({
    draftId: chat || null,
    projectId: project || null
  });
  async function action(fn, metadata = {}) {
    const id = ++activitySequence.current;
    const current = navigationGuard();
    setActivity({
      id,
      epoch: navigation.current.epoch,
      ...metadata
    });
    setError('');
    try {
      await fn();
    } catch (e) {
      if (current() && (!metadata.isCurrent || metadata.isCurrent())) fail(e);
    } finally {
      setActivity(value => value?.id === id ? null : value);
    }
  }
  useEffect(() => {
    let alive = true,
      timer;
    setContent(null);
    setRun(null);
    setSavedComparisons({});
    setEditing(false);
    setEditor('');
    setSource({});
    setSnapshot(null);
    setQuery('');
    pending.current = null;
    if (chat) {
      const reload = async () => {
        try {
          const v = await api('get', `conversations/${chat}`);
          if (!alive) return;
          setContent(v);
          setRun(v.active_run);
          setError('');
          // A finished comparison releases the active slot. Reload the saved
          // result or a ChatGPT turn that still has a download to recover.
          const saved = !v.active_run && (v.pending_comparison_id
            ? (v.comparisons || []).find(item => item.run_id === v.pending_comparison_id)
            : (v.comparisons || []).find(item => item.status === 'completed' || item.download_retry_available));
          if (saved) {
            try {
              const restored = await api('get', `comparisons/${saved.run_id}`);
              if (alive && restored?.comparison) setRun(restored);
            } catch (e) {
              // Keep the conversation usable when saved comparison details are unavailable.
            }
          }
          // Run polling owns active progress; do not start a second conversation poller.
        } catch (e) {
          if (alive) {
            noteProgressFailure(e);
            timer = setTimeout(reload, 5000);
          }
        }
      };
      reload();
    }
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [project, chat, fail, noteProgressFailure]);
  const savedComparisonIds = (content?.history || []).map(turn =>
    turn.metadata?.comparison_id || turn.metadata?.adopted_comparison_id ||
    ((turn.metadata?.adopted_generator_run_id || (content?.comparisons || []).some(item => item.run_id === turn.run_id))
      ? turn.run_id : null)).filter(Boolean).join(',');
  useEffect(() => {
    let alive = true;
    [...new Set(savedComparisonIds.split(',').filter(Boolean))].forEach(id => {
      api('get', `comparisons/${id}`).then(detail => {
        if (!detail?.comparison) throw new Error('Saved comparison is unavailable.');
        if (alive) setSavedComparisons(values => values[id]?.comparison ? values : {...values, [id]: detail});
      }).catch(() => {
        if (alive) setSavedComparisons(values => values[id]?.comparison ? values : {...values, [id]: {loadError: true}});
      });
    });
    return () => { alive = false; };
  }, [chat, savedComparisonIds]);
  const runId = run?.run_id,
    runState = run?.status,
    comparisonRun = !!run?.comparison;
  const revision = useRef('');
  useEffect(() => {
    if (!runId || terminal({
      status: runState
    })) return;
    let alive = true,
      timer;
    revision.current = '';
    const poll = async () => {
      try {
        const next = comparisonRun
          ? await api('get', `comparisons/${runId}`)
          : await api('get', `runs/${runId}${revision.current ? `?revision=${revision.current}` : ''}`);
        if (!alive) return;
        clearRecoveredProgressError();
        if (!comparisonRun && next.unchanged) {
          timer = setTimeout(poll, RUN_POLL_MS);
          return;
        }
        if (!comparisonRun) revision.current = next.revision || '';
        if (terminal(next)) {
          const v = await api('get', `conversations/${chat}`);
          if (!alive) return;
          if (comparisonRun) setSavedComparisons(values => ({...values, [runId]: next}));
          setContent(v);
          setRun(v.active_run || next);
        } else {
          setRun(next);
          timer = setTimeout(poll, RUN_POLL_MS);
        }
      } catch (e) {
        if (alive) {
          noteProgressFailure(e);
          timer = setTimeout(poll, 5000);
        }
      }
    };
    timer = setTimeout(poll, 1000);
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [runId, runState, comparisonRun, chat, fail, noteProgressFailure, clearRecoveredProgressError]);
  const active = run && !terminal(run);
  const undecidedComparison = !!(run?.comparison && run.ready && ['completed', 'failed'].includes(run.status)
    && run.generators_completed && !run.selection);
  const externalComparison = !!(run?.comparison && isExternalComparison(run));
  const pendingDecision = undecidedComparison && !externalComparison;
  const externalDecisionBlocked = undecidedComparison && externalComparison;
  const outputLocked = pendingDecision || externalDecisionBlocked;
  const selectionBlocked = editing && editor !== markdown;
  async function submit(e) {
    e.preventDefault();
    if (outputLocked || !isComparisonReady({mode, generatorA, generatorB, judges, models, products, judgeModels})) return;
    const origin = chat;
    const stillHere = navigationGuard();
    const sequence = ++controlSequence.current;
    const current = () => stillHere() && controlSequence.current === sequence;
    await action(async () => {
      const catalog = await preparation.refresh();
      if (!current()) return;
      if (preparation.transferring) throw new Error('Wait for uploads to finish.');
      const excluded = catalog.excludedIds || preparation.excludedIds;
      if (catalog.documents.some(doc => doc.status !== 'ready' && doc.status !== 'cancelled' && !excluded.has(doc.document_id))) {
        throw new Error('Wait for preparation or exclude unavailable project documents or attachments.');
      }
      const fingerprint = JSON.stringify([origin, query,
        mode ? [mode, generatorA, generatorB, judges] : model, [...excluded],
        catalog.documents.map(doc => [doc.document_id, doc.generation, doc.artifact_id])]);
      if (pending.current?.fingerprint !== fingerprint) pending.current = {
        fingerprint,
        id: `wf_${uploadId()}`
      };
      const body = {
        query,
        run_id: pending.current.id,
        excludedDocumentIds: [...excluded],
        chatFiles: catalog.documents.filter(doc => doc.scope === 'chat' && doc.status !== 'cancelled' && !excluded.has(doc.document_id)).map(doc => ({
          name: doc.document_id,
          filename: doc.filename
        })),
        promptAttachments: catalog.documents.filter(doc => doc.scope === 'chat' && doc.status !== 'cancelled' && !excluded.has(doc.document_id) && !doc.committed).map(doc => ({
          file_id: doc.document_id,
          filename: doc.filename
        })),
        ...(mode ? {
          generator_models: [generatorA, generatorB],
          judge_models: judges
        } : {
          model_selection: model || undefined
        })
      };
      const value = await api('post', mode ? `conversations/${origin}/comparisons` : `conversations/${origin}/runs`, body);
      if (!current()) return;
      setRun(value);
      preparation.clearExclusions({
        projectId: project,
        draftId: origin
      });
      setQuery('');
      pending.current = null;
      const saved = await api('get', `conversations/${origin}`);
      if (current()) setContent(saved);
    }, {
      isCurrent: current
    });
  }
  async function runAction(verb, data, target = run?.run_id) {
    if (!target) return;
    const origin = chat;
    const stillHere = navigationGuard();
    const sequence = ++controlSequence.current;
    const current = () => stillHere() && controlSequence.current === sequence;
    await action(async () => {
      await api('post', `runs/${target}/${verb}`, data);
      if (!current()) return;
      const saved = await api('get', `conversations/${origin}`);
      const progress = saved.active_run || (await api('get', `runs/${target}`));
      if (!current()) return;
      setContent(saved);
      setRun(progress);
    }, {
      runId: target,
      wasActive: run?.run_id === target && !terminal(run),
      isCurrent: current
    });
  }
  async function comparisonControl(path, data, target = run?.run_id) {
    if (!target) return;
    const stillHere = navigationGuard();
    const sequence = ++controlSequence.current;
    const current = () => stillHere() && controlSequence.current === sequence;
    await action(async () => {
      await api('post', `comparisons/${target}/${path}`, data);
      const next = await api('get', `comparisons/${target}`);
      if (!current()) return;
      setRun(next);
      setSavedComparisons(values => ({...values, [target]: next}));
      if (terminal(next)) {
        const saved = await api('get', `conversations/${chat}`);
        if (current()) setContent(saved);
      }
    }, {
      runId: target,
      wasActive: true,
      isCurrent: current
    });
  }
  const comparisonStop = () => comparisonControl('cancel', {});
  const generatorAction = (generatorId, verb, data = {}, comparisonId) => comparisonControl(`generators/${generatorId}/${verb}`, data, comparisonId);
  const judgeRetryAction = judgeId => comparisonControl(`judges/${judgeId}/retry`, {});
  async function resolveComparison(path, body) {
    if (!run?.comparison) return;
    const target = run.run_id, origin = chat;
    const stillHere = navigationGuard();
    const sequence = ++controlSequence.current;
    const current = () => stillHere() && controlSequence.current === sequence;
    setSelectionBusy(true);
    try {
      await action(async () => {
        await api('post', `comparisons/${target}/${path}`, body);
        if (!current()) return;
        const saved = await api('get', `conversations/${origin}`);
        if (!current()) return;
        setContent(saved);
        const detail = await api('get', `comparisons/${target}`);
        if (current()) {
          setRun(detail);
          setSavedComparisons(values => ({...values, [target]: detail}));
        }
      }, {isCurrent: current});
    } finally {
      setSelectionBusy(false);
    }
  }
  const selectComparison = generatorId => {
    if (selectionBlocked) {
      setError('Finish or discard your Output edits before choosing the final Output.');
      return;
    }
    return resolveComparison('select', {generator_run_id: generatorId});
  };
  const discardComparison = () => resolveComparison('discard', {});
  const openComparisonOutput = (generator, comparisonId = run?.run_id) => {
    if (!comparisonId || !generator) return;
    showPanel(comparisonOutputTab(comparisonId, generator.run_id));
  };
  async function save() {
    if (outputLocked) return;
    const origin = chat;
    const current = navigationGuard();
    const documentId = content.document_id;
    await action(async () => {
      const draft = {
        ...content.document,
        format_version: 2,
        source_format: 'markdown',
        markdown: editor,
        revision_id: null,
        parent_revision_id: content.document.revision_id || null
      };
      const v = await api('patch', `documents/${content.document_id}`, {
        draft,
        expected_version: baseVersion
      });
      if (current()) {
        if (v.document_id !== documentId || v.conversation_id !== origin) {
          throw new Error('The save response belongs to another document or conversation. Your edits have been kept.');
        }
        setContent(c => ({
          ...c,
          document: v.document,
          document_version: v.document_version
        }));
        setEditing(false);
      }
    });
  }
  async function download() {
    await action(async () => {
      await ensureHeaders();
      const r = await axios.post(`${API_URL}workspace/documents/${content.document_id}/download`, {
        format
      }, {
        responseType: 'blob'
      });
      const url = URL.createObjectURL(r.data),
        a = document.createElement('a');
      a.href = url;
      a.download = `Output.${format === 'markdown' ? 'md' : format}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    });
  }
  function attachFiles(destination) {
    uploads.current?.files(destination);
  }
  async function uploadFiles(entries, options) {
    const current = navigationGuard();
    setError('');
    try { await preparation.upload(entries, options); }
    catch (error) { if (current()) fail(error); }
  }
  async function readSource(path, view = panel.tab) {
    const current = navigationGuard();
    await action(async () => { const value = await api('get',path); if (current()) setSource(previous => ({...previous,[view]:{...value,view}})); });
  }
  function openAttachment(id) {
    showPanel('attachments');
    const attachment = preparation.documents.find(doc => doc.scope === 'chat' && doc.document_id === id);
    if (attachment?.status === 'ready') readSource(`sources/${id}/content`, 'attachments');
  }
  async function openTurnOutput(turn) {
    if (!chat || !turn?.metadata?.candidate_id) return;
    const current = navigationGuard();
    await action(async () => {
      const value = await api('get', `conversations/${chat}/turns/${turn.id}/output`);
      if (current()) setSnapshot(value);
    });
  }
  async function removeDocument(document) {
    const current = navigationGuard();
    await action(async () => {
      await preparation.remove(document);
      if (current()) setSource(values => Object.fromEntries(Object.entries(values).filter(([,value]) => value?.id !== document.document_id)));
    });
  }
  const projectDocuments = preparation.documents.filter(doc => doc.scope === 'matter');
  const selectedProject = nav.projects.find(p => String(p.id) === project);
  const title = nav.lists[project]?.find(c => c.id === chat)?.name || content?.name || selectedProject?.name || 'Workspace';
  const keepEditing = () => { const cancel = discard?.cancel; setDiscard(null); cancel?.(); };
  const discardChanges = () => { const proceed = discard?.proceed; dirtyRef.current = false; setEditing(false); setDiscard(null); proceed?.(); };
  const visibleTabs = (panel.tabs || []).filter(tab => !tab.startsWith('comparison-output:') || comparisonOutputs[tab]);
  const inspectorTabs = visibleTabs.length ? visibleTabs : (panel.open && content ? ['output'] : []);
  const activeTab = inspectorTabs.includes(panel.tab) ? panel.tab : (inspectorTabs[0] || 'output');
  return <div style={{'--sidebar-width':`${layout.sidebar}px`,'--inspector-width':`${layout.right}px`}} className={`workspace-shell ${layout.expanded ? 'sidebar-expanded' : 'sidebar-collapsed'} ${panelOpen ? 'with-inspector' : ''}`}>
    <ProjectSidebar navigation={nav} beforeNavigate={beforeNavigate} onSignOut={() => beforeNavigate(onSignOut)} expanded={layout.expanded} onToggle={toggleSidebar}/>
    {layout.expanded && <PanelDivider side="left" value={layout.sidebar} onResize={value => layout.resize('left',value)}/>}
    <main className="workspace-main"><header className="workspace-toolbar"><div className="conversation-heading">{selectedProject && chat && <span>{selectedProject.name}</span>}<h1 tabIndex={-1}>{title}</h1></div><div className="toolbar-actions"><button aria-label="Project documents" title="Project documents" aria-pressed={panelOpen && activeTab === 'project-documents'} disabled={!project} onClick={() => showPanel('project-documents')}><Icon name="folder"/><span>Project documents</span>{projectDocuments.length > 0 && <span className="count-badge">{projectDocuments.length}</span>}</button><button aria-label="Output" title="Output" aria-pressed={panelOpen && activeTab === 'output'} disabled={!content} onClick={() => showPanel('output')}><Icon name="document"/><span>Output</span></button></div></header>
      {panelWanted && !panelOpen && <p className="panel-width-notice" role="status">Widen the window to show the right panel beside the conversation.</p>}
      {error && <p className="workspace-error" role="alert">{error}</p>}
      {nav.notice && <p className="workspace-notice" role="status">{nav.notice}<button type="button" onClick={nav.clearNotice}>Dismiss</button></p>}
      {!content ? <div className="workspace-empty"><span className="empty-mark"><Icon name="document"/></span><h2>{chat ? 'Opening your conversation…' : project ? 'A fresh place to work' : 'Welcome to Workspace'}</h2><p>{chat ? 'Your saved messages and documents will be here shortly.' : 'Create or select a conversation to begin.'}</p>{project && !chat && <button className="primary-button" onClick={() => nav.createChat(project)} disabled={nav.creating[project]}><Icon name="plus"/>New conversation</button>}</div> : <>
        <ConversationView content={content} run={run} comparisons={comparisonDetails} active={active} busy={busy} controlBusy={controlBusy} runAction={runAction} onOpenDocument={() => showPanel('output')} onOpenAttachment={openAttachment} onOpenTurnOutput={openTurnOutput} models={comparisonModels} onComparisonStop={comparisonStop} onGeneratorAction={generatorAction} onJudgeRetry={judgeRetryAction} onOpenOutput={openComparisonOutput} onSelect={selectComparison} onDiscard={discardComparison} selectionBusy={selectionBusy} selectionBlocked={selectionBlocked}/>
        <WorkspaceComposer query={query} onQuery={value => {setQuery(value);pending.current=null;}} onSubmit={submit} onAttach={() => attachFiles('chat')} disabled={!chat} blocked={outputLocked} blockedMessage={externalDecisionBlocked ? 'Discard the failed comparison before sending another message.' : ''} busy={busy} active={active} controlBusy={controlBusy} onStop={() => run?.comparison ? comparisonStop() : runAction('cancel')} preparation={preparation} onPanel={showPanel} onRemove={removeDocument} showPreparationError={!(panelOpen && activeTab !== 'output')} model={model} models={models} onModel={chooseModel} mode={mode} onCompare={chooseComparison} judgeModels={judgeModels} products={products} generatorA={generatorA} generatorB={generatorB} judges={judges} onGenerator={chooseGenerator} onJudges={toggleJudge}/>
      </>}
      <WorkspaceUploads ref={uploads} project={project} chat={chat} documents={preparation.documents} policy={preparation.policy} onError={setError} onUpload={uploadFiles}/>
    </main>
    {panelOpen && <PanelDivider side="right" value={layout.right} onResize={value => layout.resize('right',value)}/> }
    <WorkspaceInspector key={panelKey} open={panelOpen} tabs={inspectorTabs} tab={activeTab} onTab={showPanel} onCloseTab={closeTab} onClose={closePanel} labels={comparisonLabels} comparisonOutputs={comparisonOutputs} models={comparisonModels} editLocked={outputLocked} editLockMessage={externalDecisionBlocked ? 'Discard the failed comparison before editing Output.' : ''} content={content} markdown={markdown} editing={editing} editor={editor} setEditor={setEditor} busy={busy} active={active} onSave={save} onEdit={() => {if (outputLocked) return; setEditor(markdown);setBaseVersion(content.document_version);setEditing(true);}} onDiscard={() => setEditing(false)} format={format} setFormat={setFormat} onDownload={download} preparation={preparation} onAttach={attachFiles} onFolder={() => uploads.current?.folder()} sources={source} onRead={(document,view) => readSource(`sources/${document.document_id}/content`,view)} onCloseSource={view => setSource(values => ({...values,[view]:null}))} onNextSource={value => readSource(`sources/${value.id}/content?start=${value.end}`, value.view)} onRetry={document => action(() => preparation.retry(document))} onRemove={removeDocument}/>
    {snapshot && <Modal title={`Output at this prompt${snapshot.draft_version ? ` · v${snapshot.draft_version}` : ''}`} onClose={() => setSnapshot(null)}>
      <p className="field-help">Read-only snapshot saved when this prompt completed{snapshot.created_at ? ` · ${new Date(snapshot.created_at).toLocaleString()}` : ''}.</p>
      <div className="snapshot-output markdown-body" dangerouslySetInnerHTML={{__html: renderDocumentMarkdown(snapshot.markdown || '')}}/>
      {!snapshot.markdown && <p className="muted">This prompt did not publish a document.</p>}
      <div className="dialog-actions"><button data-autofocus onClick={() => setSnapshot(null)}>Close</button><button onClick={() => {setSnapshot(null); showPanel('output');}}>Current output</button></div>
    </Modal>}
    {discard && <Modal title="Unsaved document changes" onClose={keepEditing}><p>Your document has unsaved changes. Discard them before leaving this conversation?</p><div className="dialog-actions"><button data-autofocus onClick={keepEditing}>Keep editing</button><button className="danger-button" onClick={discardChanges}>Discard changes</button></div></Modal>}
  </div>;
}
