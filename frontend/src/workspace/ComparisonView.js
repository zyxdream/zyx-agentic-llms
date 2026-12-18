import React, {useEffect, useState} from 'react';
import AgentProgress from './AgentProgress';
import GeneratedFiles from './GeneratedFiles';
import RequestUserInputPanel from './RequestUserInputPanel';
import CitationAudit from './CitationAudit';
import {renderDocumentMarkdown} from './documentMarkdown';
import {comparisonGeneratedFiles, isExternalComparison, modelLabel} from './comparisonOutput';

const STATUS = {
  pending: 'Queued',
  preparing: 'Preparing',
  running: 'Running',
  awaiting_user_confirmation: 'Waiting for an answer',
  completed: 'Complete',
  failed: 'Failed',
  cancelled: 'Cancelled',
  superseded: 'Superseded'
};

function omittedSummary(fallback, generators, models) {
  return (fallback?.omitted || []).map(item => {
    const generator = generators.find(value => value.run_id === item.generator_run_id);
    const label = generator ? modelLabel(models, generator.model) : `Candidate ${item.label || ''}`.trim();
    const parts = [];
    if (item.output_omitted) parts.push(item.output_title ? `Output “${item.output_title}”` : 'Output');
    if ((item.generated_files_omitted || []).length) parts.push(`files: ${item.generated_files_omitted.join(', ')}`);
    return parts.length ? `${label} — ${parts.join('; ')}` : null;
  }).filter(Boolean);
}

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

function candidateLabels(call, generators, models) {
  const labels = {};
  for (const letter of ['A', 'B']) {
    const generator = generators.find(item => item.run_id === call?.mapping?.[letter]);
    if (generator) labels[letter] = modelLabel(models, generator.model);
  }
  return labels;
}

function relabelText(text, labels) {
  if (typeof text !== 'string') return '';
  return text.replace(/\b(candidate)\s+([AB])\b/gi, (match, _word, key) =>
    labels[key] ? labels[key] : match);
}

function callDetail(call) {
  const parts = [];
  if (typeof call.tokens === 'number' && typeof call.budget === 'number') {
    parts.push(`${call.tokens.toLocaleString()} / ${call.budget.toLocaleString()} input tokens`);
  }
  if (call.reverse) parts.push('reversed order');
  if (call.fallback) parts.push('final responses only');
  return parts.join(' · ');
}

const DIFFERENCES = {
  identical: ['Identical', 'The same substantive content and result, with only trivial variation.'],
  very_similar: ['Very similar', 'The same core conclusions and facts, with minor secondary differences.'],
  moderately_different: ['Moderately different', 'Noticeable differences in coverage, emphasis or organization.'],
  significantly_different: ['Significantly different', 'Material differences in facts, conclusions, reasoning or completeness.']
};

function differenceLabel(tier) {
  return DIFFERENCES[tier]?.[0] || String(tier || 'Not provided').replaceAll('_', ' ');
}

