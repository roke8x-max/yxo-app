(()=>{

/* ===== 任务48 数据层：全部数字/列表来自 /api/dashboard/snapshot（单一后端快照），前端不写死业务数字 ===== */
let CSRF = '';
let SNAP = {ok:false, counts:{}, notice_counts:{}, notices:[], queue_rows:[], inbox_rows:[], fwd_rows:[],
            fwd_history:[], calendar:{}, unshipped:[], tracking:[], batches:[], todos:[], handled_todos:[],
            meta:{companies:{}, company_owner:{}, owners_email:{}, owner_mail:{}}, today:''};
function _apiUrl(u){ return (typeof withShadowUser === 'function') ? withShadowUser(u) : u; }
async function apiGet(u){
  const r = await fetch(_apiUrl(u), {credentials:'same-origin'});
  let j = {};
  try { j = await r.json(); } catch (e) { j = {ok:false, reason:'响应解析失败（HTTP '+r.status+'）'}; }
  if (r.status === 401) { if (typeof showGate === 'function') showGate(); throw new Error('未登录或会话已失效'); }
  if (r.status === 403) throw new Error(j.reason || j.msg || '无权限查看（需 record:read 权限）');
  return j;
}
async function apiPost(u, body){
  const headers = {'Content-Type':'application/json; charset=utf-8'};
  if (typeof AUTH_MODE !== 'undefined' && AUTH_MODE === 'auth' && CSRF) headers['X-CSRF-Token'] = CSRF;
  const r = await fetch(_apiUrl(u), {method:'POST', credentials:'same-origin', headers,
    body: JSON.stringify(body || {})});
  let j = {};
  try { j = await r.json(); } catch (e) { j = {ok:false, reason:'响应解析失败（HTTP '+r.status+'）'}; }
  if (r.status === 401) { if (typeof showGate === 'function') showGate(); throw new Error('未登录或会话已失效'); }
  if (r.status === 403) return {ok:false, reason: j.reason || j.msg || '无权限执行该操作（需 record:read 权限）'};
  return j;
}
async function apiPostForm(u, fd){
  const headers = {};
  if (typeof AUTH_MODE !== 'undefined' && AUTH_MODE === 'auth' && CSRF) headers['X-CSRF-Token'] = CSRF;
  const r = await fetch(_apiUrl(u), {method:'POST', credentials:'same-origin', headers, body: fd});
  let j = {};
  try { j = await r.json(); } catch (e) { j = {ok:false, reason:'响应解析失败（HTTP '+r.status+'）'}; }
  if (r.status === 401) { if (typeof showGate === 'function') showGate(); throw new Error('未登录或会话已失效'); }
  return j;
}
function applySnapshot(s){
  if (!s || typeof s !== 'object') return;
  SNAP = s;
  const meta = s.meta || {};
  if (s.user) CUR_USER = s.user;
  OWNER_MAIL = meta.owner_mail || {};
  MAIL_OWNER = Object.fromEntries(Object.entries(OWNER_MAIL).map(([n, e]) => [e, n]));
  COMPANY_OWNER = meta.company_owner || {};
  COMPANY_MAIL = meta.companies || {};
  notices = s.notices || [];
  queueRows = (s.queue_rows || []).map((r, i) => Object.assign({}, r, {_key: 'q' + i}));
  inboxRows = (s.inbox_rows || []).map((r, i) => Object.assign({}, r, {_key: 'i' + i}));
  REAL_MAILS = {};
  fwdRows = s.fwd_rows || [];
  FWD_HISTORY = s.fwd_history || [];
  CAL_RECORDS = s.calendar || {};
  UNSHIPPED = s.unshipped || [];
  todos = s.todos || [];
  handledTodos = s.handled_todos || [];
  batches = s.batches || [];
  TRACKING = s.tracking || [];
  if (s.today) { CAL_TODAY = s.today; REF_DAY = s.today; }
  const wn = $('#whoName'); if (wn) wn.textContent = CUR_USER || '';
  $$('.mine-who').forEach(el => { el.textContent = CUR_USER || ''; });
  if(typeof renderMdMulti==='function')renderMdMulti();
}


const $=(s,r=document)=>r.querySelector(s), $$=(s,r=document)=>[...r.querySelectorAll(s)];
/* 当前用户与「只看自己」口径：三队列 / 发班日历 / 运踪信息仅看自己的；站内通知可选只看自己 */
let CUR_USER='';
/* 公司 / 负责人 / 收件人唯一来源：/api/dashboard/snapshot 的 meta（后端读 bot_config.db，严禁前端手写映射）
   任务50 R9：未映射到负责人的公司不再兜底为当前用户（负责人真值由后端快照下发） */
let OWNER_MAIL={},MAIL_OWNER={},COMPANY_OWNER={},COMPANY_MAIL={};
const ownerOf=c=>COMPANY_OWNER[c]||'';
const mineCbx=(id,checked,disabled,label)=>`<label class="check"><button class="cbx" type="button" role="checkbox" aria-checked="${checked}" id="${id}" ${disabled?'disabled title="仅展示待我处理，其他人的不可见"':''}><span class="fill"></span><svg viewBox="0 0 18 18"><path d="M4.25 9.25 L7.25 12.25 L13.75 5.75"/></svg></button>${label}</label>`;
/* ===== Toast Stack（最新固定在底部，旧卡向上重叠缩小，最多 3 个，悬停展开且缝隙可悬停） ===== */
const toastIcons={success:'✓',info:'i',warning:'!',error:'✕'};
const PEEK=14,STEP=.05,GAP=10,CARD_H=78,MAX_TOASTS=3;
let toastSeq=0,toastPaused=false,tsExpanded=false;
const tsRegion=$('#toastRegion'),tsHit=$('#tsHit'),tsStack=$('#toastStack');
tsRegion.addEventListener('pointerenter',()=>{toastPaused=true;tsExpanded=true;layoutToasts()});
tsRegion.addEventListener('pointerleave',()=>{toastPaused=false;tsExpanded=false;layoutToasts()});
function layoutToasts(){
  const items=[...tsStack.children].filter(el=>!el.dataset.leaving);
  items.forEach((el,i)=>{
    el.style.zIndex=String(50-i);
    el.querySelector('.ts-card').style.opacity=(tsExpanded||i===0)?'1':'0';
    el.style.transform=tsExpanded
      ? 'translateY('+(-(CARD_H+GAP)*i)+'px) scale(1)'
      : 'translateY('+(-PEEK*i)+'px) scale('+(1-STEP*i)+')';
  });
  const count=Math.min(items.length,MAX_TOASTS);
  tsHit.style.height=count?(tsExpanded?(count*CARD_H+(count-1)*GAP):(CARD_H+PEEK*Math.max(0,count-1)))+'px':'0px';
}
function showToast(title,description='',type='success',duration=4200,dedupeKey=''){
  if(dedupeKey){
    const old=[...tsStack.children].find(li=>li.dataset.key===dedupeKey);
    if(old){if(old._tick)clearInterval(old._tick);old.remove()}
  }
  const id=++toastSeq, li=document.createElement('li');
  li.className='ts-item';li.dataset.id=id;if(dedupeKey)li.dataset.key=dedupeKey;
  li.innerHTML=`<div class="ts-card"><span class="ts-icon ${type}">${toastIcons[type]||'i'}</span><div class="ts-copy"><div class="ts-title">${esc(title)}</div>${description?`<div class="ts-desc">${esc(description)}</div>`:''}</div>${dedupeKey==='refreshFail'?'<button class="mini-btn" type="button" data-retry="1">重试</button>':''}<button class="ts-close" type="button" aria-label="关闭通知">✕</button></div>`;
  li.style.transform='translateY(24px) scale(.96)';li.style.opacity='0';
  tsStack.prepend(li);
  while(tsStack.children.length>MAX_TOASTS){const old=tsStack.lastElementChild;if(old._tick)clearInterval(old._tick);old.remove()}
  requestAnimationFrame(()=>{li.style.opacity='1';layoutToasts()});
  const t0=Date.now();
  function dismiss(throwOut=false){
    if(li._tick)clearInterval(li._tick);
    li.dataset.leaving='1';
    li.style.transform=throwOut?'translateX(120%)':'translateY(8px) scale(.97)';
    li.style.opacity='0';
    setTimeout(()=>{li.remove();layoutToasts()},throwOut?300:220);
  }
  li._tick=setInterval(()=>{if(!toastPaused&&Date.now()-t0>=duration)dismiss()},200);
  li.querySelector('.ts-close').addEventListener('click',()=>dismiss(false));
  li.querySelector('[data-retry]')?.addEventListener('click',()=>{dismiss(false);doRefresh(true)});
  let sx=null;
  li.querySelector('.ts-card').addEventListener('pointerdown',e=>{sx=e.clientX});
  li.querySelector('.ts-card').addEventListener('pointerup',e=>{if(sx!==null&&e.clientX-sx>80)dismiss(true);sx=null});
}
const toast=title=>showToast(title,'','success');
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const pad=n=>String(n).padStart(2,'0');
const dsOf=d=>d.getFullYear()+'-'+pad(d.getMonth()+1)+'-'+pad(d.getDate());

/* ===== 站内通知：46 号 notices 两类 + 舱单导入变动（按批次） ===== */
/* 各卡片「只看自己」互不联动，只筛各自卡片；站内通知弹层勾选框反映四者三态并支持一键全选/全取消 */
let mineQueue=false,mineCal=false,mineTracking=false,mineNotice=false;
const mineFlags=()=>[mineQueue,mineCal,mineTracking,mineNotice];
function setNoticePop(open){
  const p=$('#noticePop'),s=$('#popShield');
  p.hidden=!open;s.hidden=!open;
  $('#bellBtn').setAttribute('aria-expanded',String(open));
  const r=p.getBoundingClientRect();
  s.style.top=r.top+'px';s.style.height=r.height+'px';
  if(typeof syncBackTop==='function')syncBackTop();
}
function refreshMineCheckboxes(){
  const on=mineFlags().filter(Boolean).length;
  ['#mineOnly','#calMineOnly','#tkMineOnly','#noticeMineOnly','#popMineOnly'].forEach(s=>{
    const el=$(s);if(!el)return;
    if(s==='#popMineOnly'){el.setAttribute('aria-checked',on===4?'true':on===0?'false':'mixed');el.classList.toggle('mixed',on>0&&on<4)}
    else el.setAttribute('aria-checked',String(el===$('#noticeMineOnly')?mineNotice:({ '#mineOnly':mineQueue,'#calMineOnly':mineCal,'#tkMineOnly':mineTracking })[s]));
  });
}
function setAllMine(v){mineQueue=mineCal=mineTracking=mineNotice=!!v;renderNotices();renderQueue();renderCal();renderTracking();renderTkModal()}
let notices=[];
function focusCard(sel){
  const el=$(sel);if(!el)return;
  el.scrollIntoView({behavior:'smooth',block:'center'});
  el.classList.remove('flash');void el.offsetWidth;el.classList.add('flash');
  setTimeout(()=>el.classList.remove('flash'),2700);
}
/* 只高亮具体那一条记录：内描边 + 淡底，单次平滑滚动，不抖整卡 */
function highlightRow(el){
  if(!el)return;
  el.classList.remove('row-flash');void el.offsetWidth;el.classList.add('row-flash');
  el.scrollIntoView({behavior:'smooth',block:'center'});
  setTimeout(()=>el.classList.remove('row-flash'),2700);
}
/* 全局搜索定位到具体待办：未完成/已完成/历史归档分别处理 */
function locateTodo(t){
  setNoticePop(false);
  if(t.archived){
    closeOverlay();resetHistSearch();
    histMonth='';histRange={start:t.date,end:t.date};
    $('#histMonthText').textContent='全部月份';
    $('#rangeDateText').textContent=fmtRange(histRange);$('#rangeStatus').textContent='已选 1 天';$('#rangeDateBtn').classList.remove('empty');
    renderHist();openOverlay($('#todoHistoryModal'));
    setTimeout(()=>highlightRow($(`#histList [data-todo="${t.id}"]`)?.closest('tr')),80);
    return;
  }
  if(t.done&&!showDone){showDone=true;$('#todoFold').setAttribute('aria-expanded','true');renderTodo()}
  setTimeout(()=>highlightRow($(`#todoList [data-id="${t.id}"],#todoDone [data-id="${t.id}"]`)),80);
}
function visibleNotices(){
  return mineNotice?notices.filter(n=>n.owner===CUR_USER):notices;
}
/* 异常态演示：控制台置 window.__demoState='loading'|'error'|'noauth'|'sendfail' 逐项截图；正式版由接口状态驱动 */
window.__demoState=null;
function demoPlaceholder(){
  const st=window.__demoState;
  if(st==='loading')return '<div class="empty">加载中…</div>';
  if(st==='error')return '<div class="empty">接口加载失败 <button class="mini-btn" type="button" data-demo-retry="1">重试</button></div>';
  if(st==='noauth')return '<div class="empty">无权限查看（需 record:read 权限）</div>';
  return null;
}
function bindDemoRetry(root){$$('[data-demo-retry]',root).forEach(b=>b.onclick=()=>{window.__demoState=null;renderNotices();renderQueue();renderQueueAction();renderFwd();toast('重试成功')})}
window.__setDemoState=st=>{window.__demoState=st||null;renderNotices();renderQueue();renderQueueAction();renderFwd();renderTracking();renderTkModal();renderTodo();renderCal();renderBatches();renderFwdHist();syncAllCounts();return window.__demoState}
function renderNotices(){
  const vs=visibleNotices();
  const active=vs.filter(n=>n.group==='not_entered'), pipe=vs.filter(n=>n.group==='in_pipeline'), mf=vs.filter(n=>n.group==='manifest');
  const overdueCount=active.reduce((s,n)=>s+(n.groupSize||1),0); // 当前筛选分组：5 项 / 8 封（全局口径见 syncAllCounts）
  $('#bellBadge').textContent=(SNAP.notice_counts&&SNAP.notice_counts.total!=null)?SNAP.notice_counts.total:notices.length; // 全局 notice_counts.total，不随「只看自己」变
  const dph=demoPlaceholder();
  if(dph){$('#noticePop').innerHTML=dph;$('#noticeCenter').innerHTML=dph;$('#noticeCenterSub').textContent='加载/异常态';$('#kpiOverdue').innerHTML='-<small>封</small>';$('#bellBadge').textContent='-';bindDemoRetry($('#noticePop'));bindDemoRetry($('#noticeCenter'));return}
  $('#kpiOverdue').innerHTML=((SNAP.notice_counts&&SNAP.notice_counts.overdue_unread!=null)?SNAP.notice_counts.overdue_unread:active.reduce((s,n)=>s+(n.groupSize||1),0))+'<small>封</small>'; // 全局 overdue_unread
  $('#noticeCenterSub').textContent='未进入流程 '+active.length+' · 进流程未转走 '+pipe.length+' · 舱单变动 '+mf.length;
  const row=n=>`<div class="notice-row" data-nid="${esc(n.id)}"><span class="notice-dot ${n.group==='in_pipeline'?'warn':n.group==='manifest'?'ok':''}"></span><div class="notice-main"><div class="s">${esc(n.subject)}</div><div class="m">${esc(n.m)}</div></div>${
    n.kind==='inbox_overdue'
      ? `<button class="mini-btn" data-ack="${esc(n.id)}">标记已处理</button> <button class="mini-btn" data-jump="1">去处置 ›</button>`
      : n.kind==='manifest'
      ? `<button class="mini-btn" data-manifest="1">查看明细 ›</button>`
      : `<button class="mini-btn" data-jump="1">去处置 ›</button>`}</div>`;
  const onCount=mineFlags().filter(Boolean).length;
  $('#noticePop').innerHTML=`<div class="pop-head"><span>站内通知</span><span class="sub" style="font-size:12px;color:var(--text-sub);font-weight:400;margin-left:auto;margin-right:12px">共 ${vs.length} 项</span>
    <label class="check" style="font-size:12px"><button class="cbx ${onCount>0&&onCount<4?'mixed':''}" type="button" role="checkbox" aria-checked="${onCount===4?'true':onCount===0?'false':'mixed'}" id="popMineOnly" title="全部取消 / 全部勾选 / 部分勾选（一键全选或全取消）"><span class="fill"></span><svg viewBox="0 0 18 18"><path d="M4.25 9.25 L7.25 12.25 L13.75 5.75"/></svg></button>只看自己</label></div>
    <div class="pop-group">未进入自动转发流程（${active.length} 项 / 超期未读 ${overdueCount} 封）</div>${active.map(row).join('')||'<div class="empty">暂无</div>'}
    <div class="pop-group warn">进入流程却没转走（${pipe.length} 项）</div>${pipe.map(row).join('')||'<div class="empty">暂无</div>'}
    <div class="pop-group ok">舱单导入变动（${mf.length} 项）</div>${mf.map(row).join('')||'<div class="empty">暂无</div>'}`;
  $('#popMineOnly').addEventListener('click',e=>{
    e.stopPropagation();
    setAllMine(mineFlags().filter(Boolean).length!==4);
    // 重渲染会替换弹层 DOM，保持打开状态与三态显示
    setNoticePop(true);refreshMineCheckboxes();
  });
  $('#noticeCenter').innerHTML=`<div class="notice-block"><div class="notice-title">未进入自动转发流程 <span style="margin-left:auto">${active.length} 项 · 需人工处理</span></div>${active.map(row).join('')||'<div class="empty">没有超过 5 分半未处理的邮件</div>'}</div>
    <div class="notice-block"><div class="notice-title warn">进入流程却没转走 <span style="margin-left:auto">${pipe.length} 项 · 点处置跳转</span></div>${pipe.map(row).join('')||'<div class="empty">暂无</div>'}</div>
    <div class="notice-block"><div class="notice-title">舱单导入变动 <span style="margin-left:auto">${mf.length} 项 · 按批次查看</span></div>${mf.map(row).join('')||'<div class="empty">暂无最新变动</div>'}</div>`;
  $$('[data-ack]').forEach(b=>b.addEventListener('click',async e=>{
    e.stopPropagation();
    const id=b.dataset.ack;
    const row=inboxRows.find(x=>x.id===id);
    let resp={ok:false,reason:'缺少该通知对应的邮件记录'};
    if(row){try{resp=await apiPost('api/dashboard/mail_action',{ref:row.ref,action:'ack_inbox'})}catch(err){resp={ok:false,reason:'网络异常：'+(err.message||'请稍后重试')}}}
    if(resp&&resp.ok){await refreshData(false);setNoticePop(!$('#noticePop').hidden);showToast('已标记已处理','该组回复链已整组标记，通知已撤下','success')}
    else showToast('标记失败 '+(resp&&resp.reason?resp.reason:'请稍后重试'),'','error');
  }));
  $$('[data-jump]').forEach(b=>b.addEventListener('click',e=>{
    e.stopPropagation();
    const n=notices.find(x=>x.id===b.closest('[data-nid]')?.dataset.nid);
    qaFilter=({pool:'pool',error:'error',manual:'manual',inbox_overdue:'inbox'})[n?.kind]||'all';
    $$('#qaTabs button').forEach(x=>x.classList.toggle('active',x.dataset.q===qaFilter));
    renderQueueAction();openOverlay($('#queueActionModal'));
  }));
  $$('[data-manifest]').forEach(b=>b.addEventListener('click',()=>{
    setNoticePop(false);
    if(openBatch<0&&batches.length){openBatch=0;renderBatches()}
    focusCard('#batchCard');
    showToast('已定位最新舱单导入变动','按批次展示更新结果与新增客编','info');
  }));
}
/* 各卡片「只看自己」独立筛选，仅通知弹层反映三态 */
$('#mineOnly').addEventListener('click',()=>{mineQueue=!mineQueue;renderQueue();refreshMineCheckboxes()});
$('#calMineOnly').addEventListener('click',()=>{mineCal=!mineCal;renderCal();refreshMineCheckboxes()});
$('#tkMineOnly').addEventListener('click',()=>{mineTracking=!mineTracking;renderTracking();renderTkModal();refreshMineCheckboxes()});
$('#noticeMineOnly').addEventListener('click',()=>{mineNotice=!mineNotice;renderNotices();refreshMineCheckboxes()});
$('#bellBtn').addEventListener('click',e=>{e.stopPropagation();setNoticePop($('#noticePop').hidden)});
$('#popShield').addEventListener('click',()=>setNoticePop(false));
document.addEventListener('click',e=>{
  if($('#noticePop').hidden)return;
  if(e.target.closest('#noticePop')||e.target.closest('#bellBtn'))return;
  setNoticePop(false);
});

/* ===== 三队列明细 ===== */
/* 发件人 f 以真实邮件 REAL_MAILS 为准，避免处置台与抽屉显示不一致 */
let queueRows=[];
/* 未进入自动转发流程的邮件（同样可在邮件处置台处置、看真实邮件并长按转发） */
let inboxRows=[];
queueRows.forEach((r,i)=>r._key='q'+i);
inboxRows.forEach((r,i)=>r._key='i'+i);
const qaAllRows=()=>[...queueRows,...inboxRows];
function findQaRow(key){const r=qaAllRows().find(x=>x._key===key);if(!r)return null;const arr=queueRows.includes(r)?queueRows:inboxRows;return {r,arr,idx:arr.indexOf(r)}}
let queueFilter='all',qaFilter='all';
function poolMetaHtml(r,cols=6){
  if(r.k!=='pool')return '';
  return r.stopped
    ? `<tr class="pool-meta"><td colspan="${cols}">已重试 ${r.retries}/${r.maxRetries} 次 · <span class="retry-stopped">已达重试上限，不再重试（需人工处理）</span></td></tr>`
    : `<tr class="pool-meta"><td colspan="${cols}">已重试 ${r.retries}/${r.maxRetries} 次 · 下次重试 ${r.nextRetry||'—'}（每 5 分钟重判）</td></tr>`;
}
function renderQueue(){
  const dph=demoPlaceholder();if(dph){$('#queueRows').innerHTML='<tr><td colspan="6">'+dph+'</td></tr>';$('#queueInfo').textContent='-';bindDemoRetry($('#queueRows'));return}
  const rows=queueRows.filter(r=>(queueFilter==='all'||r.k===queueFilter)&&(!mineQueue||r.o===CUR_USER));
  $('#queueRows').innerHTML=rows.length?rows.map(r=>`<tr data-qrow="${queueRows.indexOf(r)}"><td><span class="tag ${r.tag}">${r.q}</span></td><td class="qa-title" title="${esc(r.s)}（点击查看邮件情况）" data-mail-key="${esc(r._key)}">${esc(r.s)}</td><td>${esc(r.f)}</td><td>${esc(r.o)}</td><td>${r.t}</td><td title="${esc(r.st)}">${esc(r.st)}</td></tr>${queueFilter==='pool'?poolMetaHtml(r,6):''}`).join('')
    :'<tr><td colspan="6" style="text-align:center;color:var(--text-sub);padding:22px">没有符合条件的记录</td></tr>';
  $('#queueInfo').textContent='共 '+rows.length+' 条';
  $$('#queueRows .qa-title').forEach(el=>{
    const open=()=>{if(!$('#mailDrawer').hidden)return;const f=findQaRow(el.dataset.mailKey);if(f)openMailDrawer(f.r)};
    el.addEventListener('click',e=>{e.stopPropagation();open()});
    el.addEventListener('contextmenu',e=>{e.preventDefault();e.stopPropagation();open()});
  });
}
function setQueueTab(q){
  queueFilter=q;
  $$('#queueTabs button').forEach(x=>x.classList.toggle('active',x.dataset.q===q));
  renderQueue();
}
$$('#queueTabs button').forEach(b=>b.addEventListener('click',()=>setQueueTab(b.dataset.q)));
/* 三队列处置台：仿 ActionButton 状态机 idle → pending（转圈防重点）→ success / 失败回滚 */
const QA_ACTIONS={
  pool:[
    {label:'立即重判',pending:'重判中',success:'已转发',act:'立即重判'},
    {label:'转人工',pending:'转交中',success:'已转人工',act:'转人工处理'}
  ],
  error:[
    {label:'重试转发',pending:'转发中',success:'已发出',act:'重试转发'},
    {label:'标记已处理',pending:'处理中',success:'已处理',act:'标记已处理'}
  ],
  manual:[
    {label:'确认放行',pending:'放行中',success:'已放行',act:'确认放行',title:'人工确认邮件无误，允许按既定规则转发给对应公司，并移出待确认队列'},
    {label:'退回重判',pending:'退回中',success:'已退回',act:'退回重判',title:'不直接发出，退回「未发出」队列重新按规则重判路由'}
  ],
  inbox:[
    {label:'标记已处理',pending:'处理中',success:'已处理',act:'标记已处理'},
    {label:'转人工',pending:'转交中',success:'已转人工',act:'转人工处理'}
  ]
};
const QA_SUCCESS_MSG={
  '立即重判':'重判成功 已转发',
  '转人工处理':'转人工成功 已进入人工待确认队列',
  '重试转发':'转发成功 已发出',
  '标记已处理':'标记成功 已处理并归档',
  '确认放行':'放行成功 已按既定规则转发',
  '退回重判':'退回成功 已重新进入未发出队列等待重判'
};
const QA_FAIL_REASON={
  '立即重判':'缺少箱号：该客编在主库无对应箱号，无法生成转发邮件',
  '重试转发':'收件人被拒：目标邮箱返回 SMTP 550，请核对收件人后重试',
  '标记已处理':'记录仍被其他会话锁定，暂时无法标记，请稍后重试',
  '确认放行':'缺少箱号：无法按既定规则匹配转发目标，请先补全主库箱号',
  '退回重判':'未发出池暂时不可写（队列繁忙），无法退回，请稍后重试'
  // 「转人工处理」只要能进人工待确认就不算失败，无失败分支
};
const QA_MOVE={
  '转人工处理':{q:'人工待确认',k:'manual',st:'待人工确认',tag:'',clearRetries:true},
  '退回重判':{q:'未发出',k:'pool',st:'未转走 · 待重判',tag:'warn',setRetries:true}
};
async function runQaAction(btn,rowKey,act,pendingLabel,successLabel){
  if(btn.dataset.state==='pending')return;
  const f=findQaRow(rowKey);if(!f)return;
  const r=f.r;
  const mapAct={'立即重判':'requeue','重试转发':'retry','标记已处理':(r.k==='inbox'?'ack_inbox':'resolve'),'转人工处理':'to_manual','确认放行':'release','退回重判':'return_pool'};
  btn.dataset.state='pending';btn.disabled=true;btn.setAttribute('aria-busy','true');btn.setAttribute('aria-disabled','true');
  btn.querySelector('.qa-label').textContent=pendingLabel;
  let resp=null;
  try{resp=await apiPost('api/dashboard/mail_action',{ref:r.ref,action:mapAct[act]||act})}
  catch(err){resp={ok:false,reason:'网络异常：'+(err.message||'请稍后重试')}}
  if(!resp||!resp.ok){
    btn.dataset.state='idle';btn.disabled=false;btn.removeAttribute('aria-busy');btn.removeAttribute('aria-disabled');
    btn.querySelector('.qa-label').textContent=btn.dataset.label;
    showToast(act+'失败 '+(resp&&resp.reason?resp.reason:'请稍后重试'),'','error');
    return;
  }
  btn.dataset.state='success';btn.disabled=false;btn.removeAttribute('aria-busy');btn.removeAttribute('aria-disabled');
  btn.querySelector('.qa-label').textContent=successLabel;
  showToast(QA_SUCCESS_MSG[act]||(act+'成功'),resp.msg&&resp.msg!==QA_SUCCESS_MSG[act]?resp.msg:'','success');
  const mv=QA_MOVE[act],oldSub=r.s;
  setTimeout(async()=>{
    await refreshData(false);
    if(mv){
      qaFilter=mv.k;
      $$('#qaTabs button').forEach(x=>x.classList.toggle('active',x.dataset.q===qaFilter));
      renderQueueAction();
      const tr=[...$$('#qaBody tbody tr')].find(x=>x.querySelector('.qa-title')?.textContent===oldSub);
      if(tr){tr.classList.remove('row-flash');void tr.offsetWidth;tr.classList.add('row-flash');setTimeout(()=>tr.classList.remove('row-flash'),2600)}
    }
  },450);
}
/* 处置台右键标题 → 右侧抽屉展示邮件情况（主题/发件人/收件人/正文/附件） */
let REAL_MAILS={};
/* 仿 MultiSelect：多选公司、chips（最多 2 个 + N）、一键清除、勾选菜单 */
let mdCompanies=[];
const MD_COMPANIES=()=>Object.keys(COMPANY_MAIL);
function renderMdMulti(){
  const vis=mdCompanies.slice(0,2),more=mdCompanies.length-vis.length;
  $('#mdMsValue').innerHTML=mdCompanies.length
    ? vis.map(c=>`<span class="ms-chip">${esc(c)}</span>`).join('')+(more?`<span class="ms-more">+${more}</span>`:'')
    : '<span class="ms-placeholder">选择公司</span>';
  $('#mdMsClear').hidden=!mdCompanies.length;
  $('#mdMsMenu').innerHTML=MD_COMPANIES().map(c=>`<button type="button" class="ms-opt" role="option" data-c="${esc(c)}" aria-selected="${mdCompanies.includes(c)}"><span class="ms-box">${mdCompanies.includes(c)?'✓':''}</span><span class="ms-label">${esc(c)}</span><span class="ms-sub">${esc(COMPANY_OWNER[c])}</span></button>`).join('');
}
function setMdMenu(open){
  $('#mdMsMenu').hidden=!open;$('#mdMsTrigger').setAttribute('aria-expanded',String(open));
}
$('#mdMsTrigger').addEventListener('click',e=>{e.stopPropagation();setMdMenu($('#mdMsMenu').hidden)});
$('#mdMsTrigger').addEventListener('keydown',e=>{if((e.key==='Enter'||e.key===' ')&&e.target.id==='mdMsTrigger'){e.preventDefault();setMdMenu($('#mdMsMenu').hidden)}});
$('#mdMsClear').addEventListener('click',e=>{e.stopPropagation();mdCompanies=[];renderMdMulti();if(typeof syncMdFields==='function')syncMdFields()});
$('#mdMsMenu').addEventListener('click',e=>{
  e.stopPropagation();
  const b=e.target.closest('.ms-opt');if(!b)return;
  const c=b.dataset.c;
  mdCompanies=mdCompanies.includes(c)?mdCompanies.filter(x=>x!==c):[...mdCompanies,c];
  renderMdMulti();if(typeof syncMdFields==='function')syncMdFields();
});
document.addEventListener('pointerdown',e=>{if($('#mdMsMenu')&&!$('#mdMsMenu').hidden&&!$('#mdMsRoot').contains(e.target))setMdMenu(false)});
renderMdMulti();
/* 仿 Hold to confirm：线性进度填充，提前松开回弹，满 1.2s 触发发送 */
const HOLD_MS=1200;
let holdRaf=null,holdStart=0,holdProgress=0,holdSrc=null;
function holdRewind(){
  cancelAnimationFrame(holdRaf);
  const t0=performance.now(),from=holdProgress;
  const step=now=>{
    const k=Math.min(1,(now-t0)/220);
    holdProgress=from*(1-k);
    $('#mdHoldFill').style.width=(holdProgress*100)+'%';
    if(k<1)holdRaf=requestAnimationFrame(step);
  };
  holdRaf=requestAnimationFrame(step);
}
function holdBegin(src){
  const btn=$('#mdHoldBtn');
  if(holdSrc||btn.dataset.state==='done')return;
  if(!mdCompanies.length&&!($('#mdTo')?.value||'').trim()){showToast('请先选择负责公司','','error',1600,'mdNoCompany');return}
  holdSrc=src;btn.dataset.state='holding';
  cancelAnimationFrame(holdRaf);
  holdStart=performance.now()-holdProgress*HOLD_MS;
  const step=now=>{
    holdProgress=Math.min(1,(now-holdStart)/HOLD_MS);
    $('#mdHoldFill').style.width=(holdProgress*100)+'%';
    if(holdProgress>=1){holdComplete();return}
    holdRaf=requestAnimationFrame(step);
  };
  holdRaf=requestAnimationFrame(step);
}
function holdRelease(){
  if(!holdSrc)return;
  holdSrc=null;$('#mdHoldBtn').dataset.state='idle';holdRewind();
}
async function holdComplete(){
  holdSrc=null;cancelAnimationFrame(holdRaf);
  const btn=$('#mdHoldBtn'),face=$('#mdHoldFace'),fill=$('#mdHoldFill');
  if(window.__demoState==='sendfail'){
    showToast('发送失败','目标邮箱返回 SMTP 550，请核对收件人后重试','error');
    btn.dataset.state='idle';face.textContent='长按进行发送';holdProgress=0;fill.style.width='0';return;
  }
  const uniqJoin=arr=>[...new Set(arr.flatMap(x=>String(x).split(/[,，]\s*/).map(s=>s.trim()).filter(Boolean)))].join(', ');
  const sub=(($('#mdSubject')?.value)||mdInfo?.subject||'').trim();
  const to=(($('#mdTo')?.value)||uniqJoin(mdCompanies.map(c=>((COMPANY_MAIL[c]||{}).to||[])))).trim();
  const cc=(($('#mdCc')?.value)||uniqJoin(mdCompanies.map(c=>((COMPANY_MAIL[c]||{}).cc||[])))).trim();
  if(!mdCompanies.length&&!to){showToast('请先选择负责公司','','error',1600,'mdNoCompany');btn.dataset.state='idle';face.textContent='长按进行发送';holdProgress=0;fill.style.width='0';return}
  if(!mdInfo||!mdInfo.ref){showToast('发送失败','缺少邮件记录标识，请重新打开邮件情况','error');btn.dataset.state='idle';face.textContent='长按进行发送';holdProgress=0;fill.style.width='0';return}
  if(!to){showToast('发送失败','收件人不能为空（未选公司时请填写收件人）','error');btn.dataset.state='idle';face.textContent='长按进行发送';holdProgress=0;fill.style.width='0';return}
  holdProgress=1;btn.dataset.state='sending';btn.disabled=true;btn.setAttribute('aria-busy','true');face.textContent='发送中…';fill.style.width='100%';
  const keep=mdAtts.filter(a=>a.orig).map(a=>a.index);
  const uploads=mdAtts.filter(a=>a.token).map(a=>a.token);
  let resp=null;
  try{resp=await apiPost('api/dashboard/mail_forward',{ref:mdInfo.ref,subject:sub,to,cc,body:($('#mdBody')?.value)??mdInfo.body??'',companies:mdCompanies,keep_attachments:keep,attachments:uploads})}
  catch(err){resp={ok:false,reason:'网络异常：'+(err.message||'请稍后重试')}}
  btn.disabled=false;btn.removeAttribute('aria-busy');
  if(!resp||!resp.ok){
    showToast('发送失败',(resp&&resp.reason)||'请稍后重试','error',4600);
    btn.dataset.state='idle';face.textContent='长按进行发送';holdProgress=0;fill.style.width='0';return;
  }
  btn.dataset.state='done';fill.style.width='100%';face.textContent='已发送';
  const from=resp.from||mdSenderMail();
  const finalTo=resp.to||to,finalCc=resp.cc||cc;
  const attTxt=mdAtts.length?` · 附件 ${mdAtts.length} 个`:'';
  showToast('已发送'+(mdCompanies.length?`（${mdCompanies.length} 家公司）`:'')+(resp.dedup?' · 幂等命中':'')+` · ${from} → ${finalTo} · 主题：${sub}${finalCc?' · 抄送：'+finalCc:''}${attTxt}`,'','success',5200);
  setTimeout(async()=>{btn.dataset.state='idle';face.textContent='长按进行发送';holdProgress=0;fill.style.width='0';await refreshData(false)},1800);
}
(function bindHold(){
  const btn=$('#mdHoldBtn');
  btn.addEventListener('pointerdown',e=>{
    if(!e.isPrimary||e.button!==0||!e.pointerType)return;
    btn.setPointerCapture(e.pointerId);holdBegin('pointer');
  });
  btn.addEventListener('pointermove',e=>{
    if(holdSrc!=='pointer')return;
    const b=btn.getBoundingClientRect(),slack=24;
    if(e.clientX<b.left-slack||e.clientX>b.right+slack||e.clientY<b.top-slack||e.clientY>b.bottom+slack)holdRelease();
  });
  ['pointerup','pointercancel','lostpointercapture','blur'].forEach(t=>btn.addEventListener(t,holdRelease));
  btn.addEventListener('keydown',e=>{if((e.key===' '||e.key==='Enter')&&!e.repeat){e.preventDefault();holdBegin('key')}});
  btn.addEventListener('keyup',e=>{if(e.key===' '||e.key==='Enter'){e.preventDefault();holdRelease()}});
  btn.addEventListener('contextmenu',e=>e.preventDefault());
})();
/* 邮件抽屉：真实邮件 + 可编辑转发 / 在原上游邮件上回复 */
let mdInfo=null,mdMode='default',mdEdited={to:false,cc:false,subject:false,body:false},mdAtts=[];
const extractMail=s=>(String(s||'').match(/[\w.+-]+@[\w.-]+/)||[''])[0];
const mdSenderMail=()=>OWNER_MAIL[COMPANY_OWNER[mdCompanies[0]]]||OWNER_MAIL[CUR_USER];
function renderMdAtts(){
  $('#mdAttList').innerHTML=mdAtts.map((a,i)=>`<span class="md-att-chip">📎 ${esc(a.name)} <span class="sub">(${esc(a.type)})</span><button type="button" data-att-del="${i}" aria-label="移除附件">✕</button></span>`).join('')||'<span class="sub">无附件</span>';
  $$('[data-att-del]',$('#mdAttList')).forEach(b=>b.onclick=()=>{const i=+b.dataset.attDel,a=mdAtts[i];if(a&&a.token){apiPost('api/dashboard/attachment_delete',{token:a.token}).catch(()=>{})}mdAtts.splice(i,1);renderMdAtts()});
}
function syncMdFields(){
  if(!mdInfo)return;
  $('#mdDefaultView').hidden=mdMode!=='default';
  $('#mdEditView').hidden=mdMode==='default';
  if(mdMode==='default')return;
  const uniqJoin=arr=>[...new Set(arr.flatMap(x=>String(x).split(/[,，]\s*/).map(s=>s.trim()).filter(Boolean)))].join(', ');
  if(!mdEdited.subject)$('#mdSubject').value=mdInfo.subject||'';
  if(!mdEdited.body)$('#mdBody').value=mdInfo.body||'';
  if(!mdEdited.to)$('#mdTo').value=uniqJoin(mdCompanies.map(c=>((COMPANY_MAIL[c]||{}).to||[])));
  if(!mdEdited.cc)$('#mdCc').value=uniqJoin(mdCompanies.map(c=>((COMPANY_MAIL[c]||{}).cc||[])));
  $('#mdModeNote').textContent='改后转发：可编辑主题 / 收件人 / 抄送 / 正文 / 附件，默认按负责人邮箱发送（不展示发件邮箱输入框）；选公司自动带入真实收件人，手动改过不覆盖。';
  syncMdClearBtns();
}
function syncMdClearBtns(){
  $('#mdToClear').hidden=!($('#mdTo')?.value||'').trim();
  $('#mdCcClear').hidden=!($('#mdCc')?.value||'').trim();
}
async function openMailDrawer(r){
  mdInfo=null;mdMode='default';mdEdited={to:false,cc:false,subject:false,body:false};mdAtts=[];
  $('#mdTitle').textContent='邮件情况 · '+r.s;
  $('#mailDrawerBody').innerHTML='<div class="empty">正在读取真实邮件（邮箱只读抓取，不置已读）…</div>';
  mdDownInside=true;openOverlay($('#mailDrawer'));
  let resp=null;
  try{resp=await apiGet('api/dashboard/mail_detail?ref='+encodeURIComponent(r.ref||''))}
  catch(err){resp={ok:false,reason:'网络异常：'+(err.message||'请稍后重试')}}
  if(!resp||!resp.ok||!resp.mail){
    $('#mailDrawerBody').innerHTML='<div class="empty">读取邮件失败：'+esc((resp&&resp.reason)||'请稍后重试')+' <button class="mini-btn" type="button" id="mdRetry">重试</button></div>';
    const rb=$('#mdRetry');if(rb)rb.onclick=()=>openMailDrawer(r);
    return;
  }
  const mail=resp.mail;
  mdInfo={ref:r.ref,subject:mail.subject||r.s,from:mail.from||r.sender_full||r.f,to:mail.to||'',cc:mail.cc||'',date:mail.date||'',body:mail.body||'',att:mail.att||[],uid:mail.uid||'',queue:r.q,status:r.st};
  mdMode='default';mdEdited={to:false,cc:false,subject:false,body:false};
  mdAtts=mdInfo.att.map((a,i)=>({name:a.name,type:a.type,index:(typeof a.index==='number'?a.index:i),orig:true}));
  $('#mdTitle').textContent='邮件情况 · '+r.s;
  $('#mailDrawerBody').innerHTML=`<div class="mail-detail">
    <div style="font-size:12px;color:var(--text-sub);margin-bottom:10px">处置对象：${esc(r.s)} · 真实邮件来源：邮箱只读抓取 UID ${esc(mdInfo.uid||'-')}（不置已读）</div>
    <dl><dt>原始主题</dt><dd>${esc(mdInfo.subject)}</dd><dt>发件人</dt><dd>${esc(mdInfo.from)}</dd><dt>收件人</dt><dd>${esc(mdInfo.to||'-')}</dd><dt>抄送</dt><dd>${esc(mdInfo.cc||'-')}</dd><dt>到达时间</dt><dd>${esc(mdInfo.date||'-')}</dd><dt>所属队列</dt><dd>${esc(r.q)} · ${esc(r.st)}</dd></dl>
    <div class="seg md-mode" id="mdMode" role="group" aria-label="邮件抽屉模式"><button class="active" type="button" data-mode="default" aria-pressed="true">默认</button><button type="button" data-mode="forward" aria-pressed="false">改后转发</button></div>
    <div id="mdDefaultView" style="margin-top:12px">
      <div style="font-weight:600;margin-bottom:8px">正文</div>
      <div class="mail-body">${esc(mdInfo.body)||'<span class="sub">（正文为空）</span>'}</div>
      <div style="font-weight:600;margin:16px 0 8px">附件（${mdInfo.att.length}）</div>
      ${mdInfo.att.map((a,i)=>`<div class="mail-att"><span>📎</span><span style="flex:1">${esc(a.name)} <span class="sub">(${esc(a.type)})</span></span><button class="mini-btn" type="button" data-preview-idx="${i}">在线预览</button></div>`).join('')||'<div class="empty">无附件</div>'}
    </div>
    <div id="mdEditView" hidden="">
      <div class="md-note" id="mdModeNote"></div>
      <div class="md-edit" style="margin-top:12px">
        <label>主题<input id="mdSubject" type="text"></label>
        <div class="md-row">
          <div class="md-field"><label>收件人<input id="mdTo" type="text" placeholder="选公司自动填入，或直接修改"></label><button class="md-x" id="mdToClear" type="button" aria-label="清空收件人" hidden="">✕</button></div>
          <div class="md-field"><label>抄送人<input id="mdCc" type="text" placeholder="选公司自动填入，或直接修改"></label><button class="md-x" id="mdCcClear" type="button" aria-label="清空抄送人" hidden="">✕</button></div>
        </div>
        <label>正文<textarea id="mdBody"></textarea></label>
        <div><div style="font-size:12px;color:var(--text-sub);margin-bottom:6px">附件（可移除 / 追加，仅支持 .pdf / .xls / .xlsx）</div><div class="md-att-edit"><span id="mdAttList"></span><button class="mini-btn" id="mdAddAtt" type="button">+ 添加附件</button><input type="file" id="mdFileInput" accept=".pdf,.xls,.xlsx" multiple hidden></div></div>
      </div>
    </div>
  </div>`;
  $$('#mdMode button').forEach(b=>b.onclick=()=>{
    mdMode=b.dataset.mode;
    $$('#mdMode button').forEach(x=>{x.classList.toggle('active',x===b);x.setAttribute('aria-pressed',String(x===b))});
    syncMdFields();
  });
  $$('[data-preview-idx]',$('#mdDefaultView')).forEach(b=>b.addEventListener('click',()=>{
    const a=(mdInfo.att||[])[+b.dataset.previewIdx];
    if(a&&a.token&&(a.preview==='pdf'||a.preview==='excel'))openAttPreview(a);
    else showToast('无法在线预览',(a&&a.name?a.name+'：':'')+'仅支持 .pdf / .xls / .xlsx 在线预览','warning');
  }));
  ['mdSubject','mdBody','mdTo','mdCc'].forEach(id=>$('#'+id).addEventListener('input',()=>{
    mdEdited[id.slice(2).toLowerCase()]=true;
    if(id==='mdTo'||id==='mdCc')syncMdClearBtns();
  }));
  $('#mdToClear').onclick=()=>{$('#mdTo').value='';mdEdited.to=true;syncMdClearBtns();$('#mdTo').focus()};
  $('#mdCcClear').onclick=()=>{$('#mdCc').value='';mdEdited.cc=true;syncMdClearBtns();$('#mdCc').focus()};
  $('#mdAddAtt').onclick=()=>$('#mdFileInput').click();
  $('#mdFileInput').onchange=async e=>{
    for(const f of [...e.target.files]){
      const fd=new FormData();fd.append('file',f);
      let up=null;
      try{up=await apiPostForm('api/dashboard/attachment_upload',fd)}catch(err){up={ok:false,reason:'网络异常：'+(err.message||'请稍后重试')}}
      if(up&&up.ok&&up.meta){mdAtts.push({name:up.meta.name,type:up.meta.type,token:up.meta.token,size:up.meta.size});renderMdAtts()}
      else showToast('附件添加失败 '+(f.name||''),(up&&up.reason)||'','error');
    }
    e.target.value='';
  };
  renderMdAtts();syncMdFields();
}
/* ===== 任务50 R8：附件在线预览（PDF 走内置文件流；Excel 走后端分页 HTML；均凭 HMAC token，不置 Seen） ===== */
function fmtAttSize(n){
  n=Number(n||0);
  if(!isFinite(n)||n<=0)return '';
  if(n>=1048576)return (n/1048576).toFixed(1)+' MB';
  if(n>=1024)return Math.round(n/1024)+' KB';
  return n+' B';
}
function openAttPreview(a){
  if(!a||!a.token||!mdInfo||!mdInfo.ref){showToast('无法在线预览','缺少附件访问令牌，请重新打开邮件','error');return;}
  const qs='token='+encodeURIComponent(a.token)+'&ref='+encodeURIComponent(mdInfo.ref);
  $('#attvTitle').textContent='附件预览 · '+(a.name||'');
  $('#attvMeta').innerHTML='<span class="nm">📎 '+esc(a.name||'')+'</span><span class="sub">'+esc(a.type||'')+(fmtAttSize(a.size)?' · '+fmtAttSize(a.size):'')+'</span>';
  const body=$('#attvBody');
  if(a.preview==='pdf'){
    const href=_apiUrl('api/dashboard/attachment_stream?'+qs);
    body.innerHTML='<iframe class="attv-frame" title="PDF 预览：'+esc(a.name||'')+'" src="'+esc(href)+'"></iframe>';
  }else if(a.preview==='excel'){
    const href=_apiUrl('api/dashboard/attachment_preview?'+qs);
    body.innerHTML='<iframe class="attv-frame" title="Excel 预览：'+esc(a.name||'')+'" src="'+esc(href)+'"></iframe>';
  }else{
    body.innerHTML='<div class="empty">该附件类型暂不支持在线预览（仅支持 .pdf / .xls / .xlsx）</div>';
  }
  openOverlay($('#attPreviewModal'));
}
function resetHold(){
  holdSrc=null;cancelAnimationFrame(holdRaf);holdProgress=0;
  const btn=$('#mdHoldBtn');if(btn){btn.dataset.state='idle';$('#mdHoldFill').style.width='0';$('#mdHoldFace').textContent='长按进行发送'}
  setMdMenu(false);
}
function syncScrim(){
  const any=[...$$('.modal:not([hidden])'),...$$('.drawer:not([hidden])')];
  $('#scrim').hidden=any.length===0;
  const ws=$('.workspace');
  if(any.length){if(ws)ws.style.overflow='hidden'}
  else{
    if(ws)ws.style.overflow='';
    if(_overlayPrevFocus&&document.contains(_overlayPrevFocus)){try{_overlayPrevFocus.focus({preventScroll:true})}catch(e){}}
    _overlayPrevFocus=null;
  }
  if(typeof syncBackTop==='function')syncBackTop();
}
function closeDrawerEl(d){
  if(!d||d.hidden)return;
  if(d._hideTimer)clearTimeout(d._hideTimer);
  d.classList.remove('in');
  d._hideTimer=setTimeout(()=>{d.hidden=true;d._hideTimer=null;syncScrim()},280);
}
function closeMailDrawer(){
  resetHold();
  const d=$('#mailDrawer');
  if(d.hidden){syncScrim();return}
  closeDrawerEl(d);
}
$$('#mailDrawer [data-close]').forEach(b=>b.addEventListener('click',e=>{
  e.stopImmediatePropagation();e.stopPropagation();closeMailDrawer();
}));
let mdDownInside=false;
document.addEventListener('pointerdown',e=>{mdDownInside=!!e.target.closest('#mailDrawer')});
document.addEventListener('click',e=>{
  if($('#mailDrawer').hidden){mdDownInside=false;return}
  const startedInside=mdDownInside;mdDownInside=false;
  // 在抽屉内按下并拖选到抽屉外松手，或刚触发打开抽屉的那次点击：不视作「点击外部」
  if(startedInside||e.target.closest('#mailDrawer,#toastRegion,.toast-region'))return;
  closeMailDrawer();
});
function renderQueueAction(){
  const dph=demoPlaceholder();if(dph){$('#qaBody').innerHTML=dph;$('#qaStatus').textContent='-';bindDemoRetry($('#qaBody'));return}
  const rows=qaAllRows().filter(r=>qaFilter==='all'||r.k===qaFilter);
  $('#qaStatus').textContent='共 '+rows.length+' 条待处理';
  $('#qaHint').hidden=qaFilter!=='manual';
  if(qaFilter==='manual')$('#qaHint').innerHTML='<b>确认放行</b>：人工确认邮件无误，允许按既定规则转发给对应公司，并移出待确认队列；<b>退回重判</b>：不直接发出，退回「未发出」队列重新按规则重判路由。';
  $('#qaBody').innerHTML=rows.length?`<table><thead><tr><th>队列</th><th>主题 / 对象</th><th>发件人</th><th>负责人</th><th>时间</th><th>状态</th><th>操作</th></tr></thead><tbody>${
    rows.map(r=>{
      const k=r._key;
      const acts=`<button class="mini-btn qa-mail" type="button" data-mail-key="${esc(k)}" title="查看真实邮件情况（也可右键标题）">邮件情况</button> `+(QA_ACTIONS[r.k]||[]).map(a=>`<button class="mini-btn qa-act" type="button" data-qa="${esc(a.act)}" data-key="${esc(k)}" data-label="${esc(a.label)}" data-pending="${esc(a.pending)}" data-success="${esc(a.success)}" ${a.title?`title="${esc(a.title)}"`:''}><span class="qa-label">${a.label}</span><span class="qa-arrow">›</span><span class="qa-spin"></span><span class="qa-tick">✓</span></button>`).join(' ');
      const sender=r.f;
      return `<tr><td><span class="tag ${r.tag}">${r.q}</span></td><td class="qa-title" title="右键（或点击）标题查看邮件情况" data-mail-key="${esc(k)}">${esc(r.s)}</td><td title="${esc(r.sender_full||r.f)}">${esc(sender)}</td><td>${esc(r.o)}</td><td>${r.t}</td><td title="${esc(r.st)}">${esc(r.st)}</td><td style="white-space:nowrap">${acts}</td></tr>${qaFilter==='pool'?poolMetaHtml(r,7):''}`;
    }).join('')
  }</tbody></table>`:'<div class="empty">该队列已清空</div>';
  $$('[data-qa]',$('#qaBody')).forEach(b=>b.addEventListener('click',()=>runQaAction(b,b.dataset.key,b.dataset.qa,b.dataset.pending,b.dataset.success)));
  $$('.qa-title,[data-mail-key]',$('#qaBody')).forEach(el=>{
    const open=()=>{if(!$('#mailDrawer').hidden)return;const f=findQaRow(el.dataset.mailKey);if(f)openMailDrawer(f.r)};
    el.addEventListener('contextmenu',e=>{e.preventDefault();open()});
    el.addEventListener('click',open);
  });
}
$('#queueModalOpen').addEventListener('click',()=>{qaFilter='all';$$('#qaTabs button').forEach(x=>x.classList.toggle('active',x.dataset.q==='all'));renderQueueAction();openOverlay($('#queueActionModal'))});
$$('#qaTabs button').forEach(b=>b.addEventListener('click',()=>{qaFilter=b.dataset.q;$$('#qaTabs button').forEach(x=>x.classList.toggle('active',x===b));renderQueueAction()}));

/* ===== 今日已转发明细（新旧库合并、按公司/邮件类型切换） ===== */
let fwdRows=[];
let fwdGroup='all';
/* 任务51 P6：运踪类转发记录补摘要（train N · M 箱）与展开清单；
   映射唯一来源 dashboard_tracking_state（与运踪信息卡片同源），无映射留空、不猜主库 */
function fwdSummaryHtml(r){
  const n=+((r||{}).box_count||0);
  if(!(r&&r.train_no&&n>0))return esc((r&&r.code)||'');
  return `<button class="mini-btn" type="button" data-fwd-train="${esc(r.train_no)}" title="点击展开该班列的客编 / 箱号清单">train ${esc(r.train_no)} · ${n} 箱 ▾</button>`;
}
function fwdDetailHtml(r,cols){
  const n=+((r||{}).box_count||0);
  if(!(r&&r.train_no&&n>0))return '';
  const items=(r.box_list||[]).map(x=>`<tr><td>${esc(x.code||'-')}</td><td>${esc(x.box||'-')}</td></tr>`).join('');
  return `<tr class="fwd-detail" data-fwd-detail="${esc(r.train_no)}"${r.company?` data-fwd-co="${esc(r.company)}"`:''} hidden><td colspan="${cols}" style="padding:6px 10px"><div style="font-size:12px;font-weight:600;color:var(--primary-text);margin-bottom:4px">train ${esc(r.train_no)} · ${n} 箱${r.company?' · '+esc(r.company):''}</div><table><thead><tr><th>客编</th><th>箱号</th></tr></thead><tbody>${items||'<tr><td colspan="2" style="text-align:center;color:var(--text-sub)">无映射</td></tr>'}</tbody></table></td></tr>`;
}
function bindFwdSummary(root){
  $$('[data-fwd-train]',root).forEach(b=>b.addEventListener('click',()=>{
    const tr=b.closest('tr');
    const det=tr&&tr.nextElementSibling;
    if(det&&det.dataset.fwdDetail===b.dataset.fwdTrain)det.hidden=!det.hidden;
  }));
}
function renderFwd(){
  const dph=demoPlaceholder();if(dph){$('#fwdBody').innerHTML=dph;$('#fwdModalTitle').textContent='今日已转发明细（异常态）';bindDemoRetry($('#fwdBody'));return}
  const rs=fwdGroup==='all'?fwdRows:[...fwdRows].sort((a,b)=>String(a[fwdGroup]).localeCompare(String(b[fwdGroup])));
  let html='';
  if(fwdGroup==='company'||fwdGroup==='robot'){
    const groups={};rs.forEach(r=>(groups[r[fwdGroup]]||=[]).push(r));
    html=Object.entries(groups).map(([k,list])=>`<div style="margin-bottom:14px"><div style="font-weight:600;color:var(--primary-text);margin-bottom:6px">${esc(k)} <span style="font-weight:400;color:var(--text-sub)">(${list.length} 封)</span></div>
      <table><thead><tr><th>客编</th><th>箱号</th><th>邮件类型</th><th>负责公司</th><th>时间</th></tr></thead><tbody>${list.map(r=>`<tr><td>${fwdSummaryHtml(r)}</td><td>${esc(r.box||'-')}</td><td>${esc(r.robot)}</td><td>${esc(r.company)}</td><td>${r.t}</td></tr>${fwdDetailHtml(r,5)}`).join('')}</tbody></table></div>`).join('');
  }else{
    html=`<table><thead><tr><th>客编</th><th>箱号</th><th>邮件类型</th><th>负责公司</th><th>时间</th></tr></thead><tbody>${rs.map(r=>`<tr><td>${fwdSummaryHtml(r)}</td><td>${esc(r.box||'-')}</td><td>${esc(r.robot)}</td><td>${esc(r.company)}</td><td>${r.t}</td></tr>${fwdDetailHtml(r,5)}`).join('')}</tbody></table><div style="margin-top:8px;font-size:12px;color:var(--text-sub)">共 ${rs.length} 条（新旧系统合计 · 按本地日期统计）</div>`;
  }
  $('#fwdBody').innerHTML=html;
  bindFwdSummary($('#fwdBody'));
}
$$('#fwdGroup button').forEach(b=>b.addEventListener('click',()=>{fwdGroup=b.dataset.g;$$('#fwdGroup button').forEach(x=>x.classList.toggle('active',x===b));renderFwd()}));
const MODALS=['#fwdModal','#fwdHistoryModal','#todoAddModal','#todoHistoryModal','#unshippedModal','#trackingModal','#queueActionModal','#mailDrawer','#attPreviewModal'];
/* 对话框可访问性：打开时焦点移入首个可聚焦元素、背景滚动锁定、关闭后焦点归还触发元素；Tab 焦点陷阱见下方 keydown */
let _overlayPrevFocus=null;
const FOCUS_SEL='a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';
function _topOverlay(){
  const all=[...$$('.modal:not([hidden]),.drawer:not([hidden])')];
  const open=[...$$('.modal:not([hidden])'),...$$('.drawer:not([hidden])')];
  return open.length?open[open.length-1]:(all.length?all[all.length-1]:null);
}
function openOverlay(el){
  if(el.classList.contains('drawer')){
    if(el._hideTimer){clearTimeout(el._hideTimer);el._hideTimer=null}
    /* 任务51 P9：先显示（初态 translateX(100%)）→ 强制重排 → 加 in，才能产生从右往左的进场过渡 */
    el.hidden=false;
    void el.offsetWidth;
    el.classList.add('in');
  }
  if($('#scrim').hidden)_overlayPrevFocus=document.activeElement;
  setNoticePop(false);
  $('#scrim').hidden=false;el.hidden=false;
  const ws=$('.workspace');if(ws)ws.style.overflow='hidden';
  syncBackTop();
  setTimeout(()=>{
    if(el.hidden)return;
    let list=[];try{list=[...el.querySelectorAll(FOCUS_SEL)].filter(x=>x.getClientRects().length)}catch(e){}
    const t=list[0]||el;
    if(t===el&&!el.hasAttribute('tabindex'))el.setAttribute('tabindex','-1');
    try{t.focus({preventScroll:true})}catch(e){}
  },40);
}
function closeOverlay(){
  if(!$('#mailDrawer').hidden)resetHold();
  $('#scrim').hidden=true;MODALS.forEach(s=>$(s).hidden=true);$('#esPanel').hidden=true;closeDatePops(true);setNoticePop(false);
  $$('.drawer').forEach(d=>{
    if(d._hideTimer)clearTimeout(d._hideTimer);
    if(!d.hidden&&d.classList.contains('in')){
      d.classList.remove('in');
      d._hideTimer=setTimeout(()=>{d.hidden=true;d._hideTimer=null;syncScrim()},280);
    }else d.hidden=true;
  });
  const ws=$('.workspace');if(ws)ws.style.overflow='';
  if(_overlayPrevFocus&&document.contains(_overlayPrevFocus)){try{_overlayPrevFocus.focus({preventScroll:true})}catch(e){}}
  _overlayPrevFocus=null;
  syncBackTop();
}
/* 逐层关闭：通知弹层 → 日期弹层 → 邮件抽屉 → 最上层模态/抽屉 → 遮罩（与 §13.4 / FV-B #18 一致） */
function closeTopOverlay(){
  if(!$('#noticePop').hidden){setNoticePop(false);syncBackTop();return true}
  const pop=document.querySelector('.dp-pop:not([hidden])');
  if(pop){closeDatePops(true);syncBackTop();return true}
  if(!$('#mailDrawer').hidden){closeMailDrawer();syncScrim();return true}
  const open=[...$$('.modal:not([hidden])'),...$$('.drawer:not([hidden])')];
  if(open.length){
    const top=open[open.length-1];
    if(top.id==='mailDrawer')closeMailDrawer();else if(top.classList.contains('drawer'))closeDrawerEl(top);else top.hidden=true;
    syncScrim();return true;
  }
  if(!$('#scrim').hidden){closeOverlay();return true}
  return false;
}
$('#forwardMetric').addEventListener('click',()=>{renderFwd();openOverlay($('#fwdModal'))});
/* 历史转发：搜索客编 / 箱号 / 班列号 + 复用范围日历 */
let FWD_HISTORY=[];
let fhQuery='',fhCompany='';
function renderFwdHist(){
  const dph=demoPlaceholder();if(dph){$('#fhBody').innerHTML=dph;bindDemoRetry($('#fhBody'));return}
  const q=fhQuery.toLowerCase();
  const rs=FWD_HISTORY.filter(x=>(!q||String(x.code||'').toLowerCase().includes(q)||String(x.box||'').toLowerCase().includes(q)||String(x.train||'').toLowerCase().includes(q)||String(x.train_no||'').toLowerCase().includes(q))
    &&(!fhCompany||x.company===fhCompany)
    &&(!fwdHistRange||(x.date>=fwdHistRange.start&&x.date<=fwdHistRange.end)));
  $('#fhStatus').textContent='共 '+rs.length+' 条'+(fhQuery||fhCompany||fwdHistRange?'（已筛选）':'');
  $('#fhBody').innerHTML=rs.length?`<table><thead><tr><th>转发日期</th><th>负责公司</th><th>客编</th><th>箱号</th><th>班列号</th><th>邮件类型</th></tr></thead><tbody>${
    rs.map(x=>`<tr><td>${x.date}</td><td>${esc(x.company)}</td><td>${(+x.box_count>0&&x.train_no)?fwdSummaryHtml(x):codeCellHtml(x.code)}</td><td>${esc(x.box||'-')}</td><td>${esc(x.train||'-')}</td><td>${esc(x.robot)}</td></tr>${fwdDetailHtml(x,6)}`).join('')
  }</tbody></table>`:'<div class="empty">没有符合条件的历史转发记录</div>';
  bindCodeActions($('#fhBody'));bindFwdSummary($('#fhBody'));
}
function openFhCompanyPop(){
  closeDatePops(true);
  const btn=$('#fhCompanyBtn'),p=document.createElement('div');p.className='dp-pop month-pop';p.id='fhCompanyPop';
  const cos=[...new Set(FWD_HISTORY.map(x=>x.company))].sort();
  p.innerHTML=[{v:'',label:'全部公司'},...cos.map(v=>({v,label:v}))].map(o=>`<button type="button" class="month-opt${o.v===fhCompany?' active':''}" data-v="${esc(o.v)}">${esc(o.label)}${o.v===fhCompany?'<span>✓</span>':''}</button>`).join('');
  p.addEventListener('click',e=>e.stopPropagation());
  document.body.appendChild(p);placePop(p,btn);
  p.querySelectorAll('.month-opt').forEach(b=>b.onclick=()=>{
    fhCompany=b.dataset.v;$('#fhCompanyText').textContent=fhCompany||'全部公司';
    closeDatePops(true);renderFwdHist();
  });
}
$('#fhCompanyBtn').addEventListener('click',e=>{e.stopPropagation();$('#fhCompanyPop')?closeDatePops(true):openFhCompanyPop()});
$('#fwdHistOpen').addEventListener('click',()=>{$('#fwdModal').hidden=true;renderFwdHist();openOverlay($('#fwdHistoryModal'))});
$('#fhSearch').addEventListener('input',e=>{fhQuery=e.target.value.trim();$('#fhSearchClear').classList.toggle('dim',!fhQuery);renderFwdHist()});
$('#fhSearchClear').addEventListener('click',()=>{fhQuery='';$('#fhSearch').value='';$('#fhSearchClear').classList.add('dim');$('#fhSearch').focus();renderFwdHist()});
$('#fhReset').addEventListener('click',()=>{
  fhQuery='';$('#fhSearch').value='';$('#fhSearchClear').classList.add('dim');
  fhCompany='';$('#fhCompanyText').textContent='全部公司';
  fwdHistRange=null;$('#fhRangeText').textContent='选择范围';$('#fhRangeBtn').classList.add('empty');renderFwdHist();
});
$('#fhRangeBtn').addEventListener('click',e=>{
  e.stopPropagation();const cur=$('#rangePop');
  if(cur&&!cur.dataset.closing)closeDatePops();
  else{closeDatePops(true);openRangePop('fwdHist')}
});
$('#fwdClose').addEventListener('click',closeTopOverlay);$('#fwdFootClose').addEventListener('click',closeTopOverlay);
$('#drawerClose').addEventListener('click',closeTopOverlay);$('#drawerFootClose').addEventListener('click',closeTopOverlay);
$('#scrim').addEventListener('click',closeTopOverlay);
$$('[data-close]').forEach(b=>b.addEventListener('click',closeTopOverlay));
document.addEventListener('keydown',e=>{if(e.key==='Escape'){if(!closeTopOverlay())collapseSearch(false)}});
/* 焦点陷阱：模态/抽屉打开时 Tab 在对话框内循环，不逃到背景 */
document.addEventListener('keydown',e=>{
  if(e.key!=='Tab')return;
  const top=_topOverlay();if(!top)return;
  let list=[];try{list=[...top.querySelectorAll(FOCUS_SEL)].filter(x=>x.getClientRects().length)}catch(err){}
  if(!list.length){e.preventDefault();return}
  const first=list[0],last=list[list.length-1],act=document.activeElement;
  if(e.shiftKey){
    if(act===first||!top.contains(act)){e.preventDefault();try{last.focus()}catch(err){}}
  }else{
    if(act===last||!top.contains(act)){e.preventDefault();try{first.focus()}catch(err){}}
  }
},true);

/* ===== 日历（纯班列，悬停/点击抽屉/跳主库） ===== */
let CAL_RECORDS={};
// 个人设置字段顺序（示意，正式页读 api/state 的 fieldOrder）
const FIELD_ORDER=['客户编码','箱号','开票子公司名称','箱属','口岸','目的站'];
const FIELD_LABEL={'客户编码':'客编','箱号':'箱号','开票子公司名称':'负责公司','箱属':'箱属','口岸':'口岸','目的站':'目的站'};
let calY=2026,calM=11,calInit=false; // 0-based
let CAL_TODAY='';
const calDeparted=ds=>ds<CAL_TODAY;
/* 任务51 P10：班列类型 → 日历配色（专列 special / 散舱 bulk；与蓝、绿两色区分的第三/第四色） */
const calKindOf=k=>String(k||'').includes('专列')?'special':String(k||'').includes('散舱')?'bulk':'';
/* 发班日历只看待我处理：按负责公司归属过滤每条记录 */
function myCalTrains(ds){
  return (CAL_RECORDS[ds]||[]).map(t=>({...t,rows:t.rows.filter(r=>!mineCal||ownerOf(r.company)===CUR_USER)})).filter(t=>t.rows.length);
}
function renderCal(){
  const dph=demoPlaceholder();if(dph){$('#calTitle').textContent='-';$('#calGrid').innerHTML=dph;bindDemoRetry($('#calGrid'));return}
  const key=calY+'-'+pad(calM+1);
  $('#calTitle').textContent=calY+' 年 '+(calM+1)+' 月';
  const first=new Date(calY,calM,1).getDay(), days=new Date(calY,calM+1,0).getDate();
  let html=['日','一','二','三','四','五','六'].map(w=>`<div class="cal-wd">${w}</div>`).join('');
  for(let i=0;i<first;i++)html+='<div></div>';
  for(let d=1;d<=days;d++){
    const ds=key+'-'+pad(d), list=myCalTrains(ds);
    const today=(ds===CAL_TODAY);
    // 任务51 P10：按班列类型（专列/散舱）给日期格配色；同时存在则双色叠加
    const hasSp=list.some(t=>calKindOf(t.kind)==='special'),hasBk=list.some(t=>calKindOf(t.kind)==='bulk');
    const kindCls=(hasSp?' has-special':'')+(hasBk?' has-bulk':'');
    html+=`<div class="cal-day ${list.length?'has':''}${kindCls} ${list.length&&calDeparted(ds)?'departed':''} ${today?'today':''}" data-date="${ds}" ${list.length?'role="button" tabindex="0" aria-label="'+ds+'，'+list.length+' 班，回车查看班列记录"':''}>
      <span class="d">${d}</span>${list.length?`<span class="cnt">${list.length} 班</span>`:''}</div>`;
  }
  $('#calGrid').innerHTML=html;
  $$('.cal-day.has').forEach(el=>{
    el.addEventListener('mouseenter',e=>{
      const list=myCalTrains(el.dataset.date);
      const tip=$('#calTip');
      tip.innerHTML=list.map(t=>`<div><b>${t.train}</b>${t.kind?'（'+esc(t.kind)+'）':''} · ${calDeparted(el.dataset.date)?'已发班列':'未发班列'} → ${t.dest} <span class="ln">(${t.rows.length} 条记录)</span></div>`).join('');
      tip.hidden=false;
      const r=el.getBoundingClientRect();tip.style.left=Math.min(r.left,innerWidth-280)+'px';tip.style.top=(r.bottom+6)+'px';
    });
    el.addEventListener('mouseleave',()=>{$('#calTip').hidden=true});
    el.addEventListener('click',()=>openTrainDrawer(el.dataset.date));
    el.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();openTrainDrawer(el.dataset.date)}});
  });
}
/* 客编单元格（可点跳主库 + 一键复制）与事件绑定，抽屉 / 未发运班列共用 */
const COPY_SVG=`<svg class="ico-copy" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="12" height="12" rx="2.5"/><path d="M5 15c-1.1 0-2-.9-2-2V5c0-1.1.9-2 2-2h8c1.1 0 2 .9 2 2"/></svg><svg class="ico-tick" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5.5 12.5l4 4 9-9"/></svg><svg class="ico-err" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/><path d="M12 7.5v5M12 16.2h.01"/></svg>`;
function codeCellHtml(code){
  const c=esc(code||'-');
  return `<td><span class="code-cell">${code?`<button class="code-link" type="button" data-goto="${c}" title="${c}">${c}</button><button class="copy-btn" type="button" data-copy="${c}" aria-label="复制客编" title="复制客编">${COPY_SVG}</button>`:c}</span></td>`;
}
function bindCodeActions(root){
  $$('[data-goto]',root).forEach(b=>b.addEventListener('click',()=>{
    closeOverlay();
    /* 跳订舱数据主表并按客编筛选定位（主表仅在 ?view=data 时不被重定向到驾驶舱） */
    location.href='./?view=data&code='+encodeURIComponent(b.dataset.goto||'');
  }));
  $$('[data-copy]',root).forEach(b=>b.addEventListener('click',async()=>{
    const text=b.dataset.copy;
    try{
      if(navigator.clipboard&&navigator.clipboard.writeText)await navigator.clipboard.writeText(text);
      else{const ta=document.createElement('textarea');ta.value=text;document.body.appendChild(ta);ta.select();document.execCommand('copy');ta.remove()}
      b.dataset.state='copied';setTimeout(()=>delete b.dataset.state,1800);
    }catch(err){b.dataset.state='error';setTimeout(()=>delete b.dataset.state,1800)}
  }));
}
function openTrainDrawer(date){
  const trains=myCalTrains(date),kind=calDeparted(date)?'已发班列':'未发班列';
  $('#drawerTitle').textContent=date+' '+kind+'（'+trains.length+' 班）';
  $('#drawerBody').innerHTML=trains.map(t=>`
    <div style="margin-bottom:22px">
      <div class="train-bar">
        <span class="tag">${t.train}</span>
        ${t.kind?`<span class="tag ${calKindOf(t.kind)==='special'?'sp':'bulk'}">${esc(t.kind)}</span>`:''}
        <span class="tag ${calDeparted(date)?'green':'warn-soft'}">${kind}</span>
        <span class="meta"><span class="k">目的站：</span><span class="v">${esc(t.dest)}</span> <span class="sep">·</span> <span class="k">口岸：</span><span class="v">${esc(t.rows[0]?.port||'-')}</span> <span class="sep">·</span> <span class="cnt">${t.rows.length} <span class="k">条记录</span></span></span>
      </div>
      <table><thead><tr><th>客编</th><th>箱号</th><th>负责公司</th><th>箱属</th><th>口岸</th><th>目的站</th><th>运单号</th></tr></thead><tbody>
      ${t.rows.map((r,ri)=>`<tr data-rec="${date}|${t.train}|${ri}">${codeCellHtml(r.code)}<td>${esc(r.box||'-')}</td><td>${esc(r.company||'-')}</td><td>${esc(r.boxType||'-')}</td><td>${esc(r.port||'-')}</td><td>${esc(r.dest||t.dest)}</td><td>${esc(r.waybill||'-')}</td></tr>`).join('')}
      </tbody></table>
    </div>`).join('');
  bindCodeActions($('#drawerBody'));
  openOverlay($('#drawer'));
}
$('#calPrev').addEventListener('click',()=>{calM--;if(calM<0){calM=11;calY--}renderCal()});
$('#calNext').addEventListener('click',()=>{calM++;if(calM>11){calM=0;calY++}renderCal()});
$$('.metric[data-open="queues"]').forEach(b=>b.addEventListener('click',()=>{setQueueTab(b.dataset.qtab||'all');focusCard('#queuesCard')}));
$('#overdueMetric').addEventListener('click',()=>{renderNotices();setNoticePop(true)});
/* 未发运班列：模态弹窗，按班列分开展示记录，点客编跳主库；运单号列预留对接 */
let UNSHIPPED=[];
$('#unshippedMetric').addEventListener('click',()=>{
  $('#unshippedCount').textContent=UNSHIPPED.length+' 班';
  $('#unshippedBody').innerHTML=UNSHIPPED.map(t=>`
    <div data-train="${esc(t.train)}" style="margin-bottom:20px">
      <div class="train-bar">
        <span class="tag">${t.train}</span>
        <span class="meta"><span class="k">目的站：</span><span class="v">${esc(t.dest)}</span> <span class="sep">·</span> <span class="k">口岸：</span><span class="v">${esc(t.port)}</span> <span class="sep">·</span> <span class="k">发班日期：</span><span class="v">${t.date}</span> <span class="sep">·</span> <span class="cnt">${t.rows.length} <span class="k">条记录</span></span></span>
      </div>
      <table><thead><tr><th>客编</th><th>箱号</th><th>负责公司</th><th>箱属</th><th>运单号</th></tr></thead><tbody>${t.rows.map(r=>`<tr>${codeCellHtml(r.code)}<td>${esc(r.box||'-')}</td><td>${esc(r.company)}</td><td>${esc(r.boxType||'-')}</td><td>${esc(r.waybill||'-')}</td></tr>`).join('')}</tbody></table>
    </div>`).join('')+'<div style="font-size:12px;color:var(--text-sub)">共 '+UNSHIPPED.length+' 班（未发运班列 · 来自主库班列状态）；点客编跳主库对应行</div>';
  bindCodeActions($('#unshippedBody'));
  openOverlay($('#unshippedModal'));
});

