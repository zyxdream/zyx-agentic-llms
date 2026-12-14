import React, {useEffect, useState} from 'react';
import AgentProgress from './AgentProgress';
import RequestUserInputPanel from './RequestUserInputPanel';
import {renderDocumentMarkdown} from './documentMarkdown';
import {modelLabel} from './comparisonOutput';

const STATUS = {
  pending: 'Queued',
  preparing: 'Preparing',
  running: 'Running',
  awaiting_user_confirmation: 'Waiting for an answer',
  completed: 'Complete',
  failed: 'Failed',
  cancelled: 'Cancelled'
};

function judgeLabel(judge) {
  if (judge.model && typeof judge.model === 'object') return judge.model.label || judge.model.key || judge.run_id;
  return typeof judge.model === 'string' ? judge.model : judge.run_id;
}

function verdictFor(call, generators, models) {
  const result = call?.result;
  if (!result) return null;
  const choice = result.choice;
  const generatorId = (choice === 'A' || choice === 'B') && call.mapping ? call.mapping[choice] : null;
  const generator = generators.find(item => item.run_id === generatorId);
  const preference = generatorId
    ? modelLabel(models, generator?.model)
    : choice === 'tie' ? 'Tie'
      : choice === 'insufficient_evidence' ? 'Insufficient evidence'
        : choice;
  return {result, preference};
}

function callDetail(call) {
  const parts = [];
  if (typeof call.tokens === 'number' && typeof call.budget === 'number') {
    parts.push(`${call.tokens.toLocaleString()} / ${call.budget.toLocaleString()} input tokens`);
  }
  if (call.reverse) parts.push('reversed order');
  return parts.join(' · ');
}

