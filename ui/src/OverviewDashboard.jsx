import React,{useId} from 'react';

function Summary({label,value,note}){return <article className="overview-summary"><span>{label}</span><strong>{value??'—'}</strong><small>{note}</small></article>}

function Distribution({title,values={},label,note}){
 const id=useId(),entries=Object.entries(values),total=Math.max(1,entries.reduce((sum,[,value])=>sum+(Number(value)||0),0));
 return <section className="overview-distribution" aria-labelledby={id}>
  <h2 id={id}>{title}</h2><p className="overview-note">{note}</p>
  {entries.length?<>
   <div className="overview-bars">{entries.map(([key,value])=><div className="overview-bar-row" key={key}><div><span>{key}</span><b>{value}</b></div><span className="overview-bar-track"><span style={{width:`${Math.max(0,Math.min(100,Number(value)/total*100))}%`}}/></span></div>)}</div>
   <details className="overview-count-table"><summary>{'View exact-count table  ↓'}</summary><div className="overview-table-scroll"><table><caption>{title} · current scoped active records</caption><thead><tr><th scope="col">{label}</th><th scope="col">Memories</th></tr></thead><tbody>{entries.map(([key,value])=><tr key={key}><th scope="row">{key}</th><td>{value}</td></tr>)}</tbody><tfoot><tr><th scope="row">Total</th><td>{entries.reduce((sum,[,value])=>sum+(Number(value)||0),0)}</td></tr></tfoot></table></div></details>
  </>:<p className="overview-empty">No current scoped active records.</p>}
 </section>
}

export default function OverviewDashboard({overview,onOpen,detailedInventory}){
 const inventory=overview.inventory,life=overview.lifecycle??{},actions=overview.maintenance?.actions,findings=Array.isArray(actions)?actions.reduce((sum,item)=>sum+(Number(item.count)||0),0):null;
 const pending=life.candidates?.pending;
 return <div className="overview-dashboard">
  <div className="overview-intro"><h2>Your workspace, at a glance.</h2><p>Current scoped inventory · {overview.health.namespace} / {overview.health.workspace}</p></div>
  <section className="overview-summaries" aria-label="Current workspace summary">
   <Summary label="Active memories" value={inventory.total_active} note="This credential scope"/>
   <Summary label="Pending candidates" value={pending} note={pending==null?"Not reported":"Not available for recall"}/>
   <Summary label="Maintenance findings" value={findings} note={findings==null?"Not reported":findings?"Review required":"No findings"}/>
  </section>
  <div className="overview-distributions">
   <Distribution title="By category" values={inventory.by_category} label="Category" note="Counts describe current stored records, not truth or past growth."/>
   <Distribution title="By provenance" values={inventory.by_provenance} label="Provenance" note="Counts describe current stored records, not truth or past growth."/>
  </div>
  <section className="overview-continue" aria-labelledby="overview-continue-title">
   <h2 id="overview-continue-title">Continue where it matters</h2><p>A small set of deliberate next steps.</p>
   <div className="overview-next-row"><span>Inspect your stored records</span><button onClick={()=>onOpen('All memories')}>Browse memory library <span aria-hidden="true">→</span></button></div>
   <div className="overview-next-row"><span>Find source-supported context</span><button onClick={()=>onOpen('Search')}>Search eligible evidence <span aria-hidden="true">→</span></button></div>
   <div className="overview-next-row"><span>Understand a lifecycle finding</span><button onClick={()=>onOpen('Lifecycle')}>Open Lifecycle <span aria-hidden="true">→</span></button></div>
   <div className="overview-next-row"><span>Preview a working set and check access</span><a href="/cognition" style={{color:"inherit",fontWeight:600}}>Cognition</a></div>
  </section>
  {detailedInventory&&<details className="overview-inventory-details"><summary>Inspect detailed inventory charts and exact counts</summary>{detailedInventory}</details>}
  <p className="overview-footnote">Counts share the active inventory snapshot. Historical lifecycle counts use a different population.</p>
 </div>
}