/* ===== 手写待办（参照 OnboardingChecklist：进度环 / 勾选划掉 / 720ms 后折入已完成） ===== */
const SETTLE_MS=720;
let todos=[];
let settling=new Set(),showDone=false,ckHidden=false;
const cbxHtml=(checked,id)=>`<button class="cbx" type="button" role="checkbox" aria-checked="${checked?'true':'false'}" data-todo="${id}"><span class="fill"></span><svg viewBox="0 0 18 18"><path d="M4.25 9.25 L7.25 12.25 L13.75 5.75"/></svg></button>`;
function renderTodo(){
  const dph=demoPlaceholder();if(dph){$('#ckDone').textContent='-';$('#ckTotal').textContent='-';$('#todoList').innerHTML=dph;bindDemoRetry($('#todoList'));return}
  const active=todos.filter(t=>!t.done),done=todos.filter(t=>t.done);
  const openRows=[...active,...done.filter(t=>settling.has(t.id))];
  const folded=done.filter(t=>!settling.has(t.id)&&!t.archived);
  const total=todos.length,dn=done.length;
  $('#ckTitle').textContent=total&&dn===total?'全部完成':'我的待办';
  $('#ckDone').textContent=dn;$('#ckTotal').textContent=total;
  $('#ckHead').classList.toggle('done',total>0&&dn===total);
  $('#ckArc').style.strokeDashoffset=String(107*(1-(total?dn/total:0)));
  const row=(t,settlingNow=false)=>`<li class="ck-item ${settlingNow?'settling':''} ${!t.done?'current':''}" data-id="${t.id}">${cbxHtml(t.done,t.id)}<button class="tx" type="button" data-title="${t.id}">${esc(t.text)}</button><span class="dt">${t.date}</span></li>`;
  $('#todoList').innerHTML=openRows.length?openRows.map(t=>row(t,settling.has(t.id))).join(''):'<li class="empty" style="padding:12px">待办清空了</li>';
  $('#todoGroup').hidden=!folded.length;
  $('#todoFoldLabel').textContent='已完成（'+folded.length+'）';
  $('#todoDone').hidden=!showDone;
  $('#todoDone').innerHTML=folded.map(t=>row(t)).join('');
  $$('[data-todo]').forEach(b=>b.addEventListener('click',async()=>{
    const t=todos.find(x=>String(x.id)===String(b.dataset.todo));if(!t)return;
    const wasDone=!!t.done;
    let resp=null;
    try{resp=await apiPost('api/dashboard/todos',{op:'toggle',id:t.id})}catch(err){resp={ok:false,reason:'网络异常：'+(err.message||'请稍后重试')}}
    if(!resp||!resp.ok){showToast('待办更新失败',(resp&&resp.reason)||'请稍后重试','error');return}
    todos=resp.todos||todos;handledTodos=resp.handled_todos||handledTodos;
    if(wasDone){renderTodo();showToast('已恢复为待办',t.text,'info')}
    else{todos.forEach(x=>{if(String(x.id)===String(t.id))x.done=true});settling.add(t.id);renderTodo();showToast('已完成，收进「已完成」','不占待办窗口，可在历史待办中备查','success');setTimeout(()=>{settling.delete(t.id);renderTodo()},SETTLE_MS)}
  }));
}
$('#ckHide').addEventListener('click',()=>{
  ckHidden=!ckHidden;$('#ckHide').setAttribute('aria-expanded',String(!ckHidden));
  $('#ckHide').innerHTML=(ckHidden?'展开':'收起')+' <span class="chev">⌃</span>';
  const body=$('#ckBody');
  if(ckHidden){body.style.height=body.scrollHeight+'px';requestAnimationFrame(()=>body.classList.add('collapsed'))}
  else{body.classList.remove('collapsed');setTimeout(()=>body.style.height='',350)}
});
$('#todoFold').addEventListener('click',()=>{showDone=!showDone;$('#todoFold').setAttribute('aria-expanded',String(showDone));renderTodo()});
/* 写待办：模态窗口，回车换行不提交，Ctrl+回车或点「添加」确认 */
function openAddTodo(){const m=$('#todoAddModal');openOverlay(m);$('#todoAddInput').value='';const cnt=$('#todoAddCount');if(cnt)cnt.textContent='0 / 500';setTimeout(()=>$('#todoAddInput').focus(),60)}
$('#quickAddTodo').addEventListener('click',openAddTodo);
async function confirmAddTodo(){
  const v=$('#todoAddInput').value.trim();if(!v){showToast('先写点内容吧','空待办不会保存','warning');return}
  let resp=null;
  try{resp=await apiPost('api/dashboard/todos',{op:'add',text:v})}catch(err){resp={ok:false,reason:'网络异常：'+(err.message||'请稍后重试')}}
  if(!resp||!resp.ok){showToast('添加失败',(resp&&resp.reason)||'请稍后重试','error');return}
  todos=resp.todos||todos;handledTodos=resp.handled_todos||handledTodos;
  $('#todoAddInput').value='';closeOverlay();renderTodo();showToast('已添加待办',v.replace(/\n/g,' '),'success');
}
$('#todoConfirm').addEventListener('click',confirmAddTodo);
$('#todoAddInput').addEventListener('keydown',e=>{
  if((e.ctrlKey||e.metaKey)&&e.key==='Enter'){e.preventDefault();confirmAddTodo()}
});
$('#todoAddInput').addEventListener('input',()=>{const cnt=$('#todoAddCount');if(cnt)cnt.textContent=$('#todoAddInput').value.length+' / 500'});
/* 手动刷新见下方 doRefresh(true)，此处不重复绑定 */
/* 已完成每日 24:00 定时归档（跨日 00:00 触发一次；正式落码由后端定时任务执行） */
let lastArchiveDay=dsOf(new Date());
function archiveCompletedIfNewDay(){/* 已完成待办每日 24:00 归档由后端读数时按日期执行（/api/dashboard/snapshot） */}
$('#archiveNote').textContent='已完成待办每日 24:00 自动归档；归档后不占「已完成」列表，可在历史待办中按日期备查。';

