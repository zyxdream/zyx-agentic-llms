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
