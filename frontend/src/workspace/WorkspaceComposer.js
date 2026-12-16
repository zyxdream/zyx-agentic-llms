import React, {useEffect, useLayoutEffect, useRef, useState} from 'react';
import {Icon, IconButton} from './WorkspaceUI';

function optionHint(item) {
  if (!item.available) return 'key not configured';
  if (item.provider === 'chatgpt-web') return 'web agent';
  return item.provider === 'openai' ? 'Default' : item.provider;
}

function ModelSelect({model, models, onModel, disabled, compare = false, onCompare, label, placeholder, menuLabel = 'Choose model', externalModels = []}) {
  const [open, setOpen] = useState(false);
  const ref = useRef(null);
  useEffect(() => {
    if (!open) return undefined;
    const onPointer = event => {
      if (ref.current && !ref.current.contains(event.target)) setOpen(false);
    };
    const onKey = event => {
      if (event.key === 'Escape') setOpen(false);
    };
    document.addEventListener('mousedown', onPointer);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onPointer);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);
  const current = models.find(item => item.key === model) || (placeholder ? null : models[0]);
  if (!compare && !current && !placeholder) return null;
  const available = [...models, ...externalModels].filter(item => item.available).length;
  return <div className="model-select" ref={ref}>
    {label && <span className="model-field-label">{label}</span>}
    <button type="button" className="model-button" aria-haspopup="listbox" aria-expanded={open} aria-label={`Model: ${compare ? 'Compare models' : current?.label || placeholder}`} title={`Model: ${compare ? 'Compare models' : current?.label || placeholder}`} disabled={disabled} onClick={() => setOpen(value => !value)}>
      <span className="model-name">{compare ? 'Compare models' : current?.label || placeholder}</span><Icon name="chevron" className="model-chevron"/>
    </button>
    {open && <div className="model-menu" role="listbox" aria-label={menuLabel}>
      {models.map(item => <button type="button" key={item.key} role="option" aria-selected={!compare && item.key === current?.key} className="model-option" disabled={!item.available} onClick={() => {
        onModel(item.key);
        setOpen(false);
      }} title={item.available ? item.label : `${item.label} is unavailable: its provider key is not configured.`}>
        <span className="model-option-label">{item.label}</span>
        <small>{optionHint(item)}</small>
        {!compare && item.key === current?.key && <span className="model-check" aria-hidden="true">✓</span>}
      </button>)}
      {onCompare && <>
        <div className="model-divider" role="separator"/>
        <button type="button" role="option" aria-selected={compare} className="model-option" disabled={disabled || available < 2} onClick={() => {
          onCompare();
          setOpen(false);
        }} title={available < 2 ? 'Two available models are required for a comparison.' : 'Run two models independently and compare the results.'}>
          <span className="model-option-label">Compare two models…</span>
          <small>{available < 2 ? 'needs two available models' : 'independent results'}</small>
          {compare && <span className="model-check" aria-hidden="true">✓</span>}
        </button>
      </>}
    </div>}
  </div>;
}

function ComparisonPicker({models, externalGenerators = [], judgeModels, generatorA, generatorB, judges, onGenerator, onJudges, disabled}) {
  const same = generatorA && generatorB && generatorA === generatorB;
  const missingModels = !generatorA || !generatorB;
  const externalSelected = generatorB === 'chatgpt-web';
  const externalAsA = externalGenerators.some(item => item.key === generatorA);
  const resultBModels = [...models, ...externalGenerators];
  return <section className="comparison-picker" aria-label="Compare two models">
    <div className="comparison-picker-heading"><strong>Compare two models</strong><span>{externalSelected ? 'Result A is adopted automatically when both finish; ChatGPT (Web) results remain advisory.' : 'Both receive the same request and documents. Results stay out of Output until you adopt one.'}</span></div>
    <div className="comparison-fields">
      <ModelSelect label="Result A" menuLabel="Choose Result A model" model={generatorA} models={models} placeholder="Select model" onModel={key => onGenerator('a', key)} disabled={disabled}/>
      <ModelSelect label="Result B" menuLabel="Choose Result B model" model={generatorB} models={resultBModels} placeholder="Select model" onModel={key => onGenerator('b', key)} disabled={disabled}/>
    </div>
    {externalSelected && <p className="field-help">ChatGPT (Web) runs in your dedicated Chrome window. Launch it and sign in to ChatGPT there first.</p>}
    <fieldset className="judge-picker">
      <legend>Judges</legend>
      <p className="field-help">Choose one or more judge models. Multiple judges produce independent verdicts.</p>
      {judgeModels.length > 0 ? <div className="judge-options">{judgeModels.map(item => <label key={item.key} className={`judge-option${item.available ? '' : ' unavailable'}`}>
        <input type="checkbox" checked={judges.includes(item.key)} disabled={disabled || !item.available} onChange={() => onJudges(item.key)}/>
        <span>{item.label}</span>
        {!item.available && <small>key not configured</small>}
      </label>)}</div> : <p className="field-help">No judge models are configured.</p>}
    </fieldset>
    {missingModels && <p className="comparison-validation" role="status">Choose two models to compare.</p>}
    {externalAsA && <p className="comparison-validation" role="alert">Choose ChatGPT (Web) as Result B alongside one of our models as Result A.</p>}
    {same && <p className="comparison-validation" role="alert">Choose two different models.</p>}
    {!judges.length && <p className="comparison-validation" role="status">Choose at least one judge.</p>}
  </section>;
}

