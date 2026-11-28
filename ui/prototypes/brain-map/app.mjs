import {fixture,layout} from './graph.mjs';
const graph=fixture(), nodes=layout(graph), byId=new Map(nodes.map(n=>[n.id,n]));
const svgNS='http://www.w3.org/2000/svg', scene=document.querySelector('#scene'), map=document.querySelector('#map');
const motion=matchMedia('(prefers-reduced-motion: reduce)');
function svg(tag,attrs,parent){const el=document.createElementNS(svgNS,tag);for(const [k,v] of Object.entries(attrs))el.setAttribute(k,v);parent.append(el);return el;}
for(const edge of graph.edges){
  const a=byId.get(edge.source),b=byId.get(edge.target);
  const attrs={x1:a.x,y1:a.y,x2:b.x,y2:b.y};
  const line=svg('line',{...attrs,class:`edge ${edge.kind}`},scene);
  svg('title',{},line).textContent=`${edge.kind} · authored fixture relationship`;
  svg('line',{...attrs,class:'pulse','aria-hidden':'true'},scene);
}
function inspect(node){
  for(const el of scene.querySelectorAll('.node'))el.classList.toggle('selected',el.dataset.id===node.id);
  const detail=document.querySelector('#detail');detail.replaceChildren();
  const heading=document.createElement('h2');heading.textContent=node.label;detail.append(heading);
  const dl=document.createElement('dl');detail.append(dl);
  for(const [key,value] of [['Type',node.type],['Fixture ID',node.id],['Lifecycle label',node.state],['Evidence boundary','Authored synthetic example; not a verified live memory']]){
    const dt=document.createElement('dt'),dd=document.createElement('dd');dt.textContent=key;dd.textContent=value;dl.append(dt,dd);
  }
  const title=document.createElement('h3');title.textContent='Authored relationships';detail.append(title);
  const list=document.createElement('ul');detail.append(list);
  for(const e of graph.edges.filter(e=>e.source===node.id||e.target===node.id)){
    const li=document.createElement('li');li.textContent=`${e.kind}: ${byId.get(e.source===node.id?e.target:e.source).label}`;list.append(li);
  }
}
for(const node of nodes){
  const g=svg('g',{class:`node ${node.type} ${node.state}`,transform:`translate(${node.x},${node.y})`,tabindex:'0',role:'button','aria-label':`Map node: ${node.label}`},scene);g.dataset.id=node.id;
  if(node.type==='entity')svg('path',{d:'M0 -13 L13 0 L0 13 L-13 0Z',class:'shape'},g);
  else if(node.type==='citation')svg('rect',{x:-10,y:-10,width:20,height:20,rx:3,class:'shape'},g);
  else if(node.type==='bsc')svg('path',{d:'M-14 0 L-7 -12 L7 -12 L14 0 L7 12 L-7 12Z',class:'shape'},g);
  else svg('circle',{r:13,class:'shape'},g);
  svg('title',{},g).textContent=`${node.label} · ${node.type} · ${node.state}`;
  svg('text',{x:20,y:5},g).textContent=node.label.length>27?node.label.slice(0,25)+'…':node.label;
  g.addEventListener('click',()=>inspect(node));
  g.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();inspect(node);}});
  const btn=document.createElement('button');btn.setAttribute('aria-label',`Inspect ${node.label}`);btn.textContent=node.label;
  const small=document.createElement('small');small.textContent=`${node.type} / ${node.state}`;btn.append(small);
  btn.addEventListener('click',()=>inspect(node));document.querySelector('#node-list').append(btn);
}
let scale=1,tx=0,ty=0;
function transform(){scene.setAttribute('transform',`translate(${tx} ${ty}) translate(500 350) scale(${scale}) translate(-500 -350)`);}
function zoom(delta){scale=Math.max(.6,Math.min(2.5,scale+delta));transform();}
document.querySelector('#zoom-in').onclick=()=>zoom(.2);
document.querySelector('#zoom-out').onclick=()=>zoom(-.2);
document.querySelector('#reset').onclick=()=>{scale=1;tx=ty=0;transform();};
document.querySelector('#pan-left').onclick=()=>{tx-=40;transform();};
document.querySelector('#pan-right').onclick=()=>{tx+=40;transform();};
map.addEventListener('wheel',e=>{e.preventDefault();zoom(e.deltaY<0?.1:-.1);},{passive:false});
let drag=null;
map.addEventListener('pointerdown',e=>{if(e.target.closest('.node'))return;drag={x:e.clientX,y:e.clientY,tx,ty};map.setPointerCapture(e.pointerId);});
map.addEventListener('pointermove',e=>{if(!drag)return;const ratio=1000/map.getBoundingClientRect().width;tx=drag.tx+(e.clientX-drag.x)*ratio;ty=drag.ty+(e.clientY-drag.y)*ratio;transform();});
map.addEventListener('pointerup',()=>{drag=null;});map.addEventListener('pointercancel',()=>{drag=null;});
const play=document.querySelector('#play'),status=document.querySelector('#motion-state');
function setPlaying(value){const active=value&&!motion.matches;map.dataset.playing=String(active);play.textContent=active?'Pause illustrative pulses':'Play illustrative pulses';status.textContent=motion.matches?'Reduced motion: pulses disabled':active?'Illustration only · not live':'Paused';}
play.onclick=()=>setPlaying(map.dataset.playing!=='true');
motion.addEventListener('change',()=>setPlaying(false));
document.querySelector('#speed').onchange=e=>map.style.setProperty('--period',`${e.target.value}s`);
transform();setPlaying(false);
