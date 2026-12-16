import React from 'react';
import GeneratedFiles from './GeneratedFiles';
import {renderDocumentMarkdown} from './documentMarkdown';
import {comparisonGeneratedFiles, draftMarkdown, isChatGPTGenerator, modelLabel} from './comparisonOutput';

export default function ComparisonOutputView({output, models = []}) {
  const generator = output.generator;
  const external = isChatGPTGenerator(generator);
  const markdown = draftMarkdown(generator.value?.text);
  const label = modelLabel(models, generator.model);
  const files = comparisonGeneratedFiles(generator);
  return <section aria-label={`${label} Output`} className="comparison-output-view">
    <div className="document-heading"><h2>{label} Output</h2></div>
    <p className="field-help">{external ? 'Advisory ChatGPT (Web) result. It is not adopted as Workspace Output.' : 'Saved comparison result. Read-only until you adopt it.'}</p>
    {markdown ? <div className="document-preview markdown-body" dangerouslySetInnerHTML={{__html: renderDocumentMarkdown(markdown)}}/>
      : <><p className="muted">No Output draft; this model returned a response only.</p>{generator.value?.response && <div className="document-preview markdown-body" dangerouslySetInnerHTML={{__html: renderDocumentMarkdown(generator.value.response)}}/>}</>}
    <GeneratedFiles runId={generator.run_id} files={files} scope={`${output.comparisonId}:${generator.run_id}`}/>
  </section>;
}
