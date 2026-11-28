import React,{useState} from 'react';
import {xorBits} from './brain-model.mjs';

export default function BscWorkspace({onOpenEvidence}){
 const [operand,setOperand]=useState('10100101'),[role,setRole]=useState('00111100');
 const valid=/^[01]{8}$/.test(operand)&&/^[01]{8}$/.test(role);
 const bound=valid?xorBits(operand,role):null;
 const bits=value=>value.slice(0,4)+' '+value.slice(4);
 return <div className="bsc-workspace">
  <section className="bsc-bind-panel"><h2>Bind, then unbind</h2><p>Small illustrative operands. Production vectors have 8,192 bits.</p>
   <label>Operand A<input value={operand} onChange={e=>setOperand(e.target.value)} maxLength={8} inputMode="numeric" spellCheck="false" aria-describedby="bsc-operand-help"/></label>
   <label>Role B<input value={role} onChange={e=>setRole(e.target.value)} maxLength={8} inputMode="numeric" spellCheck="false" aria-describedby="bsc-operand-help"/></label>
   {valid?<div className="bsc-bind-output" role="status"><div><span>A XOR B</span><output>{bits(bound)}</output></div><div><span>(A XOR B) XOR B</span><output>{bits(xorBits(bound,role))}</output></div></div>:<p role="status">Use exactly eight binary digits in each operand.</p>}
   <small id="bsc-operand-help">Educational fixture · xor-bind-demo-v1 · 8-bit synthetic operands. XOR recovers the encoded operand. It does not infer missing facts or establish meaning.</small>
  </section>
  <section className="bsc-evidence-panel"><h2>Accessible connection table</h2><p>Inspect the actual nodes and recorded relationships returned by an authorized query.</p><button onClick={onOpenEvidence}>Open query evidence and table →</button><small>The educational operands above are separate from your stored memories and their production BSC representations.</small></section>
 </div>;
}
