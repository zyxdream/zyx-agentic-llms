import React, {useEffect, useRef, useState} from 'react';
import AgentProgress from './AgentProgress';
import RequestUserInputPanel from './RequestUserInputPanel';
import {renderDocumentMarkdown} from './documentMarkdown';
import {promptAttachments} from './promptAttachments';
import GeneratedFiles from './GeneratedFiles';
import ComparisonView from './ComparisonView';
import CitationAudit from './CitationAudit';
import {draftMarkdown, isExternalComparison, modelLabel} from './comparisonOutput';

function Elapsed({startedAt, fallback}) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  let seconds = fallback;
  if (startedAt) {
    const text = startedAt.endsWith('Z') || /[+-]\d\d:?\d\d$/.test(startedAt) ? startedAt : `${startedAt}Z`;
    const value = Date.parse(text);
    if (!Number.isNaN(value)) seconds = Math.max(0, Math.floor((now - value) / 1000));
  }
  return seconds != null ? <span> · {seconds}s</span> : null;
}

export default function ConversationView({content, run, comparisons = {}, active, busy, controlBusy, runAction, onOpenDocument, onOpenAttachment, onOpenTurnOutput, models, onComparisonStop, onGeneratorAction, onJudgeRetry, onOpenOutput, onSelect, onDiscard, selectionBusy, selectionBlocked}) {
  const viewport = useRef(null), atBottom = useRef(true);
  const current = active ? run?.info?.agent?.current : null;
  const preview = current?.preview || {};
  const previewText = preview.purpose || (preview.questions || []).join(' · ') || preview.label || '';
  const previewTargets = preview.targets?.length
    ? ` · ${preview.targets.slice(0, 2).join(', ')}${preview.targets.length > 2 ? ` +${preview.targets.length - 2}` : ''}`
    : preview.target_count ? ` · ${preview.target_count} file${preview.target_count === 1 ? '' : 's'}` : '';
  const elapsed = current?.elapsed_seconds;
  useEffect(() => { if (atBottom.current && viewport.current) viewport.current.scrollTop = viewport.current.scrollHeight; }, [content, run]);
  useEffect(() => { atBottom.current = true; }, [content?.id]);
  const comparisonIdFor = turn => turn.metadata?.comparison_id || turn.metadata?.adopted_comparison_id ||
    (comparisons[turn.run_id] || turn.metadata?.adopted_generator_run_id ? turn.run_id : null);
  const currentInHistory = content.history.some(turn => comparisonIdFor(turn) === run?.run_id);
  const renderComparison = (comparison, comparisonId, readOnly = false, inlineResultId, allowGeneratorRetry = false) => <ComparisonView run={comparison}
    models={models} readOnly={readOnly} inlineResultId={inlineResultId} allowGeneratorRetry={allowGeneratorRetry}
    controlBusy={controlBusy || (readOnly && (busy || active || !!content.pending_comparison_id))}
    onStop={onComparisonStop} onGeneratorAction={(id, verb, data) => onGeneratorAction(id, verb, data, comparisonId)}
    onJudgeRetry={onJudgeRetry} onOpenOutput={generator => onOpenOutput(generator, comparisonId)}
    onSelect={onSelect} onDiscard={onDiscard} selectionBusy={selectionBusy} selectionBlocked={selectionBlocked}/>;
  return <div ref={viewport} className="conversation-scroll" onScroll={() => {
    const el = viewport.current; atBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight < 100;
  }}><section className="conversation-reading" aria-label="Conversation">
    {!content.history.length && !active && <div className="conversation-welcome"><h2>What’s next?</h2></div>}
    <div className="history">{content.history.map(turn => {
      const comparisonId = comparisonIdFor(turn);
      const comparison = comparisons[comparisonId];
      const productComparison = isExternalComparison(comparison) || isExternalComparison({models: turn.metadata?.comparison_models});
      const chosen = comparison?.generators?.find(generator =>
        generator.run_id === comparison.selection?.generator_run_id);
      const chosenMarkdown = draftMarkdown(chosen?.value?.text);
      const awaitingPublication = !!turn.metadata?.comparison_id;
      const workspace = productComparison ? comparison?.generators?.[0] : null;
      const savedResponse = workspace?.status === 'completed' ? workspace.value?.response : turn.response;
      const latestFailedProduct = productComparison && comparison?.status === 'failed' && turn === content.history.at(-1);
      const loadingComparison = <p role="status">{comparison?.loadError ? 'Saved comparison details could not be loaded.' : 'Loading saved comparison…'}</p>;
      return <article className="conversation-turn" key={turn.id}>
      <div className="user-bubble"><h3 className="sr-only">You</h3><p className="user-message">{turn.query}</p>{promptAttachments(turn.metadata).length > 0 && <div className="message-attachments" aria-label="Message attachments">{promptAttachments(turn.metadata).map((file, index) => <button key={`${file.id}:${index}`} title={file.name} disabled={!file.id} onClick={() => onOpenAttachment(file.id)}>{file.name}</button>)}</div>}</div>
      {awaitingPublication && <>
        {savedResponse && <div className="assistant-message"><h3>Workspace result</h3><div className="markdown-body" dangerouslySetInnerHTML={{__html: renderDocumentMarkdown(savedResponse)}}/><CitationAudit review={workspace?.value?.citation_review || turn.metadata?.citation_review}/></div>}
        {comparison?.comparison ? renderComparison(comparison, comparisonId, comparisonId !== run?.run_id, workspace?.run_id, latestFailedProduct) : loadingComparison}
      </>}
      {comparisonId && !awaitingPublication && <details className="comparison-history"><summary>{productComparison ? 'Comparing products' : 'Comparing models'}{chosen ? ` · Final Output: ${modelLabel(models, chosen.model)}` : ''}</summary>
        {comparison?.comparison
          ? <ComparisonView run={comparison} models={models} readOnly onOpenOutput={generator => onOpenOutput(generator, comparisonId)}/>
          : loadingComparison}
      </details>}
      {!awaitingPublication && <div className="assistant-message"><h3>{comparisonId ? 'Final response' : 'Workspace'}</h3><div className="markdown-body" dangerouslySetInnerHTML={{__html: renderDocumentMarkdown(turn.response || turn.status || 'Working…')}}/>
        <CitationAudit review={turn.metadata?.citation_review}/>
        {chosenMarkdown && <section className="comparison-final-output" aria-label="Final Output preview"><h4>Final Output{turn.metadata?.draft_version ? ` · v${turn.metadata.draft_version}` : ''}</h4><div className="markdown-body" dangerouslySetInnerHTML={{__html: renderDocumentMarkdown(chosenMarkdown)}}/></section>}
        {turn.metadata?.candidate_id && <button className="subtle-button turn-output" onClick={() => onOpenTurnOutput(turn)}>{comparisonId ? 'Open Output' : 'Output at this prompt'}{turn.metadata.draft_version ? ` · v${turn.metadata.draft_version}` : ''}</button>}
        <GeneratedFiles runId={turn.metadata?.output_run_id || turn.run_id} files={turn.metadata?.output_files} scope={`${content.id}:${turn.id}`}/>
        {turn.run_id && <><AgentProgress workflowId={turn.metadata?.output_run_id || turn.run_id} draftId={content.document_id}/>{['failed','cancelled'].includes(turn.status) && !active && <button className="subtle-button" disabled={busy} onClick={() => runAction('retry', undefined, turn.run_id)}>Retry request</button>}</>}
      </div>}
    </article>;})}</div>
    {run?.comparison && !currentInHistory && renderComparison(run, run.run_id)}
    {active && !run?.comparison && <section className="run-status" role="status"><div className="run-status-heading"><span className="working-dot"/><p>{run.info?.status || 'Working on your request…'}<Elapsed startedAt={current?.started_at} fallback={elapsed}/></p></div>{previewText && <p className="run-preview">{previewText}{previewTargets}</p>}{current?.live?.text && <p className="run-live">{current.live.text}</p>}<AgentProgress workflowId={run.run_id} draftId={content.document_id} value={run.info?.agent}/></section>}
    {run?.status === 'awaiting_user_confirmation' && !run?.comparison && <RequestUserInputPanel key={run.run_id} request={run.value?.confirmation || run.value || {}} loading={controlBusy} onSubmit={decision => runAction('confirm', {decision})} onCancel={() => runAction('cancel')}/>}
    {!!(content.document?.markdown || content.document?.sections?.length) && <button className="document-shortcut" onClick={onOpenDocument}>Open output <span aria-hidden="true">↗</span></button>}
  </section></div>;
}