export default function ComparisonView({
  run, models = [], controlBusy, onStop, onGeneratorAction, onJudgeRetry,
  onOpenOutput, onSelect, onDiscard, selectionBusy = false, selectionBlocked = false, readOnly = false
}) {
  const generators = run.generators || [];
  const judges = run.judges || [];
  const completed = generators.filter(generator => generator.status === 'completed');
  const completedIds = completed.map(generator => generator.run_id).join(',');
  const firstCompleted = completed[0]?.run_id || '';
  const [choice, setChoice] = useState('');
  useEffect(() => {
    setChoice(run.selection?.generator_run_id || firstCompleted);
  }, [run.run_id, run.selection, completedIds, firstCompleted]);
  const selected = run.selection?.kind === 'adopted' ? run.selection.generator_run_id : '';
  return <section className="comparison-view" aria-label="Model comparison">
    <div className="comparison-heading">
      <div><h3>Comparing models</h3><p className="comparison-overall">{STATUS[run.status] || run.status}</p></div>
      {!readOnly && !run.ready && <button type="button" className="subtle-button" disabled={controlBusy} onClick={onStop}>Stop comparison</button>}
    </div>
    {!readOnly && run.generators_completed && completed.length === 2 && run.ready && ['completed', 'failed'].includes(run.status) && !run.selection && <section className="comparison-decision" aria-label="Final Output choice">
      <h4>Choose the final Output</h4>
      <p className="comparison-detail">This comparison is unfinished until you choose one result.</p>
      <div className="comparison-choices">{completed.map(generator => <label key={generator.run_id} className="comparison-choice">
        <input type="radio" name={`comparison-choice-${run.run_id}`} checked={choice === generator.run_id} disabled={selectionBusy} onChange={() => setChoice(generator.run_id)}/>
        <span>{modelLabel(models, generator.model)}</span>
        <small>{generator.value?.text ? 'Output and response' : 'Response only'}</small>
      </label>)}</div>
      {selectionBlocked && <p className="comparison-error" role="status">Finish or discard your Output edits before choosing the final Output.</p>}
      <div className="dialog-actions"><button type="button" className="primary-button" disabled={selectionBusy || selectionBlocked || !choice} onClick={() => onSelect?.(choice)}>Use this Output</button><button type="button" className="subtle-button" disabled={selectionBusy} onClick={() => onDiscard?.()}>Discard comparison</button></div>
    </section>}
    {run.selection?.kind === 'adopted' && <p className="comparison-final" role="status">Final Output: {modelLabel(models, completed.find(generator => generator.run_id === selected)?.model || selected)}</p>}
    {run.selection?.kind === 'discarded' && <p className="comparison-final" role="status">Comparison discarded. Output is unchanged.</p>}
    <div className="comparison-generators">{generators.map(generator => <article className={`comparison-card${selected === generator.run_id ? ' comparison-selected' : ''}`} key={generator.run_id}>
      <header>
        <h4>{modelLabel(models, generator.model)}</h4>
        <span className={`comparison-status status-${generator.status}`}>{STATUS[generator.status] || generator.status}</span>
      </header>
      {selected === generator.run_id && <p className="comparison-final" role="status">Final Output chosen</p>}
      {!readOnly && generator.status === 'failed' && <button type="button" className="subtle-button" disabled={controlBusy} onClick={() => onGeneratorAction(generator.run_id, 'retry')}>Retry {modelLabel(models, generator.model)}</button>}
      {!readOnly && generator.status === 'awaiting_user_confirmation' && <RequestUserInputPanel key={generator.run_id} request={generator.value?.confirmation || generator.value || {}} loading={controlBusy} onSubmit={decision => onGeneratorAction(generator.run_id, 'confirm', {decision})} onCancel={onStop}/>}
      {generator.status === 'completed' && generator.value && <details className="comparison-result">
        <summary>{modelLabel(models, generator.model)} result</summary>
        <div className="markdown-body" dangerouslySetInnerHTML={{__html: renderDocumentMarkdown(generator.value.response || '')}}/>
      </details>}
      {generator.status === 'completed' && generator.value && <button type="button" className="subtle-button comparison-open-output" onClick={() => onOpenOutput?.(generator)}>{modelLabel(models, generator.model)} Output</button>}
      <AgentProgress workflowId={generator.run_id}/>
    </article>)}</div>
    {judges.length > 0 && <div className="comparison-judges">
      <h4>Judges</h4>
      {judges.map(judge => {
        const calls = judge.calls || [];
        return <article className="comparison-judge" key={judge.run_id}>
          <header><strong>{judgeLabel(judge)}</strong><span className={`comparison-status status-${judge.status}`}>{STATUS[judge.status] || judge.status}</span></header>
          {judge.error && <p className="comparison-error" role="alert">{judge.error}</p>}
          {judge.partial && <p className="comparison-detail">Some judge calls did not complete.</p>}
          {!!calls.length && <div className="comparison-calls" aria-label="Judge calls">
            <h5>Judge calls</h5>
            {calls.map((call, index) => {
              const verdict = verdictFor(call, generators, models);
              const detail = callDetail(call);
              return <section className="comparison-call" key={call.call_id || `${call.scope}-${index}`}>
                <header>
                  <strong>{call.scope === 'combined' ? 'Combined' : call.scope === 'output' ? 'Output' : 'Response'}{call.reverse ? ' (reversed)' : ''}</strong>
                  <span className={`comparison-status status-${call.state}`}>{STATUS[call.state] || call.state}</span>
                </header>
                {detail && <p className="comparison-detail">{detail}</p>}
                {verdict && <div className="comparison-verdict">
                  <p><strong>{verdict.preference}</strong>{verdict.result.difference_tier ? ` · ${String(verdict.result.difference_tier).replaceAll('_', ' ')}` : ''}{call.scope !== 'combined' ? ` · ${call.scope} scope` : ''}</p>
                  {verdict.result.explanation && <p>{verdict.result.explanation}</p>}
                  {!!(verdict.result.remaining_issues || []).length && <ul>{verdict.result.remaining_issues.map((issue, issueIndex) => <li key={issueIndex}>{issue}</li>)}</ul>}
                </div>}
                {call.error && <p className="comparison-error" role="alert">{call.error}{call.failure_type ? ` (${String(call.failure_type).replaceAll('_', ' ')})` : ''}</p>}
              </section>;
            })}
          </div>}
          {!!(judge.order_disagreement || []).length && <p className="comparison-error">Order disagreement: {judge.order_disagreement.join(', ')}</p>}
          {judge.response_output_disagreement && <p className="comparison-error">Response and output scopes disagree.</p>}
          {!readOnly && judge.status === 'failed' && <button type="button" className="subtle-button" disabled={controlBusy} onClick={() => onJudgeRetry(judge.run_id)}>Retry judge</button>}
        </article>;
      })}
    </div>}
  </section>;
}
