import React from 'react';
import AgentProgress from './AgentProgress';
import RequestUserInputPanel from './RequestUserInputPanel';
import GeneratedFiles from './GeneratedFiles';
import {renderDocumentMarkdown} from './documentMarkdown';

const STATUS = {
  pending: 'Queued',
  preparing: 'Preparing',
  running: 'Running',
  awaiting_user_confirmation: 'Waiting for an answer',
  completed: 'Complete',
  failed: 'Failed',
  cancelled: 'Cancelled'
};

function modelLabel(models, value) {
  const key = value && typeof value === 'object' ? value.key : value;
  return (value && typeof value === 'object' ? value.label : null)
    || models.find(item => item.key === key)?.label
    || key
    || (value && typeof value === 'object' ? value.model : null)
    || 'Model';
}

function judgeLabel(judge) {
  if (judge.model && typeof judge.model === 'object') return judge.model.label || judge.model.key || judge.run_id;
  return typeof judge.model === 'string' ? judge.model : judge.run_id;
}

function verdictFor(judge, generators, models) {
  const calls = judge.calls || [];
  const call = calls.find(item => item.scope === 'combined' && item.state === 'ready')
    || calls.find(item => item.state === 'ready');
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
  return {call, result, preference};
}

export default function ComparisonView({
  run, models = [], controlBusy, onStop, onGeneratorAction, onJudgeRetry
}) {
  const generators = run.generators || [];
  const judges = run.judges || [];
  return <section className="comparison-view" aria-label="Model comparison">
    <div className="comparison-heading">
      <div><h3>Comparing models</h3><p className="comparison-overall">{STATUS[run.status] || run.status}</p></div>
      {!run.ready && <button type="button" className="subtle-button" disabled={controlBusy} onClick={onStop}>Stop comparison</button>}
    </div>
    <div className="comparison-generators">{generators.map(generator => <article className="comparison-card" key={generator.run_id}>
      <header>
        <h4>{modelLabel(models, generator.model)}</h4>
        <span className={`comparison-status status-${generator.status}`}>{STATUS[generator.status] || generator.status}</span>
      </header>
      {generator.status === 'failed' && <button type="button" className="subtle-button" disabled={controlBusy} onClick={() => onGeneratorAction(generator.run_id, 'retry')}>Retry {modelLabel(models, generator.model)}</button>}
      {generator.status === 'awaiting_user_confirmation' && <RequestUserInputPanel key={generator.run_id} request={generator.value?.confirmation || generator.value || {}} loading={controlBusy} onSubmit={decision => onGeneratorAction(generator.run_id, 'confirm', {decision})} onCancel={onStop}/>}
      {generator.status === 'completed' && generator.value && <details className="comparison-result">
        <summary>{modelLabel(models, generator.model)} result</summary>
        <div className="markdown-body" dangerouslySetInnerHTML={{__html: renderDocumentMarkdown(generator.value.response || '')}}/>
        <GeneratedFiles runId={generator.run_id} files={generator.value.output_files} scope={`${run.run_id}:${generator.run_id}`}/>
      </details>}
      <AgentProgress workflowId={generator.run_id}/>
    </article>)}</div>
    {judges.length > 0 && <div className="comparison-judges">
      <h4>Judges</h4>
      {judges.map(judge => {
        const verdict = verdictFor(judge, generators, models);
        return <article className="comparison-judge" key={judge.run_id}>
          <header><strong>{judgeLabel(judge)}</strong><span className={`comparison-status status-${judge.status}`}>{STATUS[judge.status] || judge.status}</span></header>
          {judge.error && <p className="comparison-error" role="alert">{judge.error}</p>}
          {judge.partial && <p className="comparison-detail">Some judge calls did not complete.</p>}
          {verdict && <div className="comparison-verdict">
            <p><strong>{verdict.preference}</strong>{verdict.result.difference_tier ? ` · ${String(verdict.result.difference_tier).replaceAll('_', ' ')}` : ''}{verdict.call.scope !== 'combined' ? ` · ${verdict.call.scope} scope` : ''}</p>
            {verdict.result.explanation && <p>{verdict.result.explanation}</p>}
            {!!(verdict.result.remaining_issues || []).length && <ul>{verdict.result.remaining_issues.map((issue, index) => <li key={index}>{issue}</li>)}</ul>}
          </div>}
          {!!(judge.order_disagreement || []).length && <p className="comparison-error">Order disagreement: {judge.order_disagreement.join(', ')}</p>}
          {judge.response_output_disagreement && <p className="comparison-error">Response and output scopes disagree.</p>}
          {judge.status === 'failed' && <button type="button" className="subtle-button" disabled={controlBusy} onClick={() => onJudgeRetry(judge.run_id)}>Retry judge</button>}
        </article>;
      })}
    </div>}
  </section>;
}
