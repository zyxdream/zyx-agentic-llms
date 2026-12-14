import React, {useEffect, useRef, useState} from 'react';
import AgentProgress from './AgentProgress';
import RequestUserInputPanel from './RequestUserInputPanel';
import {renderDocumentMarkdown} from './documentMarkdown';
import {promptAttachments} from './promptAttachments';
import GeneratedFiles from './GeneratedFiles';
import ComparisonView from './ComparisonView';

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

export default function ConversationView({content, run, active, busy, controlBusy, runAction, onOpenDocument, onOpenAttachment, onOpenTurnOutput, models, onComparisonStop, onGeneratorAction, onJudgeRetry, onOpenOutput, onSelect, onDiscard, selectionBusy, selectionBlocked}) {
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
  return <div ref={viewport} className="conversation-scroll" onScroll={() => {
    const el = viewport.current; atBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight < 100;
  }}><section className="conversation-reading" aria-label="Conversation">
    {!content.history.length && !active && <div className="conversation-welcome"><h2>What’s next?</h2></div>}
    <div className="history">{content.history.map(turn => <article className="conversation-turn" key={turn.id}>
      <div className="user-bubble"><h3 className="sr-only">You</h3><p className="user-message">{turn.query}</p>{promptAttachments(turn.metadata).length > 0 && <div className="message-attachments" aria-label="Message attachments">{promptAttachments(turn.metadata).map((file, index) => <button key={`${file.id}:${index}`} title={file.name} disabled={!file.id} onClick={() => onOpenAttachment(file.id)}>{file.name}</button>)}</div>}</div>
      <div className="assistant-message"><h3>Workspace</h3><div className="markdown-body" dangerouslySetInnerHTML={{__html: renderDocumentMarkdown(turn.response || turn.status || 'Working…')}}/>
        {turn.metadata?.candidate_id && <button className="subtle-button turn-output" onClick={() => onOpenTurnOutput(turn)}>Output at this prompt{turn.metadata.draft_version ? ` · v${turn.metadata.draft_version}` : ''}</button>}
        <GeneratedFiles runId={turn.metadata?.output_run_id || turn.run_id} files={turn.metadata?.output_files} scope={`${content.id}:${turn.id}`}/>
        {turn.run_id && <><AgentProgress workflowId={turn.metadata?.output_run_id || turn.run_id} draftId={content.document_id}/>{['failed','cancelled'].includes(turn.status) && !active && <button className="subtle-button" disabled={busy} onClick={() => runAction('retry', undefined, turn.run_id)}>Retry request</button>}</>}
      </div>
    </article>)}</div>
    {run?.comparison && <ComparisonView run={run} models={models} controlBusy={controlBusy} onStop={onComparisonStop} onGeneratorAction={onGeneratorAction} onJudgeRetry={onJudgeRetry} onOpenOutput={onOpenOutput} onSelect={onSelect} onDiscard={onDiscard} selectionBusy={selectionBusy} selectionBlocked={selectionBlocked}/>}
    {active && !run?.comparison && <section className="run-status" role="status"><div className="run-status-heading"><span className="working-dot"/><p>{run.info?.status || 'Working on your request…'}<Elapsed startedAt={current?.started_at} fallback={elapsed}/></p></div>{previewText && <p className="run-preview">{previewText}{previewTargets}</p>}{current?.live?.text && <p className="run-live">{current.live.text}</p>}<AgentProgress workflowId={run.run_id} draftId={content.document_id} value={run.info?.agent}/></section>}
    {run?.status === 'awaiting_user_confirmation' && !run?.comparison && <RequestUserInputPanel key={run.run_id} request={run.value?.confirmation || run.value || {}} loading={controlBusy} onSubmit={decision => runAction('confirm', {decision})} onCancel={() => runAction('cancel')}/>}
    {!!(content.document?.markdown || content.document?.sections?.length) && <button className="document-shortcut" onClick={onOpenDocument}>Open output <span aria-hidden="true">↗</span></button>}
  </section></div>;
}