export default function ComparisonView({
  run, models = [], controlBusy, onStop, onGeneratorAction, onJudgeRetry,
  onOpenOutput, onSelect, onDiscard, selectionBusy = false, selectionBlocked = false, readOnly = false,
  allowGeneratorRetry = false, inlineResultId
}) {
  const generators = run.generators || [];
  const judges = run.judges || [];
  const completed = generators.filter(generator => generator.status === 'completed');
  const completedIds = completed.map(generator => generator.run_id).join(',');
  const firstCompleted = completed[0]?.run_id || '';
  const externalComparison = isExternalComparison(run);
  const [choice, setChoice] = useState('');
  useEffect(() => {
    setChoice(run.selection?.generator_run_id || firstCompleted);
  }, [run.run_id, run.selection, completedIds, firstCompleted]);
  const selected = run.selection?.kind === 'adopted' ? run.selection.generator_run_id : '';
  const externalNoSelection = externalComparison && completed.length === 2 && run.generators_completed
    && run.ready && ['completed', 'failed'].includes(run.status) && !run.selection;
  return <section className="comparison-view" aria-label={externalComparison ? 'Product comparison' : 'Model comparison'}>
    <div className="comparison-heading">
      <div><h3>{externalComparison ? 'Comparing products' : 'Comparing models'}</h3><p className="comparison-overall">{STATUS[run.status] || run.status}</p></div>
      {!readOnly && !run.ready && <button type="button" className="subtle-button" disabled={controlBusy} onClick={onStop}>Stop comparison</button>}
    </div>
    {judges.some(judge => (judge.order_disagreement || []).length > 0) && <section className="comparison-disagreement" aria-label="Judge disagreement">
      <h4>Judge calls disagree</h4>
      <p>The calls differ in their preference or degree of difference. Review both explanations and remaining issues below before choosing.</p>
      <p>The degree describes how the results differ; it is not a confidence score.</p>
      {judges.map(judge => (judge.order_disagreement || []).map(scope => <div key={`${judge.run_id}-${scope}`}>
        <h5>{judgeLabel(judge)} · {scope === 'combined' ? 'Combined' : scope === 'output' ? 'Output' : 'Response'}</h5>
        <table><thead><tr><th>Call order</th><th>Preferred result</th><th>Degree of difference</th></tr></thead><tbody>
          {(judge.calls || []).filter(call => call.scope === scope && call.state === 'ready' && call.result).map((call, index) => <tr key={call.call_id || index}>
            <td>{call.reverse ? 'Reversed order' : 'Original order'}</td>
            <td>{verdictFor(call, generators, models)?.preference}</td>
            <td>{differenceLabel(call.result.difference_tier)}</td>
          </tr>)}
        </tbody></table>
      </div>))}
    </section>}
    {!readOnly && !externalComparison && run.generators_completed && completed.length === 2 && run.ready && ['completed', 'failed'].includes(run.status) && !run.selection && <section className="comparison-decision" aria-label="Final Output choice">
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
    {!readOnly && externalNoSelection && <section className="comparison-decision comparison-external-conflict" aria-label="Automatic Output adoption failed">
      <h4>Automatic Output adoption failed</h4>
      <p className="comparison-error" role="alert">{run.error || 'Result A could not be adopted automatically. Discard this comparison before sending another message.'}</p>
      <div className="dialog-actions"><button type="button" className="subtle-button" disabled={selectionBusy} onClick={() => onDiscard?.()}>Discard comparison</button></div>
    </section>}
    {run.selection?.kind === 'adopted' && <p className="comparison-final" role="status">Final Output: {modelLabel(models, completed.find(generator => generator.run_id === selected)?.model || selected)}</p>}
    {run.selection?.kind === 'adopted' && run.selection.automatic && <p className="comparison-detail comparison-auto-adopted" role="status">Result A was adopted automatically. ChatGPT (Web) results remain advisory and are not added to Workspace history.</p>}
    {run.selection?.kind === 'discarded' && <p className="comparison-final" role="status">Comparison discarded. Output is unchanged.</p>}
    <div className="comparison-generators">{generators.map(generator => {
      const generatedFiles = comparisonGeneratedFiles(generator);
      const recovery = {capture: 'Retry download', confirm: 'Verify ChatGPT submission'}[generator.retry_mode];
      const withheld = generator.value?.error_code === 'draft_withheld';
      return <article className={`comparison-card${selected === generator.run_id ? ' comparison-selected' : ''}`} key={generator.run_id}>
      <header>
        <h4>{modelLabel(models, generator.model)}</h4>
        <span className={`comparison-status status-${generator.status}`}>{withheld ? 'Draft withheld' : STATUS[generator.status] || generator.status}</span>
      </header>
      {selected === generator.run_id && <p className="comparison-final" role="status">{run.selection?.automatic ? 'Final Output adopted automatically' : 'Final Output chosen'}</p>}
      {generator.status === 'failed' && generator.value?.error_message && generator.retry_mode !== 'blocked' && <p className="comparison-error" role="alert">{generator.value.error_message}</p>}
      {onGeneratorAction && (!readOnly || recovery || allowGeneratorRetry) && generator.status === 'failed' && !withheld && generator.retry_mode !== 'blocked' && <button type="button" className="subtle-button" disabled={controlBusy} onClick={() => onGeneratorAction(generator.run_id, 'retry')}>{recovery || `Retry ${modelLabel(models, generator.model)}`}</button>}
      {generator.status === 'failed' && generator.retry_mode === 'blocked' && <p className="comparison-error" role="alert">Workspace could not verify the submitted ChatGPT turn. This comparison cannot be retried safely.</p>}
      {!readOnly && generator.status === 'awaiting_user_confirmation' && <RequestUserInputPanel key={generator.run_id} request={generator.value?.confirmation || generator.value || {}} loading={controlBusy} onSubmit={decision => onGeneratorAction(generator.run_id, 'confirm', {decision})} onCancel={onStop}/>}
      {(generator.status === 'completed' || withheld) && generator.value && generator.run_id !== inlineResultId && <details className="comparison-result">
        <summary>{modelLabel(models, generator.model)} result</summary>
        <div className="markdown-body" dangerouslySetInnerHTML={{__html: renderDocumentMarkdown(generator.value.response || '')}}/>
      </details>}
      {generator.run_id !== inlineResultId && <CitationAudit review={generator.value?.citation_review}/>}
      {generator.status === 'completed' && generator.value && <button type="button" className="subtle-button comparison-open-output" onClick={() => onOpenOutput?.(generator)}>{modelLabel(models, generator.model)} Output</button>}
      {generator.status === 'completed' && generatedFiles.length > 0 && <div className="comparison-card-files"><GeneratedFiles runId={generator.run_id} files={generatedFiles} scope={`${run.run_id}:${generator.run_id}:card`}/></div>}
      <AgentProgress workflowId={generator.run_id}/>
    </article>;
    })}</div>
    {judges.length > 0 && <div className="comparison-judges">
      <h4>Judges</h4>
      {judges.map(judge => {
        const calls = judge.calls || [];
        return <article className="comparison-judge" key={judge.run_id}>
          <header><strong>{judgeLabel(judge)}</strong><span className={`comparison-status status-${judge.status}`}>{STATUS[judge.status] || judge.status}</span></header>
          {judge.rerun_of && <p className="comparison-detail">Judge rerun using the same saved generator results. The earlier verdict is preserved above.</p>}
          {judge.error && <p className="comparison-error" role="alert">{judge.error}</p>}
          {judge.partial && <p className="comparison-detail">Some judge calls did not complete.</p>}
          {judge.fallback && <section className="comparison-fallback" role="status" aria-label="Judged final responses only">
            <p><strong>Final responses only.</strong> {judge.fallback.message}</p>
            {omittedSummary(judge.fallback, generators, models).length > 0 && <p className="comparison-detail">Omitted: {omittedSummary(judge.fallback, generators, models).join(' · ')}</p>}
          </section>}
          {!!calls.length && <div className="comparison-calls" aria-label="Judge calls">
            <h5>Judge calls</h5>
            {calls.map((call, index) => {
              const verdict = verdictFor(call, generators, models);
              const detail = callDetail(call);
              const labels = candidateLabels(call, generators, models);
              const mappingDetail = labels.A && labels.B ? `Candidate A: ${labels.A} · Candidate B: ${labels.B}` : '';
              const consistent = verdict?.result?.consistent_findings || [];
              const misaligned = verdict?.result?.inconsistent_or_misaligned || [];
              const issues = verdict?.result?.remaining_issues || [];
              return <section className="comparison-call" key={call.call_id || `${call.scope}-${index}`}>
                <header>
                  <strong>{call.scope === 'combined' ? 'Combined' : call.scope === 'output' ? 'Output' : 'Response'}{call.reverse ? ' (reversed)' : ''}</strong>
                  <span className={`comparison-status status-${call.state}`}>{STATUS[call.state] || call.state}</span>
                </header>
                {detail && <p className="comparison-detail">{detail}</p>}
                {verdict && <div className="comparison-verdict">
                  <p><strong>{verdict.preference}</strong>{call.scope !== 'combined' ? ` · ${call.scope} scope` : ''}</p>
                  {mappingDetail && <p className="comparison-detail comparison-candidate-map">{mappingDetail}</p>}
                  <p>{call.reverse ? 'Reversed order' : 'Original order'} · Degree of difference: <strong>{differenceLabel(verdict.result.difference_tier)}</strong></p>
                  {DIFFERENCES[verdict.result.difference_tier] && <p className="comparison-detail">{DIFFERENCES[verdict.result.difference_tier][1]}</p>}
                  {verdict.result.explanation && <p>{relabelText(verdict.result.explanation, labels)}</p>}
                  {!!consistent.length && <section className="comparison-consistency" aria-label="Consistent findings">
                    <h6>Consistent findings</h6>
                    <ul>{consistent.map((finding, findingIndex) => <li key={findingIndex}>{relabelText(finding, labels)}</li>)}</ul>
                  </section>}
                  {!!misaligned.length && <section className="comparison-inconsistent" aria-label="Inconsistent or misaligned">
                    <h6>Inconsistent or misaligned</h6>
                    <ul>{misaligned.map((finding, findingIndex) => <li key={findingIndex}>{relabelText(finding, labels)}</li>)}</ul>
                  </section>}
                  {!!issues.length && <section className="comparison-remaining-issues" aria-label="Remaining issues">
                    <h6>Remaining issues</h6>
                    <ul>{issues.map((issue, issueIndex) => <li key={issueIndex}>{relabelText(issue, labels)}</li>)}</ul>
                  </section>}
                </div>}
                {call.error && call.state !== 'superseded' && <p className="comparison-error" role="alert">{call.error}{call.failure_type ? ` (${String(call.failure_type).replaceAll('_', ' ')})` : ''}</p>}
                {call.error && call.state === 'superseded' && <p className="comparison-detail">{call.error}</p>}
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
