import React from 'react';
import {lifecycleLabels,LIFECYCLE_LEGEND} from './lifecycle-model.mjs';
import './lifecycle-labels.css';

export function LifecycleBadges({record}) {
 return <span className="lifecycle-badges" aria-label="Stored lifecycle labels">{lifecycleLabels(record).map(s=><span key={s.key} className="lifecycle-badge" data-facet={s.key} data-state={s.state} title={s.description}><span className="lifecycle-symbol" aria-hidden="true">{s.glyph}</span><span>{s.label}</span></span>)}</span>;
}
export function LifecycleGlyphs({record}) {
 const labels=lifecycleLabels(record);
 return <g className="lifecycle-glyphs" aria-label={labels.map(s=>s.label).join('; ')}>{labels.map((s,i)=><g key={s.key} data-lifecycle-glyph data-state={s.state} transform={`translate(${-27+i*18} -34)`}><rect x="-8" y="-10" width="16" height="17" rx="2"/><text textAnchor="middle" y="3">{s.glyph}</text><title>{s.label+': '+s.description}</title></g>)}</g>;
}
export function LifecycleLegend() {
 return <div className="lifecycle-legend" role="group" aria-label="Lifecycle legend"><p>Lifecycle labels are stored policy states, not calibrated truth probabilities. All four facets coexist; no single badge overrides another. Missing or unsupported labels are explicitly unknown (?).</p><details><summary>Read the lifecycle shapes and badges</summary><ul>{LIFECYCLE_LEGEND.map(s=><li key={s.key+s.state}><b>{s.glyph} {s.label}</b> — {s.description}</li>)}</ul></details></div>;
}