/* ===== 舱单导入变动（按批次点开字段明细，只展示两类） ===== */
let batches=[];
let openBatch=0,batchCompany='';
function filteredBatches(){
  return batches.map((b,i)=>({
    ...b,idx:i,
    updated:batchCompany?b.updated.filter(u=>u.co===batchCompany):b.updated,
    added:batchCompany?b.added.filter(x=>x.co===batchCompany):b.added
  })).filter(b=>b.updated.length||b.added.length);
}
function groupUpdated(list){
  const gs=[];list.forEach(u=>{
    const last=gs[gs.length-1];
    if(last&&last.code===u.code)last.items.push(u);
    else gs.push({code:u.code,co:u.co,items:[u]});
  });
  return gs;
}
function renderBatches(){
  const dph=demoPlaceholder();if(dph){$('#batchFilterInfo').textContent='-';$('#batchList').innerHTML=dph;bindDemoRetry($('#batchList'));return}
  const fb=filteredBatches(),upd=fb.reduce((s,b)=>s+b.updated.length,0),add=fb.reduce((s,b)=>s+b.added.length,0);
  $('#batchFilterInfo').textContent='更新 '+upd+' 项 · 新增客编 '+add+' 个'+(batchCompany?'（'+batchCompany+'）':'');
  $('#batchList').innerHTML=fb.length?fb.map(b=>{
    const i=b.idx;
    // 同一客编的多个字段变动合并首两列（rowspan），客编只显示一次
    const updRows=groupUpdated(b.updated).flatMap(g=>g.items.map((u,idx)=>`<tr>${idx===0
      ? `<td rowspan="${g.items.length}"><span class="code-cell"><button class="code-link" type="button" data-goto="${esc(g.code)}">${esc(g.code)}</button><button class="copy-btn" type="button" data-copy-record="${esc(g.code)}" aria-label="复制该条记录" title="复制该条记录">${COPY_SVG}</button></span></td><td rowspan="${g.items.length}">${esc(g.co||'-')}</td>`
      : ''}<td title="${esc(u.field)}">${u.field}</td><td title="${esc(u.old||'（空）')}">${u.old||'（空）'}</td><td title="${esc(u.now)}">${u.now}</td></tr>`)).join('');
    return `<div class="batch">
    <div class="batch-head" data-b="${i}"><span class="arrow">${openBatch===i?'▾':'▸'}</span><span class="bid">${b.id}</span>
      <span class="tag">更新 ${b.updated.length}</span><span class="tag green">新增客编 ${b.added.length}</span>
      <span class="meta">${b.operator} · ${b.time} · ${b.source}</span></div>
    <div class="batch-detail" ${openBatch===i?'':'hidden'}>
      ${b.updated.length?`<div style="font-size:12px;font-weight:600;color:var(--primary-text);margin:4px 0 6px">更新的结果（含客编后缀变更、班列号与发班日期）</div>
      <table><thead><tr><th style="width:25%">客编</th><th style="width:14%">负责公司</th><th style="width:23%">字段</th><th style="width:19%">旧值</th><th style="width:19%">新值</th></tr></thead><tbody>${updRows}</tbody></table>`:''}
      ${b.added.length?`<div style="font-size:12px;font-weight:600;color:#138a70;margin:14px 0 6px">导入的新记录客编</div>
      <div style="display:flex;gap:8px;flex-wrap:wrap">${b.added.map(x=>`<span class="tag green" title="负责公司：${esc(x.co)}">${esc(x.code)} <span style="opacity:.75">· ${esc(x.co)}</span></span>`).join('')}</div>`:''}
    </div></div>`;
  }).join(''):'<div class="empty">所选公司无变动记录</div>';
  bindCodeActions($('#batchList'));
  $$('[data-copy-record]',$('#batchList')).forEach(b=>b.addEventListener('click',async e=>{
    e.stopPropagation();
    const code=b.dataset.copyRecord,fb=filteredBatches();
    const g=groupUpdated(fb.flatMap(x=>x.updated)).find(x=>x.code===code);
    const add=fb.flatMap(x=>x.added).find(x=>x.code===code);
    const lines=[code+(g?.co?' | '+g.co:'')];
    if(g)g.items.forEach(u=>lines.push(`${u.field}  ${u.old||'（空）'} → ${u.now}`));
    if(add)lines.push('新记录客编：'+add.code+(add.co?' | '+add.co:''));
    try{await copyText(lines.join('\n'));showToast('已复制该条记录',code,'success')}
    catch(err){showToast('复制失败','请检查浏览器剪贴板权限后重试','error')}
  }));
  $$('.batch-head').forEach(h=>h.addEventListener('click',()=>{openBatch=openBatch===+h.dataset.b?-1:+h.dataset.b;renderBatches()}));
}
const dispW=s=>Array.from(String(s)).reduce((n,c)=>n+(c.charCodeAt(0)>255?2:1),0);
function batchCopyText(){
  const fb=filteredBatches(),lines=['最新变动 ','负责公司：'+(batchCompany||'全部公司'),'','更新结果：'];
  fb.forEach(b=>groupUpdated(b.updated).forEach(g=>{
    const pad=' '.repeat(2+dispW(g.code)+2+dispW(g.items[0].field)+3);
    g.items.forEach((u,i)=>lines.push(i===0
      ? `- ${g.code}  ${u.field}   ${u.old||'（空）'} → ${u.now}`
      : pad+u.field+'   '+(u.old||'（空）')+' → '+u.now));
  }));
  lines.push('新记录客编：');
  fb.forEach(b=>b.added.forEach(x=>lines.push(`- ${x.code} `)));
  return lines.join('\n');
}
function fallbackCopy(txt){
  const ta=document.createElement('textarea');ta.value=txt;ta.style.position='fixed';ta.style.opacity='0';document.body.appendChild(ta);ta.select();
  let ok=false;try{ok=document.execCommand('copy')}catch(_){}
  ta.remove();if(!ok)throw new Error('复制失败');
}
function copyText(txt){
  if(navigator.clipboard&&navigator.clipboard.writeText)return navigator.clipboard.writeText(txt).catch(()=>fallbackCopy(txt));
  return Promise.resolve().then(()=>fallbackCopy(txt));
}
function openBatchCompanyPop(){
  closeDatePops(true);
  const btn=$('#batchCompanyBtn'),p=document.createElement('div');p.className='dp-pop month-pop';p.id='batchCompanyPop';
  const cos=['',...new Set(batches.flatMap(b=>[...b.updated.map(u=>u.co),...b.added.map(x=>x.co)]))].filter(Boolean).sort();
  p.innerHTML=[{v:'',label:'全部公司'},...cos.map(v=>({v,label:v}))].map(o=>`<button type="button" class="month-opt${o.v===batchCompany?' active':''}" data-v="${esc(o.v)}">${esc(o.label)}${o.v===batchCompany?'<span>✓</span>':''}</button>`).join('');
  p.addEventListener('click',e=>e.stopPropagation());
  document.body.appendChild(p);placePop(p,btn);
  p.querySelectorAll('.month-opt').forEach(b=>b.onclick=()=>{
    batchCompany=b.dataset.v;$('#batchCompanyText').textContent=batchCompany||'全部公司';
    closeDatePops(true);renderBatches();
  });
}
$('#batchCompanyBtn').addEventListener('click',e=>{e.stopPropagation();$('#batchCompanyPop')?closeDatePops(true):openBatchCompanyPop()});
$('#batchCopyBtn').addEventListener('click',async()=>{
  try{await copyText(batchCopyText());showToast('已复制筛选结果',batchCompany?'公司：'+batchCompany:'全部公司','success')}
  catch(err){showToast('复制失败','请检查浏览器剪贴板权限后重试','error')}
});

