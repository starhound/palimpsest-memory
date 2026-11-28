import React from 'react';
import {HelpCenter} from './WorkspaceTools.jsx';
import './workspace-sign-in.css';

export default function WorkspaceSignIn({sso,code,onCodeChange,onSubmit,busy,error}){
 const localForm=<form onSubmit={onSubmit}><label htmlFor="code">Local login code</label><input id="code" type="password" value={code} onChange={e=>onCodeChange(e.target.value)} autoComplete="off" placeholder="Enter your one-time login code" required/><button className="primary" aria-label="Unlock dashboard" disabled={busy}>{busy?'Connecting…':'Continue'}</button><p>The code comes from the operator who started this viewer.</p></form>;
 return <main className="workspace-sign-in">
  <section className="sign-in-introduction" aria-label="About Palimpsest"><a className="sign-in-brand" href="/">palimpsest</a><div className="sign-in-promise"><h1>A shared memory.<br/>A visible source.<br/>A clearer decision.</h1><p>Persistent context for your agents, with evidence you can inspect.</p></div><div className="sign-in-benefits"><div><h2>Know what was recorded</h2><p>Browse memory with source, scope and lifecycle details.</p></div><div><h2>Understand what can be recalled</h2><p>Evidence admission stays visible and separate from stored inventory.</p></div><div><h2>Keep control of the workspace</h2><p>Access is scoped. Memory approval remains explicit.</p></div></div></section>
  <section className="sign-in-access" aria-labelledby="sign-in-title"><h2 id="sign-in-title">Welcome to Palimpsest</h2><p>Sign in to your {sso?'configured':'local'} workspace.</p>
   {sso?<><a className="primary sso-login" href="/auth/login">Continue with Authentik</a><p className="sign-in-help">Use your existing Authentik session to access this workspace.</p><details className="sso-recovery"><summary>Local recovery login</summary>{localForm}</details></>:localForm}
   {error&&<div role="alert" className="error">{error}</div>}
   <details className='sign-in-product-help'><summary>Workspace help</summary><HelpCenter/></details>
   <div className="sign-in-boundary"><p>Read-only access by default.<br/>Administration uses a separate login.</p><small>Your engine credential stays on the server.</small></div>
  </section>
 </main>;
}
