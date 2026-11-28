import React from 'react';
import {workflowStages} from './workflow-ledger.mjs';

export default function WorkflowProgress({receipts={},onOpen}) {
  return <section className="panel workflow-progress" aria-labelledby="workflow-progress-title" data-testid="workflow-progress">
    <div className="panel-heading"><div><p className="ps-eyebrow">WORKSPACE WORKFLOW</p><h2 id="workflow-progress-title">Observed steps and unmet gates</h2></div><span className="badge">Current browser session</span></div>
    <p className="muted small">Each step is reported only after its own request returns. Steps may refer to different sources; completion never implies a later step. Provider setup and authorization are not treated as completed work.</p>
    <ol className="workflow-progress-list">{workflowStages.map(stage=>{
      const row=receipts[stage.key];
      const status=row?.status||'unknown';
      return <li key={stage.key} className={'workflow-step workflow-'+status} data-workflow-step={stage.key}>
        <div className="workflow-step-heading"><h3>{stage.label}</h3><span className="workflow-status" data-workflow-status={status}>{status.replaceAll('_',' ')}</span></div>
        {row?<><p>{row.detail}</p><dl>{row.reference&&<><dt>Receipt reference</dt><dd><code>{row.reference}</code></dd></>}{row.evidence&&<><dt>Revision or evidence hash</dt><dd><code>{row.evidence}</code></dd></>}<dt>Observed operation</dt><dd><code>{row.operation}</code></dd><dt>Observed at</dt><dd><time dateTime={row.at}>{new Date(row.at).toLocaleString()}</time></dd></dl></>:<p>No receipt observed in this browser session. Status remains unknown.</p>}
        <button type="button" onClick={()=>onOpen(stage.tab)}>Open {stage.tab}</button>
      </li>;
    })}</ol>
  </section>;
}