/* ===== 历史待办：月份筛选 / 单日日历（无记录日期不可选）/ 日期范围 ===== */
function histDates(){return new Set(todos.map(t=>t.date))}
let histMonth='',histRange=null,rpY=2026,rpM=11,rpAnchor=null,rpDraft=null,rpHover=null;
/* 「已处理」待办（已处理、不再占待办窗口，但历史搜索可查；由后端快照返回） */
let handledTodos=[];
let histQuery='';
function resetHistSearch(){histQuery='';$('#histSearch').value='';$('#histSearchClear').classList.add('dim')}
function monthOpts(){const months=[...new Set(todos.map(t=>t.date.slice(0,7)))].sort().reverse();return [{v:'',label:'全部月份'},...months.map(m=>({v:m,label:m}))]}
function rpShown(){
  return rpDraft||(rpAnchor&&rpHover?{start:rpAnchor<rpHover?rpAnchor:rpHover,end:rpAnchor<rpHover?rpHover:rpAnchor}:null);
}
function fmtRange(r){
  const [sy,sm,sd]=r.start.split('-'),[ey,em,ed]=r.end.split('-');
  return sy===ey?`${sy}.${sm}.${sd} – ${em}.${ed}`:`${sy}.${sm}.${sd} – ${ey}.${em}.${ed}`;
}
function calWeeks(y,m,cols){
  const wd='<div class="dp-wd">'+['日','一','二','三','四','五','六'].map(w=>`<span>${w}</span>`).join('')+'</div>';
  let html=cols===1?wd:'';
  const shown=cols>1?rpShown():null;
  for(let k=0;k<cols;k++){
    const cur=new Date(y,m+k,1),yy=cur.getFullYear(),mm=cur.getMonth();
    const first=cur.getDay(),days=new Date(yy,mm+1,0).getDate();
    html+=`<div class="${cols>1?'dr-cal':''}">${cols>1?`<div class="dp-month">${yy} 年 ${mm+1} 月</div>`+wd:''}<div class="dp-days">`;
    for(let i=0;i<first;i++)html+='<span></span>';
    for(let d=1;d<=days;d++){
      const ds=yy+'-'+pad(mm+1)+'-'+pad(d),has=histDates().has(ds),sel=false;
      let cls='dp-day';
      if(has)cls+=' hasrec';if(ds===CAL_TODAY)cls+=' today';if(sel)cls+=' sel';
      if(shown&&ds>=shown.start&&ds<=shown.end){cls+=' inrange';if(ds===shown.start||ds===shown.end)cls+=' edge'}
      if(cols>1&&rpAnchor===ds&&!rpDraft)cls+=' anchor';
      // 单日日历：无记录日期不可选；范围日历：任意日期可选，蓝条才能连续
      const clickable=cols>1||has;
      html+=`<button type="button" class="${cls}" data-ds="${ds}" ${clickable?'':'disabled'}>${d}</button>`;
    }
    // 固定 6 周视口（参照 DateRangePicker），翻月时面板高度不跳动
    if(cols>1)for(let i=first+days;i<42;i++)html+='<span></span>';
    html+='</div></div>';
  }
  return html;
}
function morphClose(p,btn,cb){
  if(!p||p.dataset.closing)return;
  p.dataset.closing='1';
  // 左上角钉在 trigger 不动，宽与高同时收回：视觉上同时往左、往上缩回按钮
  const br=btn.getBoundingClientRect();
  p.style.left=p.dataset.anchorLeft+'px';p.style.top=p.dataset.anchorTop||br.top+'px';
  p.style.width=br.width+'px';p.style.height=br.height+'px';
  p.classList.remove('open');
  btn.classList.remove('morphing');
  setTimeout(()=>{p.remove();cb&&cb()},290);
}
function closeDatePops(immediate=false){
  const m=$('#monthPop');if(m)m.remove();
  const o=$('#tkOptPop');if(o)o.remove();
  const bc=$('#batchCompanyPop');if(bc)bc.remove();
  const fc=$('#fhCompanyPop');if(fc)fc.remove();
  const mc=$('#mdCompanyPop');if(mc)mc.remove();
  $('#tkCompanyBtn').classList.remove('morphing');$('#tkTrainBtn').classList.remove('morphing');
  const b=$('#rangePop');if(!b)return;
  const trig=$(b.dataset.trigger?'#'+b.dataset.trigger:'#rangeDateBtn')||$('#rangeDateBtn');
  trig.classList.remove('morphing');
  if(b.dataset.closing){if(immediate)b.remove();return}
  if(immediate)b.remove();else morphClose(b,trig);
  if(typeof syncBackTop==='function')syncBackTop();
}
function placePop(p,btn){
  const r=btn.getBoundingClientRect();
  const w=p.offsetWidth||300,h=p.offsetHeight||300;
  let left=Math.min(Math.max(12,r.left),innerWidth-w-12);
  let top=r.bottom+6;
  if(top+h>innerHeight-12)top=Math.max(12,r.top-h-6);
  p.style.left=left+'px';p.style.top=top+'px';
}
function rpPresets(){
  const base=CAL_TODAY||dsOf(new Date());
  const d=new Date(base+'T00:00:00');
  const add=n=>{const x=new Date(d);x.setDate(x.getDate()+n);return dsOf(x)};
  const pm=new Date(d.getFullYear(),d.getMonth(),0);
  return [{label:'今天',start:base,end:base},{label:'近 7 天',start:add(-6),end:base},{label:'本月',start:base.slice(0,8)+'01',end:base},{label:'上月',start:dsOf(new Date(pm.getFullYear(),pm.getMonth(),1)),end:dsOf(pm)}];
}
let rangeOwner='hist',tkRange=null,fwdHistRange=null;
function openRangePop(owner='hist'){
  rangeOwner=owner;
  closeDatePops(true);
  rpAnchor=null;rpDraft=null;rpHover=null;
  const btn=owner==='tracking'?$('#tkRangeBtn'):owner==='fwdHist'?$('#fhRangeBtn'):$('#rangeDateBtn');
  const p=document.createElement('div');p.className='dp-pop dr-pop';p.id='rangePop';
  p.dataset.trigger=btn.id;
  p.innerHTML=`<div class="dr-inner"><div class="dr-rail">${rpPresets().map((x,i)=>`<button type="button" data-p="${i}">${x.label}</button>`).join('')}</div>
    <div class="dr-main">
      <div class="dr-top"><span class="dr-hint">选择日期范围</span><div class="dp-nav"><button type="button" id="rpPrev" aria-label="上个月">‹</button><button type="button" id="rpNext" aria-label="下个月">›</button></div></div>
      <div class="dr-months"><div id="rpCals"></div></div>
      <div class="dp-foot" style="margin-top:10px;padding-top:10px"><span id="rpSummary">请选择开始日期</span><div class="acts"><button type="button" id="rpCancel">取消</button><button class="primary" type="button" id="rpApply">确定</button></div></div>
    </div></div>`;
  p.addEventListener('click',e=>e.stopPropagation());
  document.body.appendChild(p);
  // surface 左上角钉在 trigger 左上角，初始尺寸与 trigger 完全一致
  const br=btn.getBoundingClientRect(),W=714,GAP=6;
  let left=br.left;
  if(owner==='tracking'||owner==='fwdHist'){
    // 左上角钉在触发按钮，优先往右下展开；仅当超出模态/视口右边界时才最小幅度左移
    const mr=$(owner==='tracking'?'#trackingModal':'#fwdHistoryModal').getBoundingClientRect();
    const maxLeft=Math.min(innerWidth-12,mr.right-12)-W;
    if(left>maxLeft)left=Math.max(mr.left+12,12,maxLeft);
  }
  if(left+W>innerWidth-12)left=Math.max(12,innerWidth-12-W);
  p.dataset.anchorLeft=left;
  p.style.left=left+'px';p.style.top=br.top+'px';
  p.style.width=br.width+'px';p.style.height=br.height+'px';
  const inner=p.querySelector('.dr-inner');
  inner.style.top=(br.height+GAP)+'px';
  btn.classList.add('morphing');
  const drawBars=()=>{
    const shown=rpShown();
    p.querySelectorAll('.dr-cal .dp-days').forEach(grid=>{
      grid.querySelectorAll('.dr-bar').forEach(x=>x.remove());
      if(!shown)return;
      const byRow=new Map();
      [...grid.children].forEach((b,idx)=>{
        if(!b.classList||!b.classList.contains('dp-day'))return;
        const ds=b.dataset.ds;
        if(ds<shown.start||ds>shown.end)return;
        const row=Math.floor(idx/7),col=idx%7;
        if(!byRow.has(row))byRow.set(row,[]);
        byRow.get(row).push({col,ds});
      });
      byRow.forEach((items,row)=>{
        items.sort((a,b)=>a.col-b.col);
        let seg=[items[0]];
        const flush=()=>{
          const c1=seg[0].col,c2=seg[seg.length-1].col,bar=document.createElement('div');
          bar.className='dr-bar'+(c1===0?'':' round-l')+(c2===6?'':' round-r');
          bar.style.left=(c1/7*100)+'%';bar.style.width=((c2-c1+1)/7*100)+'%';bar.style.top=(row*36)+'px';
          grid.appendChild(bar);
        };
        for(let i=1;i<items.length;i++){
          if(items[i].col===items[i-1].col+1)seg.push(items[i]);
          else{flush();seg=[items[i]]}
        }
        flush();
      });
    });
  };
  const updateHighlight=()=>{
    const shown=rpShown();
    p.querySelectorAll('#rpCals .dp-day').forEach(b=>{
      const ds=b.dataset.ds;
      b.classList.remove('inrange','edge','anchor');
      if(shown&&ds>=shown.start&&ds<=shown.end){b.classList.add('inrange');if(ds===shown.start||ds===shown.end)b.classList.add('edge')}
      if(rpAnchor===ds&&!rpDraft)b.classList.add('anchor');
    });
    drawBars();
    $('#rpSummary').textContent=rpAnchor&&!rpDraft?'已选开始 '+rpAnchor+' · 再点一天选范围，或直接「确定」按该日应用':shown?(shown.start===shown.end?shown.start:shown.start+' ~ '+shown.end):'请选择开始日期';
  };
  const draw=()=>{
    $('#rpCals').innerHTML=calWeeks(rpY,rpM,2);
    p.querySelectorAll('#rpCals .dp-day').forEach(b=>{
      // 单击先定起点；不点第二个日期直接按「确定」则按该单日应用
      b.onclick=()=>{
        if(!rpAnchor||rpDraft){rpAnchor=b.dataset.ds;rpDraft=null;rpHover=null}
        else{const a=rpAnchor,z=b.dataset.ds;rpDraft={start:a<z?a:z,end:a<z?z:a};rpAnchor=null;rpHover=null}
        draw();
      };
      // 悬停只切 class 与蓝条，不重建 DOM —— 否则按钮在 click 前被卸载
      b.onpointerenter=()=>{if(rpAnchor&&!rpDraft&&rpHover!==b.dataset.ds){rpHover=b.dataset.ds;updateHighlight()}};
    });
    updateHighlight();
  };
  $('#rpCals').addEventListener('pointerleave',()=>{if(rpAnchor&&!rpDraft&&rpHover){rpHover=null;updateHighlight()}});
  $('#rpPrev').onclick=()=>{rpM--;if(rpM<0){rpM=11;rpY--}draw()};
  $('#rpNext').onclick=()=>{rpM++;if(rpM>11){rpM=0;rpY++}draw()};
  p.querySelectorAll('[data-p]').forEach(b=>b.onclick=()=>{const x=rpPresets()[+b.dataset.p];rpDraft={start:x.start,end:x.end};rpAnchor=null;rpHover=null;rpY=+x.end.slice(0,4);rpM=+x.end.slice(5,7)-1;draw()});
  $('#rpCancel').onclick=()=>morphClose(p,btn);
  const applyRange=r=>{
    if(r){
      const days=Math.round((new Date(r.end+'T00:00:00')-new Date(r.start+'T00:00:00'))/864e5)+1;
      if(rangeOwner==='tracking'){
        tkRange=r;$('#tkRangeText').textContent=fmtRange(r);$('#tkRangeBtn').classList.remove('empty');renderTkModal();
      }else if(rangeOwner==='fwdHist'){
        fwdHistRange=r;$('#fhRangeText').textContent=fmtRange(r);$('#fhRangeBtn').classList.remove('empty');renderFwdHist();
      }else{
        histRange=r;$('#rangeDateText').textContent=fmtRange(r);$('#rangeDateBtn').classList.remove('empty');
        $('#rangeStatus').textContent='已选 '+days+' 天';renderHist();
      }
    }else{rangeOwner==='tracking'?renderTkModal():rangeOwner==='fwdHist'?renderFwdHist():renderHist()}
    morphClose(p,btn);
  };
  $('#rpApply').onclick=()=>applyRange(rpDraft||(rpAnchor?{start:rpAnchor,end:rpAnchor}:null));
  draw();
  // 日历填充完成后再测量真实高度，避免只展开一半
  const panelH=inner.offsetHeight;
  const top=Math.max(12,Math.min(br.top,innerHeight-12-br.height-GAP-panelH));
  p.dataset.anchorTop=top+'px';
  void p.offsetWidth;
  p.classList.add('morph','open');
  p.style.left=left+'px';p.style.top=top+'px';
  p.style.width=W+'px';p.style.height=(br.height+GAP+panelH)+'px';
}
function openMonthPop(){
  closeDatePops(true);
  const btn=$('#histMonthBtn'),p=document.createElement('div');
  p.className='dp-pop month-pop';p.id='monthPop';
  p.innerHTML=monthOpts().map(o=>`<button type="button" class="month-opt${histMonth===o.v?' active':''}" data-v="${o.v}">${o.label}${histMonth===o.v?'<span>✓</span>':''}</button>`).join('');
  p.addEventListener('click',e=>e.stopPropagation());
  document.body.appendChild(p);placePop(p,btn);
  p.querySelectorAll('.month-opt').forEach(b=>b.onclick=()=>{
    histMonth=b.dataset.v;
    $('#histMonthText').textContent=monthOpts().find(o=>o.v===histMonth).label;
    closeDatePops(true);renderHist();
  });
}
$('#histMonthBtn').addEventListener('click',e=>{e.stopPropagation();$('#monthPop')?closeDatePops(true):openMonthPop()});
$('#rangeDateBtn').addEventListener('click',e=>{
  e.stopPropagation();
  const cur=$('#rangePop');
  if(cur&&!cur.dataset.closing)closeDatePops();
  else{closeDatePops(true);openRangePop('hist')}
});
document.addEventListener('click',e=>{if(!e.target.closest('.dp-pop'))closeDatePops()});
window.addEventListener('resize',()=>{
  const m=$('#monthPop'),b=$('#rangePop');
  if(m)placePop(m,$('#histMonthBtn'));
  if(b&&!b.dataset.closing){
    const trig=$(b.dataset.trigger?'#'+b.dataset.trigger:'#rangeDateBtn')||$('#rangeDateBtn');
    const br=trig.getBoundingClientRect();
    let left=br.left;
    if(b.dataset.trigger==='tkRangeBtn'||b.dataset.trigger==='fhRangeBtn'){
      const mr=$(b.dataset.trigger==='tkRangeBtn'?'#trackingModal':'#fwdHistoryModal').getBoundingClientRect();
      const maxLeft=Math.min(innerWidth-12,mr.right-12)-714;
      if(left>maxLeft)left=Math.max(mr.left+12,12,maxLeft);
    }
    if(left+714>innerWidth-12)left=Math.max(12,innerWidth-12-714);
    const innerH=b.offsetHeight-br.height-6,top=Math.max(12,Math.min(br.top,innerHeight-12-br.height-6-innerH));
    b.dataset.anchorLeft=left;b.dataset.anchorTop=top+'px';b.style.left=left+'px';b.style.top=top+'px';
  }
});
$('#histReset').addEventListener('click',()=>{
  closeDatePops(true);
  histMonth='';histRange=null;histQuery='';$('#histSearch').value='';$('#histSearchClear').classList.add('dim');
  $('#histMonthText').textContent='全部月份';
  $('#rangeDateText').textContent='选择范围';
  $('#rangeStatus').textContent='';
  $('#rangeDateBtn').classList.add('empty');
  renderHist();
});
function histFilteredRows(){
  const pool=histQuery?[...todos.map(t=>({...t,handled:false})),...handledTodos]:todos;
  const q=histQuery.toLowerCase();
  // 搜索只按待办内容匹配，日期筛选用上方月份/范围控件（含单日），避免搜「1」被所有日期命中
  return pool.filter(t=>histQuery
    ? t.text.toLowerCase().includes(q)
    : ((!histMonth||t.date.startsWith(histMonth))&&(!histRange||(t.date>=histRange.start&&t.date<=histRange.end))));
}
function renderHist(){
  const rs=histFilteredRows();
  $('#histCount').textContent='共 '+rs.length+' 条'+(histQuery?'（按内容搜索全部待办）':'');
  $('#histList').innerHTML=rs.length?`<table><thead><tr><th style="width:24px"></th><th>待办内容</th><th>日期</th><th>状态</th></tr></thead><tbody>${rs.map(t=>`<tr><td>${t.handled?'<span style="color:var(--text-sub);font-size:12px;padding-left:6px">✓</span>':cbxHtml(t.done,t.id)}</td><td style="white-space:pre-wrap;word-break:break-word;${t.done?'text-decoration:line-through;color:var(--text-sub)':''}">${markText(t.text,histQuery)}</td><td>${t.date}</td><td><span class="tag ${t.done?'green':''}">${t.handled?'已处理':t.archived?'已归档':t.done?'已完成':'待办'}</span></td></tr>`).join('')}</tbody></table>`
    :'<div class="empty">'+(histQuery?'没有匹配的待办':'所选条件下没有历史待办')+'</div>';
  $$('#histList [data-todo]').forEach(b=>b.addEventListener('click',async()=>{
    const t=todos.find(x=>String(x.id)===String(b.dataset.todo));if(!t)return;
    let resp=null;try{resp=await apiPost('api/dashboard/todos',{op:'toggle',id:t.id})}catch(err){resp={ok:false,reason:'网络异常：'+(err.message||'请稍后重试')}}
    if(resp&&resp.ok){todos=resp.todos||todos;handledTodos=resp.handled_todos||handledTodos;settling.delete(t.id);renderHist();renderTodo()}
    else showToast('待办更新失败',(resp&&resp.reason)||'请稍后重试','error');
  }));
}
$('#histSearch').addEventListener('input',e=>{
  histQuery=e.target.value.trim();
  $('#histSearchClear').classList.toggle('dim',!histQuery);
  renderHist();
});
/* 任务51 P4：历史待办导出——当前筛选结果，仅「时间」「具体内容」两列，UTF-8 BOM CSV（Excel/WPS 直开不乱码） */
function exportHistCsv(){
  const rs=histFilteredRows();
  if(!rs.length){showToast('没有可导出的待办','当前筛选条件下无历史待办','warning');return}
  const cell=v=>{const s=String(v==null?'':v);return /[",\r\n]/.test(s)?'"'+s.replace(/"/g,'""')+'"':s};
  const lines=['时间,具体内容'];
  rs.forEach(t=>lines.push(cell(t.date)+','+cell(t.text)));
  const blob=new Blob(['\ufeff'+lines.join('\r\n')],{type:'text/csv;charset=utf-8'});
  const a=document.createElement('a');
  const d=new Date(),fn='历史待办_'+d.getFullYear()+pad(d.getMonth()+1)+pad(d.getDate())+'.csv';
  a.href=URL.createObjectURL(blob);a.download=fn;document.body.appendChild(a);a.click();
  setTimeout(()=>{URL.revokeObjectURL(a.href);a.remove()},400);
  showToast('已导出 '+rs.length+' 条待办',fn+'（时间 · 具体内容 两列）','success');
}
$('#histExportBtn').addEventListener('click',exportHistCsv);
$('#histSearchClear').addEventListener('click',()=>{resetHistSearch();$('#histSearch').focus();renderHist()});
$('#historyBtn').addEventListener('click',()=>{closeDatePops();resetHistSearch();renderHist();openOverlay($('#todoHistoryModal'))});

/* ===== 全局展开式搜索（参照 Expanding search） ===== */
function buildSearchItems(){
 return [
 ...notices.map(n=>({id:n.id,title:n.subject,meta:'站内通知 · '+n.m,group:'站内通知',icon:'通',kw:['通知','超期','未读',...(n.kind==='manifest'?['舱单','导入','批次']:[])],act:()=>{
   renderNotices();
   setTimeout(()=>{
     setNoticePop(true);
     highlightRow($(`#noticePop .notice-row[data-nid="${CSS.escape(n.id)}"]`));
   },0);
 }})),
 ...todos.map(t=>({id:'todo-'+t.id,title:t.text.replace(/\n/g,' '),meta:'我的待办 · '+t.date+(t.archived?' · 历史已归档':t.done?' · 已完成':''),group:'我的待办',icon:'办',kw:['待办',...(t.archived?['历史','归档']:[])],act:()=>locateTodo(t)})),
 ...UNSHIPPED.map(t=>({id:'tr-'+t.train,title:t.train,meta:'未发运班列 · '+t.dest+' · '+t.date,group:'未发运班列',icon:'列',kw:['班列',t.dest],act:()=>{
   $('#unshippedMetric').click();
   setTimeout(()=>highlightRow($(`#unshippedBody [data-train="${CSS.escape(t.train)}"] .train-bar`)),80);
 }})),
 ...queueRows.map((r,i)=>({id:'q-'+i,title:r.s,meta:r.q+' · '+r.o+' · '+r.t,group:'三队列',icon:'队',kw:['队列',r.q],act:()=>{
   setQueueTab(r.k);
   const tr=$(`#queueRows tr[data-qrow="${i}"]`);
   setTimeout(()=>{
     if(tr)highlightRow(tr);
     else $('#queuesCard').scrollIntoView({behavior:'smooth',block:'center'});
   },80);
 }})),
 ...Object.entries(CAL_RECORDS).flatMap(([d,ts])=>ts.flatMap(t=>t.rows.map((r,i)=>({id:'rec-'+d+'-'+t.train+'-'+i,title:r.code,meta:'客编 / 箱号 '+(r.box||'空')+' · '+t.train+' · '+r.company,group:'主库记录',icon:'箱',kw:[r.box,r.company,t.train],act:()=>{
   openTrainDrawer(d);
   setTimeout(()=>highlightRow($(`#drawerBody tr[data-rec="${d}|${t.train}|${i}"]`)),80);
 }}))))
 ];
}
let esActive=-1,esFlat=[];
function markText(t,q){if(!q)return esc(t);const at=t.toLowerCase().indexOf(q.toLowerCase());if(at<0)return esc(t);return esc(t.slice(0,at))+'<mark>'+esc(t.slice(at,at+q.length))+'</mark>'+esc(t.slice(at+q.length))}
function rankItems(q){
  const s=q.toLowerCase(),out=[];
  buildSearchItems().forEach((it,order)=>{
    const t=it.title.toLowerCase(),at=t.indexOf(s);
    const extra=[it.meta,...(it.kw||[])].some(w=>w.toLowerCase().includes(s));
    const score=at===0?0:at>0&&/[\s\-/]/.test(t[at-1])?1:at>0?2:extra?3:-1;
    if(score>=0)out.push({it,score,order});
  });
  return out.sort((a,b)=>a.score-b.score||a.order-b.order).slice(0,8).map(x=>x.it);
}
function renderSearch(){
  const q=$('#esInput').value.trim(),p=$('#esPanel');
  $('#esClear').hidden=!q;
  if(!q){p.hidden=true;esFlat=[];return}
  const rs=rankItems(q),groups={};rs.forEach(it=>(groups[it.group]||=[]).push(it));
  // 渲染顺序是按分组后的顺序，必须用同序 flat 绑定点击/键盘，避免与 rs 下标错位
  const flat=[];let idx=0;
  p.innerHTML=Object.entries(groups).map(([g,list])=>`<div class="es-group">${esc(g)}</div>`+list.map(it=>{
    const pos=idx++;flat.push(it);
    return `<div class="es-opt ${pos===esActive?'active':''}" data-pos="${pos}"><span class="ic">${it.icon}</span><span><span class="tt">${markText(it.title,q)}</span><span class="mt">${esc(it.meta)}</span></span></div>`;
  }).join('')).join('')||'<div class="es-empty">没有找到匹配项</div>';
  esFlat=flat;esActive=Math.min(esActive,esFlat.length-1);if(esActive<0&&esFlat.length)esActive=0;
  p.hidden=false;
  $$('.es-opt',p).forEach((el,pos)=>el.addEventListener('click',e=>{
    e.stopPropagation();applySearchChoice(flat[pos]);
  }));
}
function chooseSearch(pos){applySearchChoice(esFlat[pos])}
function applySearchChoice(it){
  if(!it)return;
  const snapshot=it;
  collapseSearch(true);
  closeOverlay();closeDatePops(true);
  setNoticePop(false);
  snapshot.act?.();
  showToast('已定位：'+snapshot.title,snapshot.meta,'info');
}
function expandSearch(){$('#globalSearch').classList.add('open');$('#esInput').focus();renderSearch()}
function collapseSearch(clear=true){
  $('#globalSearch').classList.remove('open');$('#esPanel').hidden=true;
  if(clear){$('#esInput').value='';$('#esClear').hidden=true;esActive=-1;esFlat=[]}
}
$('#esTrigger').addEventListener('click',expandSearch);
$('#esClear').addEventListener('click',()=>{$('#esInput').value='';esActive=-1;$('#esInput').focus();renderSearch()});
$('#esInput').addEventListener('input',()=>{esActive=-1;renderSearch()});
$('#esInput').addEventListener('keydown',e=>{
  if(e.key==='Escape'){collapseSearch();return}
  if(!esFlat.length)return;
  if(e.key==='Enter'){e.preventDefault();chooseSearch(0)} // 回车跳首个结果，不做上下高亮
});
document.addEventListener('click',e=>{if(!e.target.closest('#globalSearch'))collapseSearch()});

/* ===== 页签切换（滑动高亮 + 面板过渡） ===== */
function moveTabSelection(){
  const a=$('#mainTabs .tab.active'),s=$('#tabSelection');
  if(!a)return;s.style.width=a.offsetWidth+'px';s.style.transform='translateX('+(a.offsetLeft-12)+'px)';
}
$$('#mainTabs .tab').forEach(b=>b.addEventListener('click',()=>{
  if(b.dataset.tab==='data'){location.href='./?view=data';return}
  if(b.classList.contains('active'))return;
  $$('#mainTabs .tab').forEach(x=>x.classList.toggle('active',x===b));moveTabSelection();
}));
window.addEventListener('resize',moveTabSelection);

/* ===== 运踪信息（任务50 R6：最新运踪时间/位置/未收天数/提示告警由后端 snapshot.tracking 判定下发；R7 撤销待主表改造） =====
   箱号 / 客编 / 负责公司 / 班列号 / 发班日期用主库数据；
   time / loc / days / level / delivered 由后端 dashboard_tracking 判定；delivered=1 的箱子后端已不再下发 */
let TRACKING=[];
let REF_DAY='';
const dayNum=s=>Math.floor(new Date(String(s).slice(0,10)+'T00:00:00').getTime()/86400000);
function trackRows(){
  const ref=dayNum(REF_DAY);
  // 仅统计已发运班列且待我处理的在运箱子；已送达（后端过滤 + 本地即时收起）不展示
  return TRACKING.filter(x=>!x.delivered&&(!mineTracking||ownerOf(x.company)===CUR_USER)&&(isNaN(dayNum(x.depart))||dayNum(x.depart)<=ref)).map(x=>({
    ...x,
    // 后端下发 days（R6 统一口径）；演示态无该字段时按同公式回退
    days:typeof x.days==='number'?x.days:Math.max(0,ref-Math.max(dayNum(x.depart),isNaN(dayNum(x.time))?0:dayNum(x.time))),
    level:x.level||''
  })).sort((a,b)=>b.days-a.days||a.box.localeCompare(b.box));
}
function trackLevel(d){return d>10?'alarm':d>5?'notice':'normal'}
function levelOf(x){const lv=x&&x.level;return lv==='alarm'?'alarm':lv==='notice'?'notice':'normal'}
function trackTag(d, level){
  const lv=(level==='alarm'||level==='notice')?level:trackLevel(d);
  return lv==='alarm'?'<span class="tk-dot alarm" title="超 10 天无运踪（告警）"></span>':lv==='notice'?'<span class="tk-dot notice" title="超 5 天无运踪（提示）"></span>':'<span class="tk-dot normal" title="正常"></span>';
}
function codeTd(code){
  return `<td><span class="code-cell"><button class="code-link" type="button" data-goto="${esc(code)}">${esc(code)}</button><button class="copy-btn" type="button" data-copy="${esc(code)}" aria-label="复制客编" title="复制客编">${COPY_SVG}</button></span></td>`;
}
let trackFilter='all',tkQuery='',tkCompany='',tkTrain='';
function renderTracking(){
  const dph=demoPlaceholder();
  if(dph){
    $('#trackingSummary').textContent='加载/异常态';
    $('#trackingList').innerHTML=dph;
    $('#tkAll').textContent='-';$('#tkNotice').textContent='-';$('#tkAlarm').textContent='-';
    $('#tkMineInfo').textContent='-';
    bindDemoRetry($('#trackingList'));
    return;
  }
  const rows=trackRows();
  const notice=rows.filter(x=>levelOf(x)==='notice').length,alarm=rows.filter(x=>levelOf(x)==='alarm').length;
  $('#tkAll').textContent=rows.length;$('#tkNotice').textContent=notice;$('#tkAlarm').textContent=alarm;
  $('#trackingSummary').textContent='提示 '+notice+' · 告警 '+alarm;
  $('#tkMineInfo').textContent='共 '+rows.length+' 条待我处理';
  const shown=trackFilter==='all'?rows:rows.filter(x=>levelOf(x)===trackFilter);
  // 任务51 P2：卡片内最多 6 条；超出给「查看全部 N 条 ›」入口（复用运踪信息模态），≤6 条不显示
  const cap=shown.slice(0,6);
  // 充分利用整卡宽度，两行展示全部字段，不截断箱号/班列/位置
  $('#trackingList').innerHTML=cap.length?cap.map(x=>{
    const lv=levelOf(x);
    return `<div class="track-item ${lv==='normal'?'':lv}" data-box="${esc(x.box)}">
      <div class="track-top">${trackTag(x.days,x.level)}<span class="track-box">${esc(x.box)}</span><span class="code-cell"><button class="code-link" type="button" data-goto="${esc(x.code)}">${esc(x.code)}</button><button class="copy-btn" type="button" data-copy="${esc(x.code)}" aria-label="复制客编" title="复制客编">${COPY_SVG}</button></span><button class="mini-btn" type="button" data-delivered="${esc(x.box)}">已送达</button><span class="track-age">${x.days===0?'今天':x.days+' 天未收'}</span></div>
      <div class="track-sub"><span>${esc(x.company)}</span><span>·</span><span>所属班列 ${esc(x.train)}</span><span>·</span><span>发班 ${x.depart}</span><span>·</span><span>最新运踪 ${esc(x.time||'—')}</span></div>
      <div class="track-loc"><span class="k">最新运踪位置：</span>${esc(x.loc||'—')}</div>
    </div>`;
  }).join(''):'<div class="empty">该分类暂无箱子</div>';
  if(shown.length>6){
    const more=document.createElement('div');
    more.style.cssText='text-align:center;padding:8px 0 2px';
    more.innerHTML='<button class="mini-btn" id="tkMoreBtn" type="button">查看全部 '+shown.length+' 条 ›</button>';
    $('#trackingList').appendChild(more);
    $('#tkMoreBtn').addEventListener('click',e=>{e.stopPropagation();openTrackingModal()});
  }
  bindCodeActions($('#trackingList'));bindDeliveredActions($('#trackingList'));
}
$$('#trackTabs button').forEach(b=>b.addEventListener('click',()=>{
  trackFilter=b.dataset.tk;$$('#trackTabs button').forEach(x=>x.classList.toggle('active',x===b));renderTracking();
}));
/* 运踪信息模态：搜索 + 公司 / 班列号 / 日期范围（复用范围日历） */
function renderTkModal(){
  const dph=demoPlaceholder();if(dph){$('#tkModalBody').innerHTML=dph;bindDemoRetry($('#tkModalBody'));return}
  const rows=trackRows();
  const q=tkQuery.toLowerCase();
  const rs=rows.filter(x=>(!q||x.code.toLowerCase().includes(q)||x.box.toLowerCase().includes(q)||x.train.toLowerCase().includes(q))
    &&(!tkCompany||x.company===tkCompany)&&(!tkTrain||x.train===tkTrain)
    &&(!tkRange||(x.depart>=tkRange.start&&x.depart<=tkRange.end)));
  $('#tkStatus').textContent='共 '+rs.length+' 条（范围共 '+rows.length+' 条 · 提示 '+rows.filter(x=>levelOf(x)==='notice').length+' · 告警 '+rows.filter(x=>levelOf(x)==='alarm').length+'）';
  $('#tkModalBody').innerHTML=rs.length?`<table class="tk-modal-table"><thead><tr><th>分类</th><th>箱号</th><th>客编</th><th>负责公司</th><th>所属班列</th><th>发班日期</th><th>最新运踪时间</th><th>未收运踪</th><th>最新运踪位置</th><th>操作</th></tr></thead><tbody>${
    rs.map(x=>`<tr class="track-row ${levelOf(x)}" data-box="${esc(x.box)}"><td>${trackTag(x.days,x.level)}</td><td>${esc(x.box)}</td>${codeTd(x.code)}<td>${esc(x.company)}</td><td>${esc(x.train)}</td><td>${x.depart}</td><td>${esc(x.time||'—')}</td><td>${x.days===0?'今天':x.days+' 天未收'}</td><td class="loc">${esc(x.loc||'—')}</td><td><button class="mini-btn" type="button" data-delivered="${esc(x.box)}">已送达</button></td></tr>`).join('')
  }</tbody></table>`:'<div class="empty">没有符合条件的运踪记录</div>';
  bindCodeActions($('#tkModalBody'));bindDeliveredActions($('#tkModalBody'));
}
function bindDeliveredActions(root){
  $$('[data-delivered]',root).forEach(b=>b.addEventListener('click',async e=>{
    e.stopPropagation();
    const box=b.dataset.delivered;
    const row=TRACKING.find(x=>x.box===box)||{};
    b.disabled=true;
    let resp=null;
    try{resp=await apiPost('api/dashboard/tracking_delivered',{op:'deliver',code:row.code||'',box})}
    catch(err){resp={ok:false,reason:'网络异常：'+(err.message||'请稍后重试')}}
    b.disabled=false;
    if(!resp||!resp.ok){showToast('标记送达失败：'+box,(resp&&resp.reason)||'请稍后重试','error');return;}
    TRACKING=TRACKING.map(x=>x.box===box?Object.assign({},x,{delivered:true}):x);
    renderTracking();renderTkModal();
    showToast('已标记送达：'+box,'已关闭该箱运踪展示并保存（撤销入口待主表改造后开放）','success');
  }));
}
function openTkOptPop(kind){
  closeDatePops(true);
  const btn=kind==='co'?$('#tkCompanyBtn'):$('#tkTrainBtn');
  const vals=[...(new Set(trackRows().map(x=>kind==='co'?x.company:x.train)))].sort();
  const cur=kind==='co'?tkCompany:tkTrain;
  const p=document.createElement('div');p.className='dp-pop month-pop';p.id='tkOptPop';
  p.innerHTML=[{v:'',label:'全部'+(kind==='co'?'公司':'班列')},...vals.map(v=>({v,label:v}))].map(o=>`<button type="button" class="month-opt${o.v===cur?' active':''}" data-v="${esc(o.v)}">${esc(o.label)}${o.v===cur?'<span>✓</span>':''}</button>`).join('');
  p.addEventListener('click',e=>e.stopPropagation());
  document.body.appendChild(p);placePop(p,btn);
  p.querySelectorAll('.month-opt').forEach(b=>b.onclick=()=>{
    const v=b.dataset.v;
    if(kind==='co'){tkCompany=v;$('#tkCompanyText').textContent=v||'全部公司'}
    else{tkTrain=v;$('#tkTrainText').textContent=v||'全部班列'}
    closeDatePops(true);renderTkModal();
  });
}
function resetTkFilters(){
  tkQuery='';$('#tkSearch').value='';$('#tkSearchClear').classList.add('dim');
  tkCompany='';$('#tkCompanyText').textContent='全部公司';
  tkTrain='';$('#tkTrainText').textContent='全部班列';
  tkRange=null;$('#tkRangeText').textContent='选择范围';$('#tkRangeBtn').classList.add('empty');
}
function openTrackingModal(){resetTkFilters();renderTkModal();openOverlay($('#trackingModal'))}
$('#trackingOpenModal').addEventListener('click',e=>{e.stopPropagation();openTrackingModal()});
$('#trackingCard').addEventListener('click',e=>{if(e.target.closest('button,label.check,#trackTabs,.toolbar'))return;openTrackingModal()});
$('#tkSearch').addEventListener('input',e=>{tkQuery=e.target.value.trim();$('#tkSearchClear').classList.toggle('dim',!tkQuery);renderTkModal()});
$('#tkSearchClear').addEventListener('click',()=>{tkQuery='';$('#tkSearch').value='';$('#tkSearchClear').classList.add('dim');$('#tkSearch').focus();renderTkModal()});
$('#tkCompanyBtn').addEventListener('click',e=>{e.stopPropagation();$('#tkOptPop')?closeDatePops(true):openTkOptPop('co')});
$('#tkTrainBtn').addEventListener('click',e=>{e.stopPropagation();$('#tkOptPop')?closeDatePops(true):openTkOptPop('train')});
$('#tkRangeBtn').addEventListener('click',e=>{
  e.stopPropagation();const cur=$('#rangePop');
  if(cur&&!cur.dataset.closing)closeDatePops();
  else{closeDatePops(true);openRangePop('tracking')}
});
$('#tkReset').addEventListener('click',()=>{resetTkFilters();renderTkModal()});

/* 主页右下：一键回到最上方 */
const wsMain=$('.workspace');
function syncBackTop(){$('#backTopBtn').hidden=wsMain.scrollTop<200||!$('#scrim').hidden||!$('#noticePop').hidden||!!document.querySelector('.dp-pop:not([hidden])')}
wsMain.addEventListener('scroll',syncBackTop,{passive:true});
$('#backTopBtn').addEventListener('click',()=>wsMain.scrollTo({top:0,behavior:'smooth'}));
syncBackTop();

/* ===== 单一数据源派生全部计数 + 30 秒安全刷新 + 对话框可访问性 ===== */
function syncAllCounts(){
  const set=(id,n,unit)=>{const el=$(id);if(el)el.innerHTML=n+'<small>'+unit+'</small>'};
  if(demoPlaceholder()){['#kpiError','#kpiPool','#kpiManual','#kpiUnshipped','#fwdTotal','#kpiOverdue'].forEach(id=>set(id,'-',id==='#kpiUnshipped'?'趟':'封'));$('#bellBadge').textContent='-';return}
  const c=SNAP.counts||{};
  set('#kpiError',c.error!=null?c.error:queueRows.filter(r=>r.k==='error').length,'封');
  set('#kpiPool',c.pool!=null?c.pool:queueRows.filter(r=>r.k==='pool').length,'封');
  set('#kpiManual',c.manual!=null?c.manual:queueRows.filter(r=>r.k==='manual').length,'封');
  set('#kpiUnshipped',c.unshipped_trains!=null?c.unshipped_trains:UNSHIPPED.length,'趟');
  set('#fwdTotal',c.today_forwarded!=null?c.today_forwarded:fwdRows.length,'封');
  const ft=$('#fwdModalTitle');if(ft)ft.textContent='今日已转发明细（新旧系统合计 · '+(c.today_forwarded!=null?c.today_forwarded:fwdRows.length)+' 封）';
  const nc=SNAP.notice_counts||{};
  $('#kpiOverdue').innerHTML=(nc.overdue_unread!=null?nc.overdue_unread:notices.filter(n=>n.group==='not_entered').reduce((s,n)=>s+(n.groupSize||1),0))+'<small>封</small>'; // 全局 overdue_unread
  $('#bellBadge').textContent=nc.total!=null?nc.total:notices.length; // 全局 notice_counts.total
}
function stampRefresh(){
  const d=new Date(),hh=pad(d.getHours()),mm=pad(d.getMinutes());
  $('#refreshLabel').textContent='上次刷新 '+hh+':'+mm;
}
let lastRefresh=Date.now();
window.__forceRefreshFail=false; // QA 可置 true 复现刷新失败态；正式版由接口异常触发
async function refreshData(manual=false){
  if(window.__forceRefreshFail)throw new Error('模拟接口异常');
  const r=await apiGet('api/dashboard/snapshot');
  if(!r||!r.ok)throw new Error((r&&r.reason)||'接口返回异常');
  applySnapshot(r);
  if(!calInit&&SNAP.today){calInit=true;calY=+SNAP.today.slice(0,4);calM=+SNAP.today.slice(5,7)-1;}
  renderNotices();renderQueue();renderFwd();renderCal();renderTodo();renderBatches();renderTracking();syncAllCounts();renderQueueAction();renderFwdHist();
  if($('#trackingModal').hidden)renderTkModal();
  if($('#todoHistoryModal').hidden)renderHist();
  lastRefresh=Date.now();stampRefresh();
  if(manual)showToast('已刷新','站内通知 · 30 秒自动刷新','info');
}
function doRefresh(manual=false){
  const editing=/INPUT|TEXTAREA|SELECT/.test(document.activeElement?.tagName||'');
  if(!manual&&(!$('#scrim').hidden||!$('#noticePop').hidden||document.querySelector('.dp-pop:not([hidden])')||editing||holdSrc||document.hidden))return;
  return refreshData(manual).catch(err=>{
    showToast('刷新失败，点击重试',esc(err.message||'请稍后重试'),'error',4200,'refreshFail');
  });
}
setInterval(()=>{if(Date.now()-lastRefresh>=30000)doRefresh(false)},15000);
$('#refreshBtn').addEventListener('click',()=>doRefresh(true));
$$('.modal,.drawer').forEach(el=>{
  el.setAttribute('role','dialog');el.setAttribute('aria-modal','true');
});
$$('.close').forEach(b=>{if(!b.getAttribute('aria-label'))b.setAttribute('aria-label','关闭')});
$$('.cal-day').forEach(d=>{if(!d.getAttribute('role')){d.setAttribute('role','button');d.setAttribute('tabindex','0')}});
/* 日历键盘 Enter/Space 已在 renderCal() 元素级绑定，避免冒泡导致开两次抽屉 */

/* ===== 鉴权（沿用 auth_mode.js 双模式；不新增鉴权方式） ===== */
let _gateBound=false;
function showGate(){
  const m=$('#loginModal');if(!m)return;
  m.classList.remove('hidden');
  const u=$('#loginUser');if(u&&!u.value){try{u.value=localStorage.getItem('yxo_last_user')||''}catch(e){}}
  setTimeout(()=>{const t=u&&u.value?$('#loginPass'):u;t&&t.focus()},60);
}
function hideGate(){$('#loginModal')&&$('#loginModal').classList.add('hidden')}
async function initAuth(){
  let meta=null;
  try{const r=await fetch('api/auth_meta',{credentials:'same-origin'});if(r.status===200)meta=await r.json()}catch(e){}
  const mode=(meta&&meta.mode)?meta.mode:'auth';
  applyAuthMode(meta||{mode:'auth',users:[]});
  if(AUTH_MODE==='shadow'){
    const sel=$('#whoSel');if(sel)sel.classList.remove('hidden');
    if(typeof fillWhoSel==='function')fillWhoSel();
    return;
  }
  if(!meta){showGate();return}
  const c=await fetch('api/csrf',{credentials:'same-origin'}).then(r=>r.json()).catch(()=>({}));
  CSRF=c.csrf_token||'';
  const wn=$('#whoName');if(wn&&meta.username)wn.textContent=meta.username;
}
(function bindGate(){
  if(_gateBound)return;_gateBound=true;
  const loginBtn=$('#loginGo');
  const doLogin=async()=>{
    const u=($('#loginUser')?.value||'').trim(),p=($('#loginPass')?.value||'');
    const err=$('#loginErr');if(err)err.textContent='';
    if(!u||!p){if(err)err.textContent='请输入用户名和密码';return}
    try{
      if(!CSRF){const c=await fetch('api/csrf',{credentials:'same-origin'}).then(r=>r.json()).catch(()=>({}));CSRF=c.csrf_token||''}
      const rm=!!($('#loginRemember')?.checked);
      const r=await fetch('api/login',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-CSRF-Token':CSRF},body:JSON.stringify({username:u,password:p,remember_me:rm})});
      const j=await r.json().catch(()=>({}));
      if(r.status===200&&j.ok){try{localStorage.setItem('yxo_last_user',u)}catch(e){}location.reload();return}
      if(err)err.textContent='登录失败：'+((j&&j.msg)||('HTTP '+r.status));
    }catch(e2){if(err)err.textContent='登录失败（网络异常）'}
  };
  if(loginBtn)loginBtn.addEventListener('click',doLogin);
  const pw=$('#loginPass');if(pw)pw.addEventListener('keydown',e=>{if(e.key==='Enter')doLogin()});
  const lo=$('#logoutBtn');if(lo)lo.addEventListener('click',()=>{fetch('api/logout',{method:'POST',credentials:'same-origin'}).then(()=>location.reload()).catch(()=>location.reload())});
  const cp=$('#chpwBtn');
  if(cp)cp.addEventListener('click',()=>{
    if(AUTH_MODE!=='auth'){showToast('当前模式不支持修改密码','','info');return}
    ['chpwOld','chpwNew','chpwNew2'].forEach(id=>{$('#'+id)&&($('#'+id).value='')});
    const e=$('#chpwErr');if(e)e.textContent='';
    $('#chpwModal')&&$('#chpwModal').classList.remove('hidden');
    $('#chpwOld')&&$('#chpwOld').focus();
  });
  const cancel=$('#chpwCancel');if(cancel)cancel.addEventListener('click',()=>$('#chpwModal')&&$('#chpwModal').classList.add('hidden'));
  const go=$('#chpwGo');
  if(go)go.addEventListener('click',async()=>{
    const o=$('#chpwOld')?.value||'',n=$('#chpwNew')?.value||'',n2=$('#chpwNew2')?.value||'';
    const err=$('#chpwErr');
    if(!o||!n||!n2){if(err)err.textContent='请完整填写三项';return}
    if(n!==n2){if(err)err.textContent='两次新密码不一致';return}
    try{
      const r=await fetch('api/change_password',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-CSRF-Token':CSRF},body:JSON.stringify({old_password:o,new_password:n})});
      const j=await r.json().catch(()=>({}));
      if(r.status===200&&j.ok){$('#chpwModal')&&$('#chpwModal').classList.add('hidden');showToast('密码已修改','请重新登录','success');setTimeout(()=>location.reload(),1200)}
      else if(err)err.textContent=(j&&j.msg)||('修改失败（HTTP '+r.status+'）');
    }catch(e2){if(err)err.textContent='修改失败（网络异常）'}
  });
})();

async function boot(){
  await initAuth();
  try{await refreshData(false)}catch(err){showToast('数据加载失败，点击重试',esc(err.message||'请稍后重试'),'error',4200,'bootFail')}
  moveTabSelection();refreshMineCheckboxes();stampRefresh();
  /* 深链：/?qa=inbox|pool|error|manual → 打开邮件处置台并预选对应标签 */
  try{
    const qp=new URLSearchParams(location.search).get('qa');
    const map={inbox:'inbox',inbox_overdue:'inbox',pool:'pool',error:'error',manual:'manual',all:'all'};
    const k=map[qp];
    if(k){
      qaFilter=k;$$('#qaTabs button').forEach(x=>x.classList.toggle('active',x.dataset.q===k));
      renderQueueAction();openOverlay($('#queueActionModal'));
    }
  }catch(e){}
}
boot();
})();