export default function WorkspaceComposer({
  query, onQuery, onSubmit, onAttach, disabled, blocked = false, busy, active, controlBusy, onStop, preparation, onPanel, onRemove,
  showPreparationError = true, model, models = [], onModel, blockedMessage = '',
  compare = false, onCompare, judgeModels = [], externalGenerators = [], generatorA = '', generatorB = '', judges = [],
  onGenerator = () => {}, onJudges = () => {}
}) {
  const ref = useRef(null);
  useLayoutEffect(() => { if (ref.current) { ref.current.style.height = 'auto'; ref.current.style.height = `${Math.min(ref.current.scrollHeight || 58, 180)}px`; } }, [query]);
  const unavailable = preparation.documents.filter(d => d.status !== 'ready' && d.status !== 'cancelled' && !preparation.excludedIds.has(d.document_id));
  const staged = preparation.documents.filter(d => d.status !== 'cancelled' && !d.committed && d.scope === 'chat');
  const attachments = preparation.documents.filter(d => d.status !== 'cancelled' && d.scope === 'chat');
  const projectUnavailable = unavailable.filter(d => d.scope === 'matter');
  const attachmentUnavailable = unavailable.filter(d => d.scope === 'chat');
  const externalAsA = externalGenerators.some(item => item.key === generatorA);
  const comparisonReady = !compare || (generatorA && generatorB && !externalAsA && generatorA !== generatorB && judges.length > 0);
  const canSend = !disabled && !blocked && !busy && !!query.trim() && !preparation.blocked && comparisonReady;
  return <div className="composer-dock"><div className="composer-container">
    {preparation.error && showPreparationError && <p className="composer-notice" role="alert">{preparation.error} <button onClick={() => onPanel('project-documents')}>Project documents</button> · <button onClick={() => onPanel('attachments')}>Attachments</button></p>}
    <div className="composer-notice" aria-live="polite">
      {blocked && <p role="status">{blockedMessage || 'Choose the final Output or discard this comparison before sending another message.'}</p>}
      {preparation.transferring > 0 && <p>Uploading files…</p>}
      {[[projectUnavailable,'project document','project-documents'],[attachmentUnavailable,'attachment','attachments']].map(([files, label, view]) => files.length > 0 && <p key={view}>{files.length} {label}{files.length === 1 ? '' : 's'} not ready. Wait, retry, or exclude. <button onClick={() => onPanel(view)}>View {view === 'attachments' ? 'attachments' : 'project documents'}</button></p>)}
      {preparation.blocked && !preparation.transferring && !unavailable.length && !preparation.error && <p>Loading file status…</p>}
    </div>
    {staged.length > 0 && <div className="attachment-chips">{staged.slice(0,3).map(d => <div className="attachment-chip" key={d.document_id}><button onClick={() => onPanel('attachments')} title={`${d.filename} — ${d.status}`}>{d.filename}<span>{d.status}</span></button><IconButton icon="close" label={`Remove attachment ${d.filename}`} disabled={busy || active} onClick={() => onRemove(d)}/></div>)}{staged.length > 3 && <button onClick={() => onPanel('attachments')}>+{staged.length - 3} more</button>}</div>}
    {compare && <ComparisonPicker models={models} externalGenerators={externalGenerators} judgeModels={judgeModels} generatorA={generatorA} generatorB={generatorB} judges={judges} onGenerator={onGenerator} onJudges={onJudges} disabled={disabled || busy || active || blocked}/>}
    <form className="workspace-composer" onSubmit={onSubmit}>
      <label className="sr-only" htmlFor="workspace-message">Message</label><textarea id="workspace-message" ref={ref} rows={2} aria-label="Message" value={query} onChange={event => onQuery(event.target.value)} disabled={disabled} placeholder="Message Workspace…" onKeyDown={event => {
        if (event.key === 'Enter' && event.shiftKey && !event.ctrlKey && !event.altKey && !event.metaKey && !event.nativeEvent.isComposing && event.nativeEvent.keyCode !== 229) { event.preventDefault(); if (!active && canSend) event.currentTarget.form.requestSubmit(); }
      }}/>
      <div className="composer-tools"><div className="composer-options"><IconButton label="Attach files" icon="attach" disabled={disabled || active || blocked} onClick={onAttach}/>
      {attachments.length > 0 && <button className="exclusion-count" type="button" aria-label="Attachments" onClick={() => onPanel('attachments')}>Attachments <span>{attachments.length}</span></button>}
      {preparation.excludedIds.size > 0 && <span className="exclusion-count">{preparation.excludedIds.size} excluded</span>}</div>
      <div className="composer-actions">
      {models.length > 0 && <ModelSelect model={model} models={models} externalModels={externalGenerators} onModel={onModel} disabled={disabled || busy || active || blocked} compare={compare} onCompare={onCompare}/>}
      {active ? <button type="button" className="send-button" disabled={controlBusy} aria-label="Cancel request" title="Stop request" onClick={onStop}><Icon name="stop"/></button> : <div className="send-control"><button className="send-button" disabled={!canSend} aria-label="Send" aria-keyshortcuts="Shift+Enter" title="Send (Shift+Enter)"><Icon name="send"/></button><span className="send-shortcut">shift+enter</span></div>}
      </div>
      </div>
    </form>
  </div></div>;
}
