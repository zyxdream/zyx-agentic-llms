import React from 'react';
import GeneratedFiles from './GeneratedFiles';
import {renderDocumentMarkdown} from './documentMarkdown';
import {draftMarkdown, modelLabel} from './comparisonOutput';

export default function ComparisonOutputView({output, models = []}) {
  const generator = output.generator;
  const markdown = draftMarkdown(generator.value?.text);
  const label = modelLabel(models, generator.model);
  return <section aria-label={`${label} Output`} className="comparison-output-view">
    <div className="document-heading"><h2>{label} Output</h2></div>
    <p className="field-help">Saved comparison result. Read-only until you adopt it.</p>
    {markdown ? <div className="document-preview markdown-body" dangerouslySetInnerHTML={{__html: renderDocumentMarkdown(markdown)}}/>
      : <><p className="muted">No Output draft; this model returned a response only.</p>{generator.value?.response && <div className="document-preview markdown-body" dangerouslySetInnerHTML={{__html: renderDocumentMarkdown(generator.value.response)}}/>}</>}
    <GeneratedFiles runId={generator.run_id} files={generator.value?.output_files} scope={`${output.comparisonId}:${generator.run_id}`}/>
  </section>;
}
