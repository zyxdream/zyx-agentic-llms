import React from 'react';

function sourceLocation(location = {}, uncertain) {
  const name = location.filename || 'Selected source';
  if (uncertain) return `${name} — exact location unconfirmed`;
  if (location.page != null) return `${name}, PDF p. ${location.page}`;
  return location.location ? `${name}, ${location.location}` : name;
}

export default function CitationAudit({review}) {
  if (review?.presentation !== 'details' || !review.review_scope_ids?.length) return null;

  const items = review.review_items || [];
  const outcomes = new Map((review.results || []).map(item => [item.review_item_id, item]));
  const warnings = review.extraction_warnings || [];

  return <details className="citation-audit">
    <summary>Citation audit · {items.length} {items.length === 1 ? 'item' : 'items'}</summary>
    {!!review.review_limitations?.length && <p>Citation discovery was incomplete.</p>}
    {warnings.some(warning => warning.metadata_warnings?.length) && <p>Some case names could not be confirmed in the excerpts reviewed.</p>}
    {warnings.some(warning => warning.quotation_locations?.unresolved || warning.quotation_locations?.partial) && <p>Some quotations could not be located in full in the original text.</p>}
    {warnings.some(warning => warning.unattributed_quotations?.length) && <p>Some quotations could not be reliably attributed to a cited authority.</p>}
    {items.length ? <div className="citation-audit-table markdown-body">
      <p>“Assessed” means a finding was recorded for the cited source version.</p>
      <table><caption className="sr-only">Citation audit findings</caption>
        <thead><tr><th>Source</th><th>Citation</th><th>Status</th><th>Finding / remaining work</th></tr></thead>
        <tbody>{items.map(item => {
          const outcome = outcomes.get(item.review_item_id);
          const citation = item.case_name && !item.citation?.includes(item.case_name)
            ? `${item.case_name} · ${item.citation || ''}` : item.citation;
          return <tr key={item.review_item_id}>
            <td>{sourceLocation(item.source_location, item.location_uncertain)}</td>
            <td>{citation}</td><td>{outcome?.status}</td><td>{outcome?.finding}</td>
          </tr>;
        })}</tbody>
      </table>
    </div> : <p>No citations were identified in the material reviewed.</p>}
  </details>;
}
