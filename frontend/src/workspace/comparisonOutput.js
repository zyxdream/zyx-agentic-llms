export function modelLabel(models, value) {
  const key = value && typeof value === 'object' ? value.key : value;
  return (value && typeof value === 'object' ? value.label : null)
    || models.find(item => item.key === key)?.label
    || key
    || (value && typeof value === 'object' ? value.model : null)
    || 'Model';
}

export function draftMarkdown(draft) {
  if (!draft) return '';
  return draft.markdown ?? (draft.sections || []).map(section =>
    `## ${section.section_name || ''}\n\n${section.section_content || section.content || ''}`).join('\n\n');
}

export function comparisonOutputTab(comparisonId, generatorId) {
  return `comparison-output:${comparisonId}:${generatorId}`;
}

export function isChatGPTGenerator(generator) {
  const model = generator?.model;
  const key = typeof model === 'string' ? model : model?.key;
  const provider = typeof model === 'object' ? model?.provider : null;
  return key === 'chatgpt-web' || provider === 'chatgpt-web';
}

export function isExternalComparison(run) {
  return (run?.generators || []).some(isChatGPTGenerator)
    || run?.external_generator === 'chatgpt-web'
    || (run?.models || []).includes('chatgpt-web');
}

export function comparisonGeneratedFiles(generator) {
  const internal = Array.isArray(generator?.value?.output_files) ? generator.value.output_files : [];
  const external = Array.isArray(generator?.value?.generated_files) ? generator.value.generated_files : [];
  return [
    ...internal,
    ...external.filter(file => file && typeof file === 'object' && typeof file.file_id === 'string')
      .map(file => ({...file, execution_id: file.execution_id || file.file_id}))
  ];
}
