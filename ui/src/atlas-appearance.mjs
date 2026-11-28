// Stable visual identity and camera depth; these are never evidence scores.
export const MAX_ATLAS_AURAS=128;
const clamp=(n,a,b)=>Math.max(a,Math.min(b,n));
function seed(value){let h=2166136261;for(const c of String(value??'')){h^=c.codePointAt(0);h=Math.imul(h,16777619);}return h>>>0;}
const CATEGORY_HUES=Object.freeze({fact:168,preference:281,decision:38,procedure:195,task:217,unknown:206});
export function nodeAppearance(node,{mode='spectrum',palette='default',depth=0,depthFade=true,focus=false,connected=false,active=false,match=true}={}){
 const key=seed(node.id),jitter=(key%23)-11;
 const type=node.type;
 const hue=palette==='blue-orange'&&type==='memory'?29:palette==='blue-orange'&&type==='entity'?210:type==='memory'?(mode==='category'?(CATEGORY_HUES[node.category]??CATEGORY_HUES.unknown)+jitter:(key%300)+25):type==='repository'?268:type==='document'?39:type==='entity'?218+(key%28):202;
 const near=clamp(.5-(Number.isFinite(depth)?depth:0)/1000,0,1);
 const saturation=type==='citation'?25:type==='entity'?58:66+(key%17);
 const lightness=clamp(60+(key%13)+(near-.5)*10,52,82);
 const shell=type==='entity'||type==='citation';
 let alpha=depthFade?(.28+near*.56)*(shell?.7:1):shell?.68:.9;
 if(focus&&!connected&&!active)alpha*=.2;
 if(!match&&!active)alpha*=.18;
 if(node.state&&node.state!=='active'&&!active)alpha*=.35;
 if(active)alpha=1;
 return {hue,saturation,lightness,alpha:clamp(alpha,.025,1),
  color:`hsl(${hue} ${saturation}% ${lightness}%)`,
  aura:`hsl(${hue} ${saturation}% 64% / ${active?.35:.16})`,
  auraEligible:active||connected||key%3===0,
  radiusScale:active?1.12:1};
}
export function linkAppearance(source,target,{mode='spectrum',depthFade=true,focus=false,active=false,match=true,opacity=1}={}){
 const visual=nodeAppearance(source.node,{mode,depth:source.depth,depthFade});
 const depth=(source.depth+target.depth)/2;
 const near=clamp(.5-(Number.isFinite(depth)?depth:0)/1000,0,1);
 const alpha=clamp((active?.86:focus?.035:match?.12+near*.16:.025)*clamp(opacity,0,1),0,1);
 // Quantized grouping bounds path batches independently of graph cardinality.
 const band=Math.floor(((visual.hue%360)+360)%360/30),level=active?4:focus?0:Math.round(alpha*10);
 return {key:`${band}:${level}:${active?1:0}`,color:`hsl(${band*30+15} 58% ${active?78:64}% / ${alpha})`,width:active?1.7:.65,active};
}
