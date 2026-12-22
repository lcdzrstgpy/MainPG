(function(){
'use strict';
const d=window.CAPTURE_DATA;if(!d)return;
const el=id=>document.getElementById(id);const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const kinds={generated:'生图原始返回',composed:'本地拼版',persisted:'已落素材库',selected:'择优选中',candidates:'候选图','qc-exact':'质检原图',references:'生图参考图','vision-inputs':'视觉识别输入',observed:'中间图',previous:'此前已有图片'};
const statuses={running:'执行中',queued:'排队中',attention_required:'待关注',failed:'任务失败',partial_failure:'部分失败',success:'成功',completed:'完成',paused:'暂停'};
let cards=[];el('updated').textContent='数据更新：'+d.updated+' · 任务状态：'+(statuses[d.task.status]||d.task.status);
const sums=[['已返回生图',d.products.reduce((a,p)=>a+p.generation_count,0)],['已提交生图',d.products.reduce((a,p)=>a+p.starts,0)],['可查看图片',d.products.reduce((a,p)=>a+p.images.length,0)],['已结束商品',d.products.filter(p=>p.ended).length+' / 4']];
el('stats').innerHTML=sums.map(([t,n])=>'<div class="stat"><span>'+t+'</span><strong>'+n+'</strong></div>').join('');
el('nav').innerHTML=d.products.map(p=>'<a href="#p'+p.id+'">'+esc(p.name)+' #'+p.id+'</a>').join('');
function outcome(q){return Array.isArray(q.result)?q.result[0]:q.result??q.passed;}
function qname(q){return q.event==='candidate_gate'?'本地构图检查':q.event==='_marketing_qc_composed'?'成图终检':q.event==='candidate_verify'?'候选检查':'商品保真终检';}
function reason(q){if(Array.isArray(q.result)&&Array.isArray(q.result[1])&&q.result[1].length)return q.result[1].join('；');let n=q.notes||[];return (outcome(q)===false?n.filter(s=>/failed|error|qc/.test(s)).join('\n'):'')||'此检查只记录通过与否；可在下面视觉返回中查看模型原文。';}
for(const p of d.products){
 const section=document.createElement('section');section.id='p'+p.id;
 section.innerHTML='<div class="section-head"><div><div class="mono">PRODUCT / '+p.id+'</div><h2>'+esc(p.name)+'</h2><p class="muted">已返回 '+p.generation_count+' 次生图 · 合并后 '+p.images.length+' 张图片 · '+(p.ended?'本轮商品处理已结束':'本轮处理中')+'</p></div><span class="tag">'+esc(statuses[p.status]||p.status)+'</span></div>'+(p.ended?'<p class="notice">'+esc(p.diagnostic||p.reason||'处理结束，请以图片及终检结果核对。')+'</p>':'<p class="muted">尚未结束，不把当前缺图判定为最终失败。</p>')+'<div class="grid"></div>';
 const grid=section.querySelector('.grid');
 p.images.forEach((im,index)=>{
  const checks=(im.visual_checks||[]).map(q=>({event:'visual_exact',result:[q.pass,q.issues],call:q.call}));
  if(checks.length)im.qc=im.qc.filter(q=>q.event==='candidate_gate').concat(checks);
  const passed=im.qc.some(q=>q.event!=='candidate_gate'&&outcome(q)===true),failed=im.qc.some(q=>outcome(q)===false);
  const status=failed?'含失败结论':passed?'含通过结论':'未关联明确结论';
  const f=document.createElement('figure');f.className='card';f.dataset.kind=im.kind;f.dataset.qc=failed?'failed':passed?'passed':'unknown';
  const url='../'+im.path.split('/').map(encodeURIComponent).join('/');
  f.innerHTML='<a href="'+url+'" class="open-image"><img loading="lazy" src="'+url+'" alt="'+esc(p.name)+' · '+esc(kinds[im.kind])+' '+(index+1)+'"></a><figcaption><span class="tag">'+esc(kinds[im.kind])+'</span> <span class="'+(failed?'bad':passed?'good':'muted')+'">'+status+'</span><h3>'+esc(p.name)+' · '+String(index+1).padStart(3,'0')+'</h3><div class="hash">'+im.hash+'</div>'+(im.qc.length?'<ul class="reasons">'+im.qc.map(q=>'<li><strong>'+qname(q)+'：'+(outcome(q)?'通过':'未通过')+'</strong><br>'+esc(reason(q))+'</li>').join('')+'</ul>':'<p class="muted">未关联明确质检结论，不标记为合格。</p>')+'<details><summary>所有留存位置（'+im.paths.length+'）</summary><pre>'+esc(im.paths.join('\n'))+'</pre></details></figcaption>';
  f.querySelector('.open-image').addEventListener('click',e=>{e.preventDefault();el('large').src=url;el('view-title').textContent=p.name+' · '+kinds[im.kind];el('original').href=url;el('viewer').showModal();});
  grid.append(f);cards.push(f);
 });
 if(!p.images.length)grid.innerHTML='<p class="empty">本轮暂时没有返回图；若前置识别直接失败，也会在下方保留返回原因。</p>';
 const details=document.createElement('details');details.innerHTML='<summary>查看处理记录与质检模型原文（'+p.vision.length+' 次视觉/文本调用）</summary><h3>处理记录</h3><pre>'+esc(p.notes.join('\n')||'本轮尚未形成最终处理记录')+'</pre><h3>视觉/文本原始返回</h3><p class="muted">以下英文或中文是模型原始返回，不是人工结论。messages 中的图片位置已指向留存文件。</p><pre>'+esc(JSON.stringify(p.vision,null,2))+'</pre>';
 section.append(details);el('products').append(section);
}
function filter(){let n=0;for(const c of cards){const k=el('kind').value,q=el('qc').value;let ok=(k==='all'||(k==='output'?['generated','composed','persisted','selected','candidates','qc-exact','observed'].includes(c.dataset.kind):c.dataset.kind===k))&&(q==='all'||c.dataset.qc===q);c.classList.toggle('hide',!ok);if(ok)n++;}el('visible').textContent='当前显示 '+n+' 张';}
el('kind').onchange=filter;el('qc').onchange=filter;el('refresh').onclick=()=>location.reload();el('close').onclick=()=>el('viewer').close();filter();
const st=getComputedStyle(document.documentElement),v=n=>st.getPropertyValue(n).trim();const chart=echarts.init(el('counts'),null,{renderer:'svg'});chart.setOption({animation:false,color:[v('--accent')],tooltip:{appendToBody:true,trigger:'axis'},grid:{left:45,right:25,top:25,bottom:45},xAxis:{type:'category',data:d.products.map(p=>p.name),axisLabel:{color:v('--muted')}},yAxis:{type:'value',minInterval:1,axisLabel:{color:v('--muted')},splitLine:{lineStyle:{color:v('--rule')}}},series:[{type:'bar',barMaxWidth:80,data:d.products.map(p=>p.generation_count),label:{show:true,position:'top',color:v('--ink')}}]});window.addEventListener('resize',()=>chart.resize());
})();