
const TASKS=[['checkin','签到'],['activity','活跃地图'],['keepalive','token 保活'],
  ['travel','猫猫旅行'],['school','开学季'],['cat','夜猫子']];
let currentView='overview';
let aliases=[];
let chatAbort=null;
let chatHistory=[]; // 测试台会话历史（多轮对话带入上游）

function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function toast(msg,err){const d=document.createElement('div');d.className='toast'+(err?' err':'');
  d.textContent=msg;document.getElementById('toast').appendChild(d);
  setTimeout(()=>d.remove(),4000);}

async function api(path,opts={}){
  const r=await fetch('/api/panel'+path,{...opts,headers:{'Content-Type':'application/json',...(opts.headers||{})}});
  // 401 不再跳 /login（新后端 /login 与 / 同壳，会循环重载）：就地拉起嵌入式登录视图（改单4）。
  if(r.status===401){showLogin();throw new Error('unauthorized');}
  const d=await r.json().catch(()=>({}));
  if(!r.ok)throw new Error(d.error?.message||('HTTP '+r.status));
  // 信封适配层（改单1）：新后端成功形 {ok:true,data:{…}} 解包为混合形 {ok:true,...d.data}。
  // 保留 ok 位——全部 if(!r.ok)/r.err 守卫在成功路径恒真、失败已在上一行抛出，
  // 与 Go「200+{ok:false,err}」行为等价（对账表 §1.2）；不裸返 d.data（守卫会误判进错误分支）。
  return d.data!==undefined?{ok:true,...d.data}:d;
}
function post(path,body){return api(path,{method:'POST',body:JSON.stringify(body||{})});}
async function doLogout(){try{await post('/logout',{});}catch(e){}showLogin();}

/* ---------- 嵌入式登录视图（改单4，决策④a案） ----------
   视觉抠自 Go 时代独立登录页（panel_auth.go panelLoginHTML）：深色卡片 + 绿点品牌 + 全宽按钮。
   唯一破坏点：补「用户名」输入框（新后端 POST {username,password} 双字段必填，Go 时代只有 password）。
   401 → 就地拉起，不再跳 /login —— 消灭「无 cookie → 401 → /login 同壳 → 再 401」循环重载。 */
function showLogin(){
  const m=document.getElementById('login-mask');
  if(!m)return;
  m.classList.add('on');
  const u=document.getElementById('lg-user');
  if(u)u.focus();
}
function hideLogin(){document.getElementById('login-mask').classList.remove('on');}
async function submitLogin(e){
  e.preventDefault();
  const btn=document.getElementById('lg-btn'),err=document.getElementById('lg-err');
  const username=(document.getElementById('lg-user').value||'').trim();
  const password=document.getElementById('lg-pass').value||'';
  if(!username||!password){err.textContent='请输入用户名与密码';return;}
  btn.disabled=true;err.textContent='';
  try{
    const r=await fetch('/api/panel/login',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({username:username,password:password})});
    const d=await r.json().catch(()=>({}));
    if(r.ok&&d.ok!==false){location.reload();}
    else{
      const retry=d&&d.data&&d.data.retry_after_seconds;
      err.textContent=(d.error&&d.error.message)||('登录失败'+(retry?('，'+retry+' 秒后可重试'):''));
    }
  }catch(ex){err.textContent='网络错误：'+ex.message;}
  finally{btn.disabled=false;}
}

function badge(text,cls){return '<span class="pill '+cls+'">'+esc(text)+'</span>';}
function tag(provider){
  // 各 provider 一色，避免落到默认分支与 workbuddy 同色而混淆。
  const cls=provider==='doubao'?'db':(provider==='trae'?'trae':(provider==='codearts'?'ca':(provider==='loomy'?'lm':(provider==='relay'?'rl':'wb'))));
  return '<span class="tag '+cls+'">'+esc(provider)+'</span>';
}
function emptyRow(cols,msg){return '<tr><td colspan="'+cols+'" class="empty">'+esc(msg)+'</td></tr>';}

function goView(v){
  const a=document.querySelector('#nav a[data-v="'+v+'"]');
  // 改单6：隐藏页签不可入（hash 深链同样拦截）；恢复页面=去导航 style 后本守卫自动放行。
  if(!a||a.style.display==='none')return;
  document.querySelectorAll('#nav a').forEach(x=>x.classList.remove('on'));
  a.classList.add('on');currentView=v;
  document.getElementById('title').textContent=a.textContent.replace(/[◈◉◎⚿▦≡▶⚙ⓘ]/g,'').trim();
  document.querySelectorAll('section[data-v]').forEach(s=>s.hidden=(s.dataset.v!==v));
  // 页签写进 hash：刷新后停在原页，链接可以直接分享到某一页（如 #guide）。
  // 用 replaceState 而不是给 hashchange 挂监听——避免「改 hash → 触发监听 → 再改 hash」的回环。
  if(location.hash!=='#'+v)history.replaceState(null,'','#'+v);
  loadView(v);
  window.scrollTo({top:0,behavior:'smooth'});
}
document.querySelectorAll('#nav a').forEach(a=>a.onclick=()=>goView(a.dataset.v));

// 全页唯一的刷新入口：只重载当前页签，替代此前每个面板各挂一个「刷新」。
function refreshView(){loadView(currentView);}

function loadView(v){
  ({overview:loadOverview,accounts:loadAccounts,relay:loadRelay,access:loadAccess,
    guide:loadGuide,logs:loadLogs})[v]?.();
}

// loadGuide 上手引导页：把客户端接入的 Base URL 按当前访问地址算出来，
// 避免在页面上写死 127.0.0.1（局域网访问时写死值会把人带错）。
function loadGuide(){
  const el=document.getElementById('guide-base');
  if(el)el.textContent=location.origin+'/v1';
}

// copyText 复制按钮统一入口：优先 Clipboard API，失败回落 execCommand。
// 面板可能以 http://<局域网IP> 访问，那种来源不是安全上下文，Clipboard 会拒绝。
async function copyText(btn){
  const t=btn.dataset.copy||'';
  try{await navigator.clipboard.writeText(t);toast('已复制');}
  catch(e){
    const ta=document.createElement('textarea');ta.value=t;document.body.appendChild(ta);
    ta.select();try{document.execCommand('copy');toast('已复制');}catch(e2){toast('复制失败，请手动选择',true);}
    ta.remove();
  }
}

/* ---------- 实时使用 / 请求日志：公共格式化 ---------- */
function fmtTime(iso){if(!iso)return '—';const s=String(iso);
  // Go 的 time.Time 零值序列化为 0001-01-01T00:00:00Z，显示成「01-01 08:00:00」会被误读为真实活动时间。
  if(s.startsWith('0001-')||s.startsWith('1970-01-01T00:00:00'))return '—';
  const d=new Date(iso);if(isNaN(d.getTime()))return String(iso);
  const p=n=>String(n).padStart(2,'0');
  return p(d.getMonth()+1)+'-'+p(d.getDate())+' '+p(d.getHours())+':'+p(d.getMinutes())+':'+p(d.getSeconds());}
// fmtTS 接受秒或毫秒时间戳：豆包签到结果的 ts 是 Unix 秒（后端 time.Now().Unix()）。
function fmtTS(v){const n=Number(v);if(!n)return '—';return fmtTime(new Date(n>1e12?n:n*1000).toISOString());}
function fmtDur(ms){if(ms==null||ms<0)return '—';if(ms<1000)return ms+'ms';
  return (ms/1000).toFixed(ms<10000?2:1)+'s';}
function fmtTok(t){if(t==null||t<0)return '—';if(t>=1000)return (t/1000).toFixed(1)+'k';return String(t);}
function stBadge(code){if(!code)return badge('—','warn');
  return (code>=200&&code<400)?badge(code,'ok'):badge(code,'bad');}
function modelCell(e){
  // 主显示：客户端请求的别名；副显示：可读上游名 + 内部 key。
  // 豆包内部 key 有数字形态（auto → 9），单独标「内部 key」避免被当成模型名或脏数据。
  const main=e.alias||e.model_name||e.model||'—';
  const nm=(e.model_name&&e.model_name!==main)?e.model_name:'';
  const key=(e.model&&e.model!==main&&e.model!==nm)?e.model:'';
  const parts=[];
  if(nm)parts.push(nm);
  if(key)parts.push('内部 key '+key);
  const extra=parts.length?'<span class="small muted"> → '+esc(parts.join(' / '))+'</span>':'';
  return '<span class="mono" style="color:var(--fg)">'+esc(main)+'</span>'+extra;
}
// renderRecent 渲染请求流水表；limit 控制概览（少）与日志页（多）复用同一份渲染逻辑。
function renderRecent(el,rows,limit){
  el.innerHTML='<tr><th>时间</th><th>Provider</th><th>模型</th><th>账号</th><th>状态</th>'+
    '<th class="tbl-num">耗时</th><th class="tbl-num">Token</th></tr>'+
    (rows.length?rows.slice(0,limit).map(e=>'<tr>'+
      '<td class="small muted">'+esc(fmtTime(e.at))+'</td>'+
      '<td>'+tag(e.provider)+'</td>'+
      '<td>'+modelCell(e)+(e.stream?' <span class="tag">流式</span>':'')+'</td>'+
      // trae 是外部进程，账号由 trae2api 内部轮询，不会回传用了哪个号 ——
      // 显示「—」会让人以为网关丢了这个字段。这里如实说明。
      '<td>'+esc(e.account||((e.provider==='trae')?'（trae 内部轮询）':'—'))+'</td>'+
      '<td>'+stBadge(e.status)+(e.superseded?' <span class="small muted" title="本次尝试失败后被切到下一 provider，不是最终响应">已切换</span>':'')+'</td>'+
      '<td class="tbl-num">'+esc(fmtDur(e.ms))+'</td>'+
      '<td class="tbl-num">'+esc(fmtTok(e.tokens))+'</td></tr>').join('')
    :emptyRow(7,'窗口内暂无请求（仅保留最近 500 条，重启不清零）'));
}

// todayStartIso：用量卡片「今日」口径钉死北京日界（今日 00:00+08:00，派单措辞原样），
// 不随浏览器时区跑偏；后端 _dt_param 走 fromisoformat，+08:00 偏移原样可解析。
function todayStartIso(){
  const now=new Date();
  const bj=new Date(now.getTime()+now.getTimezoneOffset()*60000+8*3600000);
  const p2=v=>('0'+v).slice(-2);
  return bj.getFullYear()+'-'+p2(bj.getMonth()+1)+'-'+p2(bj.getDate())+'T00:00:00+08:00';
}
async function loadOverview(){
  try{
    // 侧栏底部的端口显示原来由已删除的「设置」页填充，改在这里落一次。
    document.getElementById('foot-port').textContent=location.host||'—';
    // 改单8-A（(i) 方案）：/overview /activity 旧形状端点作废，数据源改道既有端点派生——
    //   用量卡片 = /requests 双查询（无参 + since=今日00:00+08:00）Σsummary.models（tokens=-1 不计）；
    //   Provider 表 = /relay/status（§3.6 summary/key_counts）+ /accounts（§1.3.1 pools[].summary）合并；
    //   实时块 recent/window = /requests 的 items/summary.window 直喂（既有映射 rowToRecent/renderRecent）。
    // 实时三数与选号控件 = v1.6 §1.9 已签发（GET /runtime + POST /provider-order）：in_flight 进程态、
    // last5m 日志派生、selection_mode/provider_order 只读透传；accounts[] 不签（概览零消费，消费点在隐藏号池页）。
    const [ra,rt,accD,rsD,rvm]=await Promise.all([
      api('/requests?limit=8'),                                       // 无参：Σ累计 + items→recent（limit 只裁 items，summary 聚合域=过滤后全集）
      api('/requests?limit=1&since='+encodeURIComponent(todayStartIso())),
      api('/accounts').catch(()=>null),                               // 单源失败不炸整读（五池读取纪律同款）
      api('/relay/status').catch(()=>null),
      api('/runtime').catch(()=>null),                                // v1.6 §1.9 实时视图；未落地/失败走 A 半诚实「—」，落地即点亮
    ]);
    // 用量卡片：今日 / 累计。派生自 summary.models 聚合域（=过滤后全集，实测可大于 window 的 500 环形——
    // 两域不同属契约预期 §4.2）；累计位随 activity.jsonl 文件保留期，不是终身累计。token 位同日志页现状（-1 不计）。
    const msAll=(((ra||{}).summary)||{}).models||[], msDay=(((rt||{}).summary)||{}).models||[];
    const sumReq=ms=>ms.reduce((a,m)=>a+(Number(m.requests)||0),0);
    const sumTok=ms=>ms.reduce((a,m)=>a+Math.max(0,Number(m.tokens)||0),0); // tokens=-1 不计（§4.2 sum(max(tokens,0)) 同口径）
    const u={today_req:sumReq(msDay),total_req:sumReq(msAll),
      today_tokens:sumTok(msDay),total_tokens:sumTok(msAll)};
    const num=v=>Number(v||0).toLocaleString();
    const uc=document.getElementById('ov-cards');
    if(uc){
      uc.innerHTML=[
        ['今日请求', num(u.today_req), '/ '+num(u.total_req)],
        ['今日 token', num(u.today_tokens), '/ '+num(u.total_tokens)],
      ].map(([k,v,t])=>'<div class="card"><div class="k">'+esc(k)+
          '</div><div class="v">'+esc(v)+'<small style="font-size:12px;color:var(--dim);font-weight:400"> '+esc(t)+'</small></div></div>').join('');
    }
    document.getElementById('health').textContent='已连接';
    document.getElementById('health').className='pill ok';
    // —— Provider 表合并（改单8-A）：relay=/relay/status 的 summary/key_counts + keys[].enabled；
    // 其余池=/accounts 的 pools[].summary{count,enabled,healthy}。健康不可测的池（源无运行态字段、
    // §1.3.1 恒 unknown）healthy 恒 0——不挪用 enabled 当 healthy（§1.2.3 禁语义挪用），显「—」不冒充「异常」。
    const pools={};
    ((((accD||{}).pools))||[]).forEach(pl=>{pools[pl.pool]=pl;});
    function poolProv(name){
      const pl=pools[name];
      if(!pl||pl.exists===false)return {noSource:true}; // 数据源读不到 → 「— / —」，不印 0（不印假零）
      const s=pl.summary||{};
      return {healthy:Number(s.healthy)||0,total:Number(s.count)||0,enabled:Number(s.enabled)||0,
        unmeasured:pl.status==='unknown'&&Number(s.count)>0};
    }
    const rsum=(((rsD||{}).summary))||{};
    let ren=0; ((((rsD||{}).endpoints))||[]).forEach(e=>(e.keys||[]).forEach(k=>{if(k.enabled)ren++;}));
    const relayTotal=Number(rsum.keys)||0;
    const relayProv=relayTotal>0
      ?{healthy:Number(rsum.healthy_keys)||0,total:relayTotal,enabled:ren,unmeasured:false}
      :((pools.relay&&pools.relay.exists!==false)?poolProv('relay'):undefined);
    const d={providers:{doubao:poolProv('doubao'),trae:poolProv('trae'),relay:relayProv,
      // codearts/loomy 池真值（§1.3.1 五池有 summary）——行数随 §1.9 签发形状走（裁决②翻案，见下方 order）。
      loomy:poolProv('loomy'),codearts:poolProv('codearts'),
      // workbuddy 在 /accounts 五池（trae/relay/doubao/loomy/codearts）之外，迁移库无读面 → 真值缺显「—」。
      workbuddy:{noSource:true}},
      // §1.9 provider_order{order,source:"override"|"config"} 与旧 footer 三元（'override'?运行时偏好:来自别名配置）天然咬合。
      provider_order:(rvm&&rvm.provider_order)||{}};
    // §1.9 runtime 形状先行落码（in_flight 全键恒值/last5m 直读总数/selection_mode 只读）；
    // 端点未落地 rvm=null → 走 A 半诚实「—」，贝洛奇端点上线即零改动点亮。
    const act={in_flight:(rvm&&rvm.in_flight)||null,
      last5m:(rvm&&rvm.last5m)||null,
      selection_mode:(rvm&&rvm.selection_mode)||undefined,
      window:((((ra||{}).summary))||{}).window||{},
      recent:((((ra||{}).items))||[]).map(rowToRecent)};
    // 概览页不再堆健康卡片：Provider 与路由表已经逐行给了 健康/总数，
    // 顶部重复一遍只是占高度（用户 2026-11-22 明确要求删除）。
    // 选号模式直接取 pool 的实际状态（act.selection_mode），不在前端另存一份。
    // 标题栏不再放「X 优先」「选号：优先级」两个徽标：前者与表格顺序列重复，
    // 后者并到说明行，避免标题堆状态。
    const mode=act.selection_mode||d.selection_mode||'weighted'; // §1.9 只读透传（"priority"|"weighted"，键缺=weighted）
    const hintEl=document.getElementById('ov-providers-hint');
    if(hintEl){
      hintEl.textContent='顺序＝自动路由先试哪一侧（首字节前失败才切另一侧，可直接拖拽行调整）；'
        +'「选号：'+(mode==='priority'?'优先级':'加权随机')+'」的切换与账号级优先级都在「账号」页；'
        +'『未接线』＝网关尚未接入该平台的请求分发（排期中），并非平台故障。';
    }
    // 路由顺序与 Provider 明细合并为一张表：原「路由优先级」+「Provider 状态」两块重复展示同一批 Provider。
    const po=d.provider_order||{},p=d.providers||{},infl=act.in_flight||{};
    // relay 号池即使分发未启用也能管理，仍要显示一行并标注「未启用分发」，
    // 否则用户在表中看不到中转站，误以为没接进来。
    // 裁决②翻案（2026-11-30 team-lead 证据推翻原「维持 4 行」）：行数随 §1.9 签发形状走，不加行、不加过滤。
    // 端点落地=全枚举 6 行真值（loomy/codearts 走 /accounts 五池「— / N」真值，同 doubao 行形态）；
    // /runtime 缺席才显旧兜底 3+relay=4 行。数据随行是旧壳原行为，强制 4 行要加过滤=改行为。
    const order=(po.order&&po.order.length)?po.order.slice():['doubao','workbuddy','trae'];
    if(p.relay&&!order.includes('relay'))order.push('relay');
    const rows=order.map((n,i)=>{
      const x=p[n]||{};
      const healthy=Number(x.healthy||0), total=Number(x.total||0);
      // workbuddy 是本地池，接线即在线；外部 provider 以健康数为准（total>0 但 healthy=0 = 全部不可用）。
      const online=n==='workbuddy'?true:healthy>0;
      // relay「未启用分发」旧语义=分发开关 off；迁移库无该开关，最近真值=有 key 但无一启用。
      const relayOff=n==='relay'&&x&&total>0&&x.enabled===0;
      // 真值化（改单8-A）：读面缺（noSource）或健康不可测（unmeasured，§1.3.1 恒 unknown）→
      // 状态与健康列显「—」（stBadge 同款），不挪用 enabled 当 healthy，不冒充「异常/在线」。
      const noTruth=!!(x.noSource||x.unmeasured);
      // 未接线词汇（用户 2026-12-01）：dispatch_wired=false = 网关还没把请求分发接到该平台（排期中），
      // 并非平台故障；字段缺失（旧端点回归）回退现行为。健康列照旧显真值，不动。
      const wm=((accD||{}).dispatch_wired)||null; const wired=wm?wm[n]!==false:true;
      const statusCell=!wired
        ?'<span title="网关还不能把请求路由到该平台（接入排期中），并非平台故障">'+badge('未接线','warn')+'</span>'
        :(relayOff?badge('未启用分发','warn')
        :(noTruth?'<span title="账号健康不可测或无读面，不代表失效">'+badge('未知','warn')+'</span>'
        :badge(online?'在线':(total>0?'异常':'未启用'),online?'ok':'bad')));
      const healthCell=noTruth
        ?'<span class="small muted">'+(x.noSource?'— / —':'— / '+esc(total))+'</span>'
        :badge(String(healthy),'ok')+' <span class="small muted">/ '+esc(total)+'</span>';
      // Provider 行可拖拽：顺序决定自动路由先试哪一侧，用户要求直接在这里排。
      return '<tr class="prow" draggable="true" data-provider="'+esc(n)+'" style="cursor:move"'+
        ' ondragstart="onProvDragStart(event)" ondragover="onProvDragOver(event)"'+
        ' ondragleave="onProvDragLeave(event)" ondrop="onProvDrop(event)" ondragend="onProvDragEnd(event)">'+
        '<td class="tbl-num mono">'+(i+1)+'</td><td>'+tag(n)+'</td>'+
        '<td>'+healthCell+'</td>'+
        '<td class="tbl-num">'+(act.in_flight==null?'—':esc(infl[n]??0))+'</td>'+
        '<td>'+statusCell+'</td></tr>';
    }).join('')+
      '<tr><td colspan="5" class="small muted" style="padding:6px 12px">顺序来源：'+
      esc(po.source==='override'?'已保存的运行时偏好':'来自别名配置')+'</td></tr>';
    document.getElementById('ov-providers').innerHTML=
      '<tr><th style="width:76px;white-space:nowrap">顺序</th><th>Provider</th>'+
      '<th>健康 / 总数</th><th class="tbl-num">在途</th><th>状态</th></tr>'+rows;
    // 实时使用：近 5 分钟吞吐（在途已在 Provider 表逐行给出，此处不再重复）。
    // last5m=§1.9 直读总数（旧形只数 workbuddy+doubao 两键是 Go 两 provider 残形，归一后直读即全 provider 合计）；
    // /runtime 未落地显「—」（不印 0 冒充「5 分钟没流量」）。
    const l5=act.last5m||null;
    const req5=l5?(Number(l5.requests)||0):null;
    const ok5=l5?(Number(l5.ok)||0):null;
    document.getElementById('ov-chips').innerHTML=[
      ['近 5 分钟',req5==null?'—':req5,req5==null?'':'次'],
      ['其中成功',ok5==null?'—':ok5,ok5==null?'':'次'],
      ['成功率',(req5==null||!req5)?'—':Math.round(ok5*100/req5)+'%',''],
    ].map(([k,v,s])=>'<div class="chip'+(Number(String(v).replace('%',''))>0?' on':'')+'">'+esc(k)+'<b>'+esc(v)+'</b>'+esc(s)+'</div>').join('');
    const win=act.window||{};
    document.getElementById('ov-window').textContent='窗口 '+(win.count||0)+'/'+(win.capacity||0);
    renderRecent(document.getElementById('ov-recent'),act.recent||[],8);
    // 原「测试台」「任务」两页已并入概览：一并驱动其下拉与表格。
    // loadModels 顺带刷新接入页的别名表（隐藏元素，无副作用）。
    // 改单6：签到/任务面板已首版隐藏（其 /checkin /pool 未实现会 404 toast）——摘除 loadTasks()，HTML 保留。
    loadModels();
  }catch(e){document.getElementById('health').textContent='连接失败';
    document.getElementById('health').className='pill bad';toast(e.message,true);}
}

/* ---------- Provider 路由优先序（概览页控件） ---------- */
// 注意区分两件事：本节的顺序决定自动路由先试哪一侧；「选号模式」（优先级/加权随机）
// 决定同一 provider 内部怎么挑账号，开关已移到「账号」页标题栏。

// dragRow 返回 <tr> 的属性串（**不含结尾的 >**）。
// 调用方写法固定为 '<tr'+dragRow(...)+'>...'；若此处再带一个 '>'，
// 每行会多出一个文本节点，浏览器按表格模型把它提升到表格外，页面上表现为多余的 ">" 残字。
function dragRow(provider,id,label){
  return ' draggable="true" class="drag-row" data-provider="'+esc(provider)+'" data-id="'+esc(id)+'"'+
    ' ondragstart="onDragStart(event)" ondragover="onDragOver(event)" ondragleave="onDragLeave(event)"'+
    ' ondrop="onDrop(event)" ondragend="onDragEnd(event)" title="拖拽调整优先级"';
}
function prioBadge(p){return '<span class="pill prio">'+(p&&p>0?esc(p):'—')+'</span>';}

// 账号页只保留「管理与操作」维度：优先级、启停、导入。积分/在途/成功率归「号池」页。
/* ---------- 中转站（relay）：多站点多 key 号池 ---------- */
let relayData=null;
async function loadRelay(){
  const body=document.getElementById('relay-body');
  const healthEl=document.getElementById('relay-health');
  const notwired=document.getElementById('relay-notwired');
  const disabled=document.getElementById('relay-disabled');
  try{
    const d=await api('/relay/status');
    relayData=d;
    notwired.style.display='none';
    // 改单5：顶层 enabled/healthy/total 新形状无对应 —— enabled 横幅代码原样保留（恒不显示=自然常隐），
    // 「健康 X/Y」改读 summary.healthy_keys/summary.keys（对账表 §2.2-④ 映射）。
    const rs=d.summary||{};
    disabled.style.display=d.enabled===false?'':'none';
    body.style.display='';
    healthEl.textContent='健康 '+(rs.healthy_keys||0)+'/'+(rs.keys||0)+' 把 key'+(d.enabled===false?' · 未启用分发':'');
    body.innerHTML=renderRelayEndpoints(d.endpoints||[]);
  }catch(e){
    // 503 = 未接线，其它是真实错误。
    const unwired=/not wired|未接线/.test(e.message||'');
    notwired.style.display=unwired?'':'none';
    disabled.style.display='none';
    body.style.display=unwired?'none':'';
    if(!unwired)body.innerHTML='<div class="hint">加载失败：'+esc(e.message)+'</div>';
    healthEl.textContent='—';
  }
}
function renderRelayEndpoints(endpoints){
  if(!endpoints.length)return '<div class="hint">还没有站点。点右上角「+ 站点」添加第一个 OpenAI 兼容中转站。</div>';
  let h='<div class="hint" style="margin:0 0 8px">'
    +'优先级决定自动选号的先后：<b>数字越小越先试</b>（1 最优先，0/空＝未排序、排最后）。'
    +'站点之间拖动卡片可调整「先试哪个中转站」；同一站点内，只有最高一档优先级的健康 key 会被使用，'
    +'该档全部冷却或停用后才降级到下一档。'
    +'</div><div class="relay-wrap">';
  endpoints.forEach((ep,ei)=>{
    const mm=Object.keys(ep.model_map||{}).map(k=>esc(k)+'→'+esc(ep.model_map[k])).join(', ')||'（无映射，别名同名直传）';
    // 站点卡片整体可拖：顺序＝站点级优先级，落点由 onRelayEpDrop 写回 1..N。
    h+='<div class="panel relay-ep" draggable="true" data-ep-name="'+esc(ep.name)+'" data-ep-prio="'+(Number(ep.priority)||0)+'"'
      +' ondragstart="onRelayEpDragStart(event)" ondragover="onRelayEpDragOver(event)"'
      +' ondragleave="onRelayEpDragLeave(event)" ondrop="onRelayEpDrop(event)" ondragend="onRelayEpDragEnd(event)"'
      +' style="margin-bottom:12px">'
      +'<div class="panel-h"><span class="drag-handle" title="拖动调整站点优先级" style="cursor:move">⠿</span>'
      +'<span>'+tag('relay')+' <b>'+esc(ep.name)+'</b> <span class="small muted">'+esc(ep.base_url)+'</span></span>'
      +'<span class="row" style="gap:6px">'+prioBadge(ep.priority)
      +'<button class="ghost" onclick="openRelayKey('+ei+')">+ key</button>'
      +'<button class="ghost" onclick="openRelayQuota('+ei+')">额度账号</button>'
      +'<button class="ghost" onclick="openRelayEndpoint('+ei+')">编辑</button>'
      +'<button class="ghost" onclick="removeRelayEndpoint('+ei+')">删站点</button></span></div>'
      +'<div class="panel-b" style="padding:8px 16px">'+renderRelayQuota(ep)+'<div class="hint" style="margin:0 0 8px">模型映射：'+mm+'</div>'
      +'<div class="scroll"><table><tr><th>#</th><th>Key</th><th>名称</th><th>优先级</th><th>状态</th><th>成功/失败</th><th>最近使用</th><th>操作</th></tr>';
    if(!ep.keys.length){h+='<tr><td colspan="8" class="empty">该站点还没有 key</td></tr>';}
    ep.keys.forEach((k,ki)=>{
      // 改单5：k.disabled/k.cooling 两布尔 → state 三态归一（disabled 优先）+ enabled 兜底（对账表 §2.2-④）。
      const kdis=(k.state==='disabled')||k.enabled===false;
      const kcool=k.state==='cooling';
      // 冷却原因要分得清：欠费冷却充值后自动恢复；key 失效必须换 key。
      // 只显示「冷却 Ns」时用户不知道该充值还是该换 key，是本轮遗留问题的
      // 另一半（智能网关欠费被当成「key 有问题」）。
      const coolTxt=k.cool_kind==='quota'?'欠费冷却 '+k.cool_remaining_sec+'s'
        :(kcool?'冷却 '+k.cool_remaining_sec+'s':'健康');
      const st=kdis?badge('已停用','bad'):badge(coolTxt,kcool?'warn':'ok');
      // 失败原因直接展示（不再只给一个 "·"）：这正是「woken 报 model_not_found
      // 却看不出到底哪里错」的根源 —— 错误藏在 title 里，没人会去 hover。
      // 长文案由后端 summarizeUpstreamErr 压成可读一行，不会撑破表格。
      const lastErr=k.last_err?('<div class="small" style="color:var(--bad);margin-top:3px;max-width:420px;overflow-wrap:anywhere" title="'+esc(k.last_err)+'">'+esc(k.last_err)+'</div>'):'';
      h+='<tr>'
        +'<td class="mono">'+(ki+1)+'</td>'
        +'<td class="mono" title="'+esc(k.fingerprint)+'">'+esc(k.label||k.masked||'—')+'</td>'
        +'<td>'+esc(k.name||'—')+'</td>'
        +'<td><input type="number" min="0" value="'+(Number(k.priority)||0)+'" style="width:64px"'
        +' onchange="setRelayKeyPriority(\''+esc(k.fingerprint)+'\',this)"'
        +' title="1 起越小越优先；0 = 未排序（排在有优先级的之后）"></td>'
        +'<td>'+st+lastErr+'</td>'
        +'<td class="mono">'+(k.success_count||0)+'/'+(k.err_total||0)+'</td>'
        +'<td class="small muted">'+fmtTime(k.last_used)+'</td>'
        +'<td style="white-space:nowrap">'
        +'<button class="ghost" onclick="toggleRelayKey(\''+esc(k.fingerprint)+'\','+(kdis?0:1)+',this)">'+(kdis?'启用':'停用')+'</button> '
        +'<button class="ghost" onclick="testRelayKey(\''+esc(k.fingerprint)+'\',this)">测试</button> '
        // 改单3（W4 重映射）：「编辑」为新增小按钮（视觉例外③，样式随旧件同款）。
        // 独立编辑弹窗 → key/add 带 replaces_fingerprint 原子重建；铁则：严禁复用 add 弹窗做修改。
        +'<button class="ghost" onclick="openRelayKeyEdit('+ei+','+ki+')">编辑</button> '
        +'<button class="ghost" onclick="removeRelayKey(\''+esc(k.fingerprint)+'\',this)">删除</button>'
        +'</td></tr>';
    });
    h+='</table></div></div></div>';
  });
  return h+'</div>';
}
let relayEpDragSrc=null;
function onRelayEpDragStart(e){
  // 只认卡片本身：卡片里还有 table/input，事件会冒泡上来，
  // 不加这层过滤会出现「拖 key 行把整个站点卡片拖动」的怪象。
  const card=e.target.closest&&e.target.closest('.relay-ep');
  if(!card||card!==e.currentTarget){e.preventDefault&&e.preventDefault();return;}
  relayEpDragSrc=card;card.classList.add('dragging');
  if(e.dataTransfer){e.dataTransfer.effectAllowed='move';try{e.dataTransfer.setData('text/plain',card.dataset.epName||'');}catch(_){}}
}
function onRelayEpDragOver(e){
  e.preventDefault();
  const card=e.currentTarget;
  if(card!==relayEpDragSrc)card.classList.add('drag-over');
}
function onRelayEpDragLeave(e){e.currentTarget.classList.remove('drag-over');}
function onRelayEpDragEnd(e){
  e.currentTarget.classList.remove('dragging');
  document.querySelectorAll('.relay-ep').forEach(c=>c.classList.remove('drag-over'));
  relayEpDragSrc=null;
}
async function onRelayEpDrop(e){
  e.preventDefault();
  const target=e.currentTarget;
  target.classList.remove('drag-over');
  if(!relayEpDragSrc||relayEpDragSrc===target)return;
  const wrap=target.parentNode;
  const cards=Array.from(wrap.querySelectorAll('.relay-ep'));
  const fromIdx=cards.indexOf(relayEpDragSrc),toIdx=cards.indexOf(target);
  if(fromIdx<0||toIdx<0)return;
  // 先本地移动，用户立刻看到结果；失败时 loadRelay 会重新拉真值。
  if(fromIdx<toIdx)wrap.insertBefore(relayEpDragSrc,target.nextSibling);
  else wrap.insertBefore(relayEpDragSrc,target);
  const names=Array.from(wrap.querySelectorAll('.relay-ep')).map(c=>c.dataset.epName);
  try{
    const r=await post('/relay/endpoint/reorder',{names:names});
    if(!r.ok)throw new Error(r.err||'排序失败');
    toast('站点优先级已更新');
    loadRelay();
  }catch(err){toast(err.message,true);loadRelay();}
}
// setRelayKeyPriority 改单把 key 的优先级。
// 不做本地乐观更新：一改就可能改变「哪把 key 在被使用」，必须让后端返回真值再重绘。
function setRelayKeyPriority(fp,input){
  const v=parseInt(input&&input.value||'0',10);
  if(!Number.isFinite(v)||v<0){toast('优先级必须是 0 或正整数',true);loadRelay();return;}
  if(input)input.disabled=true;
  post('/relay/key/priority',{fingerprint:fp,priority:v}).then(r=>{
    if(!r.ok){toast(r.err||'设置失败',true);loadRelay();return;}
    toast(v>0?'优先级已设为 '+v:'已取消排序');
    loadRelay();
  }).catch(e=>{toast(e.message,true);loadRelay();});
}

let relayEditingEndpoint=null; // null=新增，否则为 relayData.endpoints 下标

/* ---------- 站点额度（new-api free-call 权益窗口） ---------- */
// 单位说明：上游 window_used/weekly_used 是"已用次数"，amount 模式下站点按
// 「每次折算 N 元」展示成金额。网关不猜单价，直接展示次数比，避免算出错误金额。
function fmtQuota(v){
  const n=Number(v);
  if(!Number.isFinite(n))return '—';
  return (Math.round(n*1000)/1000).toString();
}
function fmtReset(sec){
  const n=Number(sec);
  if(!Number.isFinite(n)||n<=0)return '已重置';
  const h=Math.floor(n/3600),m=Math.floor((n%3600)/60);
  if(h>0)return h+' 小时 '+m+' 分后重置';
  if(m>0)return m+' 分后重置';
  return Math.ceil(n)+' 秒后重置';
}
function renderRelayQuota(ep){
  const q=ep.quota;
  if(!ep.quota_configured && !q){
    return '<div class="hint" style="margin:0 0 8px">未配置额度查询账号。'
      +'点「额度账号」填入该站点的**用户账号**（不是 sk key），即可显示「近 '
      +'N 小时 / 本周」用量，并在额度耗尽时自动避让。</div>';
  }
  if(!q){
    // 改单2/§4.5：quota_user 视图层不回显 —— 只显「已配置」，不显用户名。
    return '<div class="hint" style="margin:0 0 8px">已配置额度查询账号，尚未取回额度。点「刷新额度」。</div>';
  }
  if(q.enabled===false){
    return '<div class="hint" style="margin:0 0 8px">该站点未启用免费额度窗口（enabled=false），不参与自动避让。</div>';
  }
  const winPct=Math.min(100,Math.round((Number(q.window_used)/Math.max(Number(q.window_limit)||1,1e-9))*100));
  const wkPct=Math.min(100,Math.round((Number(q.weekly_used)/Math.max(Number(q.weekly_limit)||1,1e-9))*100));
  // 变量不能叫 badge：会遮蔽外层 badge() 并触发 const 的 TDZ
  // （「Cannot access 'badge' before initialization」整块加载失败）。
  const statePill=q.exhausted?badge('已耗尽','bad'):badge('可用','ok');
  const winTxt=fmtQuota(q.window_used)+' / '+fmtQuota(q.window_limit);
  const wkTxt=fmtQuota(q.weekly_used)+' / '+fmtQuota(q.weekly_limit);
  let h='<div class="row" style="gap:14px;flex-wrap:wrap;align-items:center;margin:0 0 8px">'
    +'<span>'+statePill+' <b>'+esc(q.level_name||'—')+'</b></span>'
    +'<span class="small">近 '+(q.window_hours||5)+' 小时 <b>'+winTxt+'</b>（'+winPct+'%）'
    +'<span class="muted"> · '+esc(fmtReset(q.window_reset_in))+'</span></span>'
    +'<span class="small">本周 <b>'+wkTxt+'</b>（'+wkPct+'%）'
    +'<span class="muted"> · '+esc(fmtReset(q.week_reset_in))+'</span></span>'
    +'<button class="ghost" style="padding:3px 9px;font-size:12px" onclick="refreshRelayQuota(\''+esc(ep.name)+'\',this)">刷新额度</button>'
    +(ep.quota_configured?'<button class="ghost" style="padding:3px 9px;font-size:12px" onclick="openRelayQuota('+relayEndpointIndex(ep.name)+')">改账号</button>':'')
    +'</div>';
  if(q.err){
    h+='<div class="hint" style="margin:0 0 8px;color:var(--bad)">上次取回失败：'+esc(q.err)
      +'（下面显示的是上次成功的值）</div>';
  }
  if(q.exhausted){
    h+='<div class="hint" style="margin:0 0 8px;color:var(--bad)">额度已耗尽：该站点已从选号中自动排除，'
      +'重置后自动恢复；期间请求会切到其它站点或其它 provider。</div>';
  }
  return h;
}
function relayEndpointIndex(name){
  const eps=(relayData&&relayData.endpoints)||[];
  for(let i=0;i<eps.length;i++)if(eps[i].name===name)return i;
  return -1;
}
function openRelayQuota(ei){
  const ep=(relayData&&relayData.endpoints||[])[ei];
  if(!ep)return;
  const configured=!!ep.quota_configured;
  openDlg('额度查询账号 · '+ep.name,
    '<div class="hint" style="margin:0 0 10px">用于读取该站点的「近 N 小时 / 本周」免费额度。'
    +'这里要填**站点登录账号**（邮箱/用户名），不是 <code>sk-</code> 开头的 API key —— '
    +'额度接口只认登录会话。</div>'
    +'<div class="row" style="margin-bottom:8px"><label style="width:80px">账号</label>'
    // 改单2/§4.5：quota_user 不回显 → 不预填（value 去掉），只显「已配置」状态。
    +'<input id="rl-quota-user" class="grow" placeholder="you@example.com"></div>'
    +'<div class="row" style="margin-bottom:8px"><label style="width:80px">密码</label>'
    // 改单5：后端 quota_user/quota_pass 均必填（「留空表示不修改」语义失效）→ 显式重填才改。
    +'<input id="rl-quota-pass" class="grow" type="password" placeholder="'+(configured?'显式重填才改':'站点登录密码')+'"></div>'
    +'<div class="hint">账号密码写入 <code>relay.json</code>（0600，与 sk key 同级保护）；'
    +'面板不回显账号与密码，修改需显式重填两栏。密码变更后会自动重新登录。</div>',
    '<button class="ghost" onclick="closeDlg()">取消</button>'
    +(configured?'<button class="ghost" onclick="clearRelayQuota(\''+esc(ep.name)+'\')">清除</button>':'')
    +'<button onclick="submitRelayQuota(\''+esc(ep.name)+'\',this)">保存并刷新</button>');
}
async function submitRelayQuota(name,btn){
  const user=(document.getElementById('rl-quota-user').value||'').trim();
  const pass=document.getElementById('rl-quota-pass').value||'';
  // 改单5：字段改 quota_user/quota_pass，两栏均必填（后端 v_text required=True）——显式重填才改。
  if(!user||!pass){toast('账号与密码均须填写（显式重填才改）',true);return;}
  btn.disabled=true;
  try{
    const r=await post('/relay/quota/credential',{name:name,quota_user:user,quota_pass:pass});
    if(!r.ok)throw new Error(r.err||'保存失败');
    closeDlg();
    // 保存后立刻取一次：让用户马上看到额度，而不是等下一次轮询。
    try{
      const q=await post('/relay/quota/refresh',{name:name});
      if(q.ok)toast('额度已更新');else toast(q.err||'额度取回失败，账号已保存',true);
    }catch(e){toast('账号已保存，额度取回失败：'+e.message,true);}
    loadRelay();
  }catch(e){toast(e.message,true);btn.disabled=false;}
}
async function refreshRelayQuota(name,btn){
  if(btn)btn.disabled=true;
  try{
    const r=await post('/relay/quota/refresh',{name:name});
    if(!r.ok)throw new Error(r.err||'取回失败');
    toast('额度已更新');loadRelay();
  }catch(e){toast(e.message,true);}finally{if(btn)btn.disabled=false;}
}
function clearRelayQuota(name){
  if(!confirm('确认清除「'+name+'」的额度查询账号？\n\n只删凭据与缓存，不影响站点和 key；清除后不再显示额度、也不做额度避让。'))return;
  post('/relay/quota/credential/clear',{name:name}).then(r=>{
    if(!r.ok){toast(r.err||'清除失败',true);return;}
    closeDlg();toast('额度账号已清除');loadRelay();
  }).catch(e=>toast(e.message,true));
}
function relayMapText(ep){
  return Object.keys((ep&&ep.model_map)||{}).map(k=>k+'='+ep.model_map[k]).join(', ');
}
function openRelayEndpoint(ei){
  const ep=(ei===undefined||ei===null)?null:((relayData&&relayData.endpoints||[])[ei]||null);
  relayEditingEndpoint=ep?ei:null;
  const title=ep?('编辑中转站站点 · '+ep.name):'添加中转站站点';
  const btnText=ep?'保存修改':'添加站点';
  openDlg(title,
    '<div class="hint" style="margin:0 0 10px">填写 OpenAI 兼容中转站的 Base URL。含不含 <code>/v1</code> 均可，网关会自动归一（不会拼出 <code>/v1/v1</code>），例如 <code>https://api.example.com/v1</code>。站点内可继续添加多把 key。</div>'
    +'<div class="row" style="margin-bottom:8px"><label style="width:80px">名称</label><input id="rl-ep-name" class="grow" placeholder="relay-A" value="'+esc(ep?ep.name:'')+'"></div>'
    +'<div class="row" style="margin-bottom:8px"><label style="width:80px">Base URL</label><input id="rl-ep-url" class="grow" placeholder="https://api.example.com/v1" value="'+esc(ep?ep.base_url:'')+'"></div>'
    +'<div class="row" style="margin-bottom:8px"><label style="width:80px">模型映射</label><input id="rl-ep-map" class="grow" placeholder="别名=上游名, 别名2=上游名2" value="'+esc(relayMapText(ep))+'"></div>'
    +'<div class="hint">模型映射可留空（别名同名直传）。格式：<code>deepseek-v4-flash=deepseek-chat</code>，多个用逗号分隔。上游模型名与网关别名不一致时才填。改名会保留该站点全部 key 与统计。</div>',
    '<button class="ghost" onclick="closeDlg()">取消</button><button onclick="submitRelayEndpoint(this)">'+btnText+'</button>');
}
async function submitRelayEndpoint(btn){
  const name=document.getElementById('rl-ep-name').value.trim();
  const base_url=document.getElementById('rl-ep-url').value.trim();
  const mapRaw=document.getElementById('rl-ep-map').value.trim();
  const model_map={};
  if(mapRaw){mapRaw.split(',').forEach(p=>{const i=p.indexOf('=');if(i>0){model_map[p.slice(0,i).trim()]=p.slice(i+1).trim();}});}
  const editing=relayEditingEndpoint;
  const oldName=editing===null?'':((relayData&&relayData.endpoints||[])[editing]||{}).name;
  const path=editing===null?'/relay/endpoint/add':'/relay/endpoint/update';
  const payload=editing===null?{name,base_url,model_map}:{name:oldName,new_name:name,base_url,model_map};
  btn.disabled=true;
  try{
    const r=await post(path,payload);
    if(!r.ok)throw new Error(r.err||(editing===null?'添加失败':'保存失败'));
    closeDlg();relayEditingEndpoint=null;toast(editing===null?'站点已添加':'站点已更新');loadRelay();
  }catch(e){toast(e.message,true);btn.disabled=false;}
}
function removeRelayEndpoint(ei){
  const ep=(relayData&&relayData.endpoints||[])[ei];if(!ep)return;
  if(!confirm('确认删除站点「'+ep.name+'」及其全部 key？此操作不可撤销。'))return;
  post('/relay/endpoint/remove',{name:ep.name}).then(r=>{
    if(!r.ok){toast(r.err||'删除失败',true);return;}
    toast('站点已删除');loadRelay();
  }).catch(e=>toast(e.message,true));
}
function openRelayKey(ei){
  const ep=(relayData&&relayData.endpoints||[])[ei];if(!ep)return;
  openDlg('添加 key · '+ep.name,
    '<div class="row" style="margin-bottom:8px"><label style="width:80px">API Key</label><input id="rl-key" class="grow" placeholder="sk-..."></div>'
    +'<div class="row" style="margin-bottom:8px"><label style="width:80px">名称</label><input id="rl-key-name" class="grow" placeholder="可选备注"></div>'
    +'<div class="row" style="margin-bottom:8px"><label style="width:80px">优先级</label><input id="rl-key-prio" class="grow" type="number" value="0" style="width:100px"></div>'
    +'<div class="hint">key 明文只写入 <code>relay.json</code>（0600），面板始终脱敏展示。轮换按 key 列表顺序进行。</div>',
    '<button class="ghost" onclick="closeDlg()">取消</button><button onclick="submitRelayKey(\''+esc(ep.name)+'\',this)">添加 key</button>');
}
async function submitRelayKey(endpoint,btn){
  const key=document.getElementById('rl-key').value.trim();
  const name=document.getElementById('rl-key-name').value.trim();
  const priority=parseInt(document.getElementById('rl-key-prio').value||'0',10)||0;
  btn.disabled=true;
  try{
    const r=await post('/relay/key/add',{endpoint,key,name,priority});
    if(!r.ok)throw new Error(r.err||'添加失败');
    closeDlg();toast('key 已添加');loadRelay();
  }catch(e){toast(e.message,true);btn.disabled=false;}
}
// ---------- 改单3（W4 重映射）：key 编辑 —— 独立弹窗 + replaces_fingerprint 原子重建 ----------
// 铁则：严禁复用 add 弹窗做修改（openRelayKey 恒为纯添加）；手工「删+增」保留为并行合法路径，不删不改。
// 后端 v1.3.1（relay_api.key_add 修改路径）语义：key 留空 = 沿用旧明文（指纹不变）；
// name 恒发（显式 "" = 清空）；priority 留空 = 不带该键（沿用旧值，发 0 = 显式覆盖 = 洗优先级）。
// 新建路径（submitRelayKey）维持恒带缺省 0 不动。
function openRelayKeyEdit(ei,ki){
  const ep=(relayData&&relayData.endpoints||[])[ei];if(!ep)return;
  const k=(ep.keys||[])[ki];if(!k)return;
  openDlg('编辑 key · '+ep.name,
    '<div class="hint" style="margin:0 0 10px">保存走原子重建（替换指纹 '+esc(k.fingerprint)+'）：'
    +'失败保留原 key 可重试。API Key 留空＝沿用原 key（指纹不变）；名称留空＝清空名称；'
    +'优先级留空＝保持原值（填 0 = 显式取消排序）。</div>'
    +'<div class="row" style="margin-bottom:8px"><label style="width:80px">API Key</label><input id="rl-ekey" class="grow" placeholder="sk-...（留空沿用原 key）"></div>'
    +'<div class="row" style="margin-bottom:8px"><label style="width:80px">名称</label><input id="rl-ekey-name" class="grow" placeholder="可选备注" value="'+esc(k.name||'')+'"></div>'
    +'<div class="row" style="margin-bottom:8px"><label style="width:80px">优先级</label><input id="rl-ekey-prio" class="grow" type="number" min="0" value="'+(Number(k.priority)||0)+'" style="width:100px"></div>'
    +'<div class="hint">key 明文只写入 <code>relay.json</code>（0600），面板始终脱敏展示。</div>',
    '<button class="ghost" onclick="closeDlg()">取消</button><button onclick="submitRelayKeyEdit(\''+esc(ep.name)+'\',\''+esc(k.fingerprint)+'\',this)">保存修改</button>');
}
async function submitRelayKeyEdit(endpoint,fp,btn){
  const key=document.getElementById('rl-ekey').value.trim();
  const name=document.getElementById('rl-ekey-name').value.trim();
  const prioRaw=document.getElementById('rl-ekey-prio').value.trim();
  const body={endpoint:endpoint,replaces_fingerprint:fp,name:name};
  if(key)body.key=key;                 // 空 = 省略 → 沿用旧明文（指纹不变）
  if(prioRaw!==''){                    // 留空 = 不带该键（发 0 = 显式覆盖 = 洗优先级）
    if(!/^\d+$/.test(prioRaw)){toast('优先级必须是 0 或正整数',true);return;}
    body.priority=parseInt(prioRaw,10);
  }
  btn.disabled=true;
  try{
    const r=await post('/relay/key/add',body);   // 修改路径 = key/add 带 replaces_fingerprint（v1.3.1）
    if(!r.ok)throw new Error(r.err||'保存失败');
    closeDlg();toast('key 已更新（原子重建）');loadRelay();
  }catch(e){toast(e.message,true);btn.disabled=false;}  // 失败保留原 key：弹窗留开可重试
}
function toggleRelayKey(fp,disabled,btn){
  // 按钮 onclick 传 number 1/0（1=停用），兼容历史字符串 '1' 与 true。
  // 必须用数值归一后再发请求：number 1 既 !== '1' 也 !== true，旧判断会误发「启用」。
  const want = Number(disabled) === 1 || disabled === true;
  post('/relay/key/toggle',{fingerprint:fp,disabled:want}).then(r=>{
    if(!r.ok){toast(r.err||'操作失败',true);return;}
    toast(want?'已停用':'已启用');loadRelay();
  }).catch(e=>toast(e.message,true));
}
function removeRelayKey(fp,btn){
  if(!confirm('确认删除这把 key？'))return;
  post('/relay/key/remove',{fingerprint:fp}).then(r=>{
    if(!r.ok){toast(r.err||'删除失败',true);return;}
    toast('key 已删除');loadRelay();
  }).catch(e=>toast(e.message,true));
}
async function testRelayKey(fp,btn){
  const old=btn.textContent;btn.textContent='测试中…';btn.disabled=true;
  try{
    const r=await post('/relay/key/test',{fingerprint:fp,model:'deepseek-v4-flash'});
    // P0（改单4）：key/test 的 HTTP 恒 200、r.ok 是信封恒真 —— 判定只认 data.upstream_status，
    // 用 r.ok 判定会把上游失败报成「测试通过」（静默错报，绝不允许）。
    const up=Number(r.upstream_status||0);
    const pass=up>=200&&up<300;
    toast(pass?('测试通过（上游 HTTP '+up+'）'):('测试失败（上游 HTTP '+(up||'—')+'）：'+(r.message||'')),!pass);
    loadRelay();
  }catch(e){toast(e.message,true);}
  finally{btn.textContent=old;btn.disabled=false;}
}

// acctSt 账号行状态徽章（修单#59 五态映射）：healthy→健康 / cooling→冷却中 /
// failed→凭证失效(token_expired)·余额不足(negative_balance)·已停用(disabled)·失效(其它) /
// unknown→未知（无健康探测字段≠失效，title 说明）。relay 行无信封 status，走旧三态兜底。
function acctSt(r){
  if(!r.status)return (r.disabled?badge('已停用','bad'):(r.cooling?badge('冷却中','warn'):badge('健康','ok')));
  if(r.status==='healthy')return badge('健康','ok');
  if(r.status==='cooling')return badge('冷却中','warn');
  if(r.status==='failed'){
    if(r.statusReason==='token_expired')return badge('凭证失效','bad');
    if(r.statusReason==='negative_balance')return badge('余额不足','bad');
    if(r.statusReason==='disabled')return badge('已停用','bad');
    return badge('失效','bad');
  }
  return '<span title="该平台无健康探测字段，不代表失效">'+badge('未知','warn')+'</span>';
}

// 账号页：合并原「账号管理」+「号池」两页为一张表——同一账号一行，管理与运行不再分两处。
// 数据源（修单#59 读侧接线）：/accounts §1.3.1 pools[].rows 五池统一行信封（元数据/状态/额度/
//        计数真值）+ /relay/status（中转站 key 明细）；WorkBuddy 暂无读面（M4 排期），不在表内。
async function loadAccounts(){
  try{
    const [d,rl]=await Promise.all([
      api('/accounts'),
      // 中转站 key 也是"账号"：只读展示，管理仍在中转站页。
      api('/relay/status').catch(()=>({})),
    ]);
    // 选号模式（优先级/加权随机）在这里初始化：概览那列账号级操作删除后，
    // 开关只在账号页标题栏，需要一个刷新时同步真实状态的入口。
    window.__selMode=window.__selMode||'weighted';
    updateModeBtn();

    const rows=[];
    // 五池行源＝§1.3.1 pools[].rows 统一行信封（修单#59）；WorkBuddy 池暂无读面（M4 排期），
    // 不造行。缺字段显「—」不印假零；relay 行仍走下方 /relay/status 块（一字不动）。
    const plMap={};((d.pools)||[]).forEach(p=>{plMap[p.pool]=p;});
    // envRow 行信封→表行（行形状骨架不变）：label 取信封；masked_credential/status_reason/
    // last_err 入 tip；quota→积分列（credits_expiring>0 附「临期 X」）；cool_until→冷却秒差；
    // success_count/err_total 计数缺省 null，渲染显「—」不印假零。
    const envRow=(name,row,i)=>{
      const rsText={disabled:'已停用',token_expired:'凭证过期',negative_balance:'余额为负'}[row.status_reason];
      const tipParts=[row.masked_credential||''];
      if(rsText)tipParts.push(rsText);
      if(row.last_err)tipParts.push(String(row.last_err));
      const q=row.quota;
      let credit=(q&&q.value!=null)
        ? esc(Number(q.value).toLocaleString())+' <span class="small muted">'+esc(q.unit||'')+'</span>'
        : '<span class="small muted" title="暂无额度读数">—</span>';
      if(Number(row.credits_expiring)>0){
        // 只看数字会误读成「两个积分值」，必须带「临期」二字（含在总额内的子集）。
        credit+='<span class="small muted" style="margin-left:6px" title="总额中的 '+esc(row.credits_expiring)+' 分即将到期，用完优先消耗">临期 '+esc(Number(row.credits_expiring).toLocaleString())+'</span>';
      }
      const coolMs=row.cool_until?(new Date(row.cool_until)-Date.now()):0;
      return {provider:name,id:row.id,label:row.label||'—',
        tip:tipParts.filter(Boolean).join(' · '),
        // 顺序号＝池内轮询序（池档当前序）；写口在 M4 排期，固定不可拖拽。
        priority:i+1,disabled:row.enabled===false,cooling:row.status==='cooling',
        credit:credit,cool:coolMs>0?Math.ceil(coolMs/1000):0,cf:null,
        run:{requests:null,ok:row.success_count,fail:row.err_total,last_at:row.updated_at},
        status:row.status,statusReason:row.status_reason};
    };
    (((plMap.doubao||{}).rows)||[]).forEach((row,i)=>{rows.push(envRow('doubao',row,i));});
    (((plMap.loomy||{}).rows)||[]).forEach((row,i)=>{rows.push(envRow('loomy',row,i));});
    (((plMap.codearts||{}).rows)||[]).forEach((row,i)=>{rows.push(envRow('codearts',row,i));});
    (((plMap.trae||{}).rows)||[]).forEach((row,i)=>{rows.push(envRow('trae',row,i));});
    // 中转站 key：每把 key 一行，站点名 + 脱敏 key；额度由中转站自管，
    // 网关侧没有请求统计，成功/失败取 relay.json 里的 key 计数。
    ((rl.endpoints)||[]).forEach(ep=>{
      ((ep.keys)||[]).forEach(k=>{
        rows.push({provider:'relay',id:k.fingerprint,
          label:(ep.name||'—')+' / '+(k.label||k.masked||'—'),
          tip:'站点 '+(ep.name||'')+' · '+(ep.base_url||'')+' · 指纹 '+(k.fingerprint||''),
          // 改单5：k.disabled/k.cooling → state 三态（与中转站页同映射，对账表 §2.2-⑰）。
          priority:Number(k.priority)||0,
          disabled:(k.state==='disabled')||k.enabled===false, cooling:k.state==='cooling',
          credit:'<span class="small muted" title="额度由中转站自管">—</span>',
          cool:Number(k.cool_remaining_sec)||0, cf:Number(k.consec_fails)||0,
          run:{requests:0,ok:Number(k.success_count)||0,fail:Number(k.err_total)||0,last_at:k.last_used},
          relay:true});
      });
    });

    document.getElementById('acc-all').innerHTML=
      '<tr><th>拖拽</th><th>Provider</th><th>账号</th><th class="tbl-num">优先级</th><th class="tbl-num">积分</th>'+
      '<th>状态</th><th class="tbl-num">冷却</th><th class="tbl-num">在途</th><th class="tbl-num">请求</th>'+
      '<th class="tbl-num">成功</th><th class="tbl-num">失败</th><th class="tbl-num">连续失败</th>'+
      '<th class="tbl-num">平均耗时</th><th>最近活动</th><th>操作</th></tr>'+
      (rows.length?rows.map(r=>{
        const isRelay=r.provider==='relay';
        const st=acctSt(r);
        const qattr=r.provider==='doubao'?' data-qprov="doubao" data-qacc="'+esc(r.id||'')+'"':'';
        // 只读收敛（用户 2026-12-01 例外单）：账号行拖拽排序停用（落库 /accounts/order 无后端）；
        // 行内写按钮（启停 toggleAcc / 导入 importCodeArts / 签到 / 删除）全部不渲染——写口均不在
        // 后端 27 条路由内，放出=必 404 toast（「不能用就不进首版」）；保留 relay 的中转站导航。
        const trOpen='<tr>';
        const dragCell='<td class="small muted">—</td>';
        const ops=isRelay
          ? '<button class="ghost" onclick="goView(\'relay\')" title="站点与 key 在中转站页管理">中转站</button>'
          : '';
        const lastCell=esc(fmtTime(r.run.last_at));
        const numCell=v=>'<td class="tbl-num">'+v+'</td>';
        return trOpen+
          dragCell+
          '<td>'+tag(r.provider)+'</td>'+
          '<td class="mono" title="'+esc(r.tip||'')+'">'+esc(r.label)+'</td>'+
          '<td class="tbl-num"'+(isRelay?'':' title="池内轮询序"')+'>'+prioBadge(r.priority)+'</td>'+
          '<td class="tbl-num"'+qattr+'>'+r.credit+'</td>'+
          '<td>'+st+'</td>'+
          '<td class="tbl-num">'+(r.cool?esc(r.cool)+'s':'—')+'</td>'+
          numCell(isRelay?'—':'<span title="无每账号运行统计（M3）">—</span>')+
          numCell(isRelay?'—':'<span title="无每账号运行统计（M3）">—</span>')+
          numCell(r.run.ok==null?'—':esc(r.run.ok))+
          numCell(r.run.fail==null?'—':esc(r.run.fail))+
          '<td class="tbl-num">'+(r.cf==null?'<span title="暂无该统计">—</span>':(r.cf?esc(r.cf):'—'))+'</td>'+
          '<td class="tbl-num">'+(r.run.requests?esc(fmtDur(r.run.avg_ms)):'—')+'</td>'+
          '<td class="small muted">'+lastCell+'</td>'+
          '<td>'+ops+'</td>'+
          '</tr>';
      }).join(''):emptyRow(15,'无账号'));
  }catch(e){toast(e.message,true);}
}

// importDoubaoLocal 从本机豆包客户端读登录态入池（需先完全退出客户端）。
// Windows 会独占 Cookies 文件，未退出时后端返回明确提示，这里不静默重试。
async function importDoubaoLocal(btn){
  if(btn)btn.disabled=true;
  try{
    const r=await post('/accounts/db/import-local',{});
    const list=r.imported||[];
    let msg='已导入 '+list.length+' 个豆包账号：'+list.map(x=>x.name+'('+x.profile+')').join('、');
    if(r.skipped&&r.skipped.length)msg+='；跳过：'+r.skipped.join('；');
    toast(msg,list.length===0);
    loadAccounts();
  }catch(e){toast(e.message,true);}finally{if(btn)btn.disabled=false;}
}
// importLoomyLocal 从专用 Edge profile 读 loomy_web_session。
// 前置：先运行 tools\loomy-login.ps1 登录并关闭窗口（Windows 会锁 Cookies 文件）。
async function importLoomyLocal(btn){
  if(btn)btn.disabled=true;
  try{
    const r=await post('/loomy/import-local',{});
    toast('已导入 Loomy 账号：'+(r.added?'新增':'更新')+'（cookie '+r.cookie_len+' 字节）');
  }catch(e){
    toast(e.message,true);
  }finally{if(btn)btn.disabled=false;}
}

// removeLoomyAcc 彻底删除 Loomy 账号（连 accounts.json 记录一起）。
async function removeLoomyAcc(name,btn){
  if(!confirm('确认删除 Loomy 账号「'+name+'」？\n\n会从 loomy/accounts.json 移除；需要恢复时重新走一次登录 + 导入。'))return;
  if(btn)btn.disabled=true;
  try{
    const r=await post('/loomy/remove',{name:name});
    toast('已删除：'+r.removed+'（剩余 '+r.total+' 个）');
    loadAccounts();
  }catch(e){toast(e.message,true);}finally{if(btn)btn.disabled=false;}
}

// removeWBAcc 彻底删除 WorkBuddy 账号：删 auths/workbuddy-<uid>.json + 从池中剔除。
// 凭证会先备份到 auths/.trash/，误删可从那里取回后重新导入，不必重走 OAuth。
async function removeWBAcc(uid,btn){
  if(!confirm('确认彻底删除 WorkBuddy 账号「'+uid+'」？\n\n会删除 auths 下的凭证并从号池剔除，重启后不会回来。\n凭证会先备份到 auths/.trash/，需要恢复时从备份重新导入即可。\n\n只想去掉不删：请用「停用」。'))return;
  if(btn)btn.disabled=true;
  try{
    const r=await post('/workbuddy/remove',{uid:uid});
    toast('已删除：'+r.removed+'（剩余 '+r.total+' 个，备份在 auths/.trash/）');
    loadAccounts();
  }catch(e){toast(e.message,true);}finally{if(btn)btn.disabled=false;}
}

// removeDoubaoAcc 彻底删除豆包账号（连 accounts.json 记录一起），用于清理重复号。
async function removeDoubaoAcc(name,btn){
  if(!confirm('确认彻底删除豆包账号「'+name+'」？\n\n会同时从 accounts.json 移除，重启后不会回来；仅停用请用「停用」。'))return;
  if(btn)btn.disabled=true;
  try{
    await post('/accounts/db/remove',{name:name});
    toast('已删除：'+name);loadAccounts();
  }catch(e){toast(e.message,true);}finally{if(btn)btn.disabled=false;}
}

/* ---------- 账号页：按 provider 分组的下拉菜单 ---------- */
function toggleDD(id){
  document.querySelectorAll('.dd.open').forEach(d=>{if(d.id!==id)d.classList.remove('open');});
  const el=document.getElementById(id);
  if(el)el.classList.toggle('open');
}
function closeDD(){
  document.querySelectorAll('.dd.open').forEach(d=>d.classList.remove('open'));
}
// 点空白处关闭；菜单项自己调 closeDD。
document.addEventListener('click',e=>{
  if(!e.target.closest('.dd'))closeDD();
});

/* ---------- 选号模式切换（账号页标题栏） ---------- */
async function cycleMode(btn){
  const cur=window.__selMode||'weighted';
  const next=cur==='priority'?'weighted':'priority';
  if(btn)btn.disabled=true;
  try{
    const r=await post('/pool/mode',{mode:next});
    window.__selMode=(r&&r.mode)||next;
    updateModeBtn();
    toast('选号模式：'+(window.__selMode==='priority'?'优先级（严格按顺序）':'加权随机')+'（本次运行生效，重启回配置默认）');
    loadAccounts();
  }catch(e){toast(e.message,true);}finally{if(btn)btn.disabled=false;}
}
function updateModeBtn(){
  const b=document.getElementById('acc-mode-btn');
  if(!b)return;
  const m=window.__selMode||'weighted';
  b.textContent='选号：'+(m==='priority'?'优先级':'加权随机');
}

/* ---------- Trae 账号操作（代理到 Trae2api） ---------- */
// importTraeLocal 从本机已登录的 Trae 客户端读取凭证并写入账号池。
// 不跳外部控制台：Go 侧解密 storage.json，再 POST 给 Trae2api 的 /api/web-auth。
async function importTraeLocal(btn){
  if(btn)btn.disabled=true;
  try{
    const r=await post('/trae/import-local',{});
    if(r&&r.success===false){toast('导入未成功：'+(r.error||'请检查本机 Trae 是否已登录'),true);return;}
    toast('已导入本机 Trae 账号'+(r&&r.edition?('（'+r.edition+'）'):''));
    loadAccounts();
  }catch(e){toast(e.message,true);}finally{if(btn)btn.disabled=false;}
}
// openTraeToken 手动粘贴 Cloud-IDE-JWT 的兜底入口（本机未登录时用）。
function openTraeToken(){
  openDlg('添加 Trae 账号',
    '<div class="hint" style="margin:0 0 10px">优先用「导入本机 Trae」自动读取；本机未登录时再粘贴网页版 Cloud-IDE-JWT。</div>'+
    '<label class="small muted">Cloud-IDE-JWT</label>'+
    '<textarea id="trae-token" placeholder="eyJhbGciOi..."></textarea>'+
    '<label class="small muted" style="display:block;margin-top:10px">备注（可选）</label>'+
    '<input id="trae-label" placeholder="例如 main">',
    '<button class="ghost" onclick="closeDlg()">取消</button><button onclick="submitTraeToken(this)">添加</button>');
}
async function submitTraeToken(btn){
  const token=(document.getElementById('trae-token').value||'').trim();
  if(!token){toast('请粘贴 token',true);return;}
  if(btn)btn.disabled=true;
  try{
    const r=await post('/trae/accounts/add',{token:token,label:(document.getElementById('trae-label').value||'').trim()});
    if(r&&r.success===false){toast('添加失败：'+(r.error||''),true);return;}
    toast('Trae 账号已添加');closeDlg();loadAccounts();
  }catch(e){toast(e.message,true);}finally{if(btn)btn.disabled=false;}
}
async function toggleTraeAcc(id,enabled,btn){
  if(btn)btn.disabled=true;
  try{
    await post('/trae/accounts/model-enabled',{account_id:id,enabled:!enabled});
    toast(!enabled?'已启用该 Trae 账号的模型请求':'已停用该 Trae 账号的模型请求');
    loadAccounts();
  }catch(e){toast(e.message,true);}finally{if(btn)btn.disabled=false;}
}
// codeArtsWebLogin 走网关自己的授权码流程（PKCE + DPoP），不依赖 IDE。
// 登录完成后浏览器会回调网关的 /oauth/callback，账号自动落盘。
async function codeArtsWebLogin(){
  try{
    const r=await api('/codearts/login');
    if(!r||!r.url){ toast('获取登录链接失败',true); return; }
    window.open(r.url,'_blank');
    toast('已打开华为登录页；登录完成后会自动回到网关（5 分钟内有效）');
  }catch(e){ toast(e.message,true); }
}

// doubaoImportClient 从正在运行的豆包客户端读 Cookie（含 msToken）。
// 这是最傻瓜的路径：用户只需在客户端登录，不用复制、不用开浏览器。
async function doubaoImportClient(){
  try{
    const r=await post('/doubao/import-client',{});
    if(r&&r.ok){
      toast('已从客户端导入（含 msToken，'+r.fields+' 个字段）');
      loadAccounts();
    }else{
      toast((r&&(r.message||r.err))||'导入失败',true);
    }
  }catch(e){ toast(e.message,true); }
}

// doubaoImportProfile 只读已登录的独立 profile（不打开浏览器）。
// 用于「Web 登录的窗口没及时关闭 / 轮询超时」时补一次读取。
async function doubaoImportProfile(){
  try{
    const r=await post('/doubao/import-profile',{});
    if(r&&r.ok){
      toast('已导入（cookie '+r.cookie_len+' 字节，含 msToken）');
      loadAccounts();
    }else{
      toast((r&&(r.message||r.err))||'导入失败',true);
    }
  }catch(e){ toast(e.message,true); }
}

// doubaoWebLogin 打开独立 Edge 登录豆包，网关读取含 msToken 的 Cookie。
// msToken 是页面 JS 生成的反爬 token，不走浏览器根本拿不到。
async function doubaoWebLogin(){
  try{
    const r=await post('/doubao/login',{});
    if(!r||!r.ok){ toast((r&&(r.message||r.err))||'打开登录窗口失败',true); return; }
    toast(r.hint||'登录窗口已打开');
    let n=0;
    const timer=setInterval(async()=>{
      n++;
      try{
        const s=await api('/accounts');
        if(s&&((s.doubao&&s.doubao.accounts)||[]).length>0){ clearInterval(timer); loadAccounts(); toast('豆包账号已更新'); }
      }catch(e){}
      if(n>120) clearInterval(timer);
    },3000);
  }catch(e){ toast(e.message,true); }
}

// traeWebLogin 打开 trae2api 自带的登录页（账号与 OAuth 都归它）。
async function traeWebLogin(){
  try{
    const r=await api('/trae/login-url');
    if(!r||!r.url){ toast('获取登录地址失败',true); return; }
    window.open(r.url,'_blank');
    toast(r.hint||'登录页已打开；登录后回面板刷新');
  }catch(e){ toast(e.message,true); }
}

// checkinCodeArts 立即执行一次 CodeArts 签到（后端与 scheduler 同源）。
async function checkinCodeArts(btn){
  if(btn)btn.disabled=true;
  try{
    const r=await post('/codearts/checkin',{});
    if(r&&r.ok){
      // 守卫拦截的重复请求 kind=already-claimed：不能误报「签到成功 +N 积分」。
      if(r.kind==='already-claimed')toast('今天已签到，未重复请求上游'+(r.message?('（'+r.message+'）'):''));
      else toast('签到成功'+(r.credit?('：+' + r.credit + ' 积分'):'')+(r.message?('（'+r.message+'）'):''));
      loadAccounts();
    }else{
      toast((r&&(r.message||r.err))||'签到失败',true);
    }
  }catch(e){ toast(e.message,true); }
  finally{ if(btn)btn.disabled=false; }
}

// loomyWebLogin 打开独立 Edge 登录窗口，网关后台轮询 profile 的 cookie，
// 读到就自动落盘——用户只需要「登录 + 关窗口」，不用再回来点导入。
async function loomyWebLogin(){
  try{
    const r=await post('/loomy/login',{});
    if(!r||!r.ok){ toast((r&&(r.message||r.err))||'打开登录窗口失败',true); return; }
    toast(r.hint||'登录窗口已打开');
    let n=0;
    const timer=setInterval(async()=>{
      n++;
      try{
        const s=await api('/loomy/accounts');
        if(s&&(s.total||0)>0){ clearInterval(timer); loadAccounts(); toast('Loomy 账号已导入'); }
      }catch(e){}
      if(n>100){ clearInterval(timer); }
    },3000);
  }catch(e){ toast(e.message,true); }
}

// importCodeArts 从本机 IDE 重读 CodeArts 凭据。
// 后端会拒绝「比当前更旧」的凭据，避免接管模式下把能用的换成一具尸体。
async function importCodeArts(btn){
  if(!confirm('从本机码道 IDE 重新读取 CodeArts 凭据？\n\n接管模式下 IDE 那份可能已失效，网关会拒绝更旧的凭据。'))return;
  if(btn)btn.disabled=true;
  try{
    const r=await post('/codearts/import',{});
    if(r&&r.ok){ toast('导入成功：'+(r.name||'')+'（STS 至 '+(r.expires_at||'?')+'）'); loadAccounts(); }
    else{ toast((r&&(r.err||r.message))||'导入失败',true); }
  }catch(e){ toast(e.message,true); }
  finally{ if(btn)btn.disabled=false; }
}

async function checkinTrae(id,btn){
  if(btn)btn.disabled=true;
  try{
    const r=await post('/trae/checkin/'+encodeURIComponent(id),{});
    const bad=(r&&r.success===false);
    toast(bad?('Trae 签到未成功：'+(r.error||'请查看 Trae 控制台')):'Trae 签到完成',bad);
    loadAccounts();
  }catch(e){toast(e.message,true);}finally{if(btn)btn.disabled=false;}
}
async function removeTraeAcc(id,btn){
  if(!confirm('确认从 Trae 账号池删除该账号？\n\n账号：'+id+'\n删除后需在 Trae2api 控制台重新登录才能恢复，已产生的用量记录不受影响。'))return;
  if(btn)btn.disabled=true;
  try{
    await post('/trae/accounts/remove',{account_id:id});
    toast('已删除该 Trae 账号');loadAccounts();
  }catch(e){toast(e.message,true);}finally{if(btn)btn.disabled=false;}
}

/* ---------- Provider 与路由：行拖拽调整优先序 ---------- */
let provDragSrc=null;
function onProvDragStart(e){provDragSrc=e.currentTarget;e.currentTarget.classList.add('dragging');if(e.dataTransfer)e.dataTransfer.effectAllowed='move';}
function onProvDragOver(e){e.preventDefault();if(e.currentTarget!==provDragSrc)e.currentTarget.classList.add('drag-over');}
function onProvDragLeave(e){e.currentTarget.classList.remove('drag-over');}
function onProvDragEnd(e){
  e.currentTarget.classList.remove('dragging');
  document.querySelectorAll('#ov-providers tr').forEach(tr=>tr.classList.remove('drag-over'));
}
async function onProvDrop(e){
  e.preventDefault();
  const target=e.currentTarget;
  target.classList.remove('drag-over');
  if(!provDragSrc||provDragSrc===target)return;
  const tbody=target.parentNode;
  const rows=Array.from(tbody.querySelectorAll('tr.prow'));
  const fromIdx=rows.indexOf(provDragSrc),toIdx=rows.indexOf(target);
  if(fromIdx<0||toIdx<0)return;
  if(fromIdx<toIdx)target.parentNode.insertBefore(provDragSrc,target.nextSibling);
  else target.parentNode.insertBefore(provDragSrc,target);
  const order=Array.from(tbody.querySelectorAll('tr.prow')).map(r=>r.dataset.provider);
  // v1.6 §1.9：{order:[…]} 全量覆盖生效序（幂等可重试），服务端补齐缺失 provider 排尾。
  // 空数组 400（拖到空是不合法态，UI 侧不产生）——理论不可达（拖拽必有行），防御一行守契约。
  if(!order.length)return;
  try{
    await post('/provider-order',{order:order});
    toast('Provider 优先序已更新');
    loadOverview();
  }catch(err){toast(err.message,true);loadOverview();}
}

let dragSrc=null;
function onDragStart(e){
  dragSrc=e.currentTarget;
  dragSrc.classList.add('dragging');
  e.dataTransfer.effectAllowed='move';
  try{e.dataTransfer.setData('text/plain',dragSrc.dataset.id);}catch(_){}
}
function onDragOver(e){
  e.preventDefault();
  e.dataTransfer.dropEffect='move';
  e.currentTarget.classList.add('drag-over');
}
function onDragLeave(e){e.currentTarget.classList.remove('drag-over');}
function onDragEnd(e){
  if(dragSrc)dragSrc.classList.remove('dragging');
  document.querySelectorAll('tr.drag-over').forEach(r=>r.classList.remove('drag-over'));
  dragSrc=null;
}
async function onDrop(e){
  e.preventDefault();
  const target=e.currentTarget;
  target.classList.remove('drag-over');
  if(!dragSrc||dragSrc===target)return;
  const provider=dragSrc.dataset.provider;
  if(target.dataset.provider!==provider){toast('只能在同一 Provider 内排序',true);return;}
  const body=target.closest('.panel').querySelector('table');
  const rows=Array.from(body.querySelectorAll('tr.drag-row'));
  const fromIdx=rows.indexOf(dragSrc),toIdx=rows.indexOf(target);
  if(fromIdx<0||toIdx<0)return;
  // DOM 中移动行
  if(fromIdx<toIdx)target.parentNode.insertBefore(dragSrc,target.nextSibling);
  else target.parentNode.insertBefore(dragSrc,target);
  // 合表后同一张表里有两个 Provider 的行，提交顺序必须只取当前 Provider 的，
  // 否则后端会以「names 未恰好包含全部账号一次」拒绝。
  const ids=Array.from(body.querySelectorAll('tr.drag-row'))
    .filter(r=>r.dataset.provider===provider)
    .map(r=>r.dataset.id);
  // 拖拽即时生效，不弹确认（用户 2026-11-21 要求）；失败自动回滚 UI。
  try{
    if(provider==='trae'){
      // Trae 的号池在它自己的进程里，顺序通过 Trae2api 的 /api/accounts/reorder 改写。
      await post('/trae/accounts/reorder',{order:ids});
    }else{
      await post('/accounts/order',{provider:provider,names:ids});
    }
    toast('优先级已更新');loadAccounts();
  }catch(err){toast(err.message,true);loadAccounts();}
}

async function toggleAcc(provider,name,btn){
  const want=btn.textContent.trim()==='停用';
  const msg='确认'+(want?'停用':'启用')+' '+provider+' 账号「'+name+'」？\n\n停用后该账号不再参与选号，不影响凭证文件。';
  if(!confirm(msg))return;
  try{await post('/accounts/'+provider+'/'+encodeURIComponent(name)+'/toggle',{disabled:want});
    toast('操作成功');loadAccounts();}catch(e){toast(e.message,true);}
}

// 账号标签口径与后端 logfmt.Label 一致：昵称(uid8)，无昵称用 uid8。
function acctLabel(uid,nick){
  const u=String(uid||''),n=String(nick||'').trim();
  if(n)return n+'('+u.slice(0,8)+')';
  return u.slice(0,8)||'-';
}

// refreshQuota 异步回填豆包额度，避免上游（commerce/quota）慢时拖住整页渲染。
// 口径：豆包返回 total/used/remaining（额度），与 WorkBuddy 的 credits 不同，
// hover 显示 total/used 明细并在单元格加 * 标记。
async function refreshQuota(){
  let d;
  try{ d=await api('/quota'); }catch(_){ setQuotaCells(null); return; }
  const q={};
  ((d&&d.accounts)||[]).forEach(a=>{q[a.name]=a;});
  setQuotaCells(q);
}
function setQuotaCells(q){
  document.querySelectorAll('[data-qprov="doubao"]').forEach(td=>{
    const acc=td.dataset.qacc||'';
    if(!q){ td.innerHTML='<span class="small muted">—</span>'; return; }
    const it=q[acc];
    if(!it){ td.innerHTML='<span class="small muted">—</span>'; return; }
    if(it.error){
      // 上游取不到时如实显示原因，不伪造数字；给个一眼可见的短标签，
      // 完整错误保留在 title（悬停可看）。登录过期是最常见的情形。
      const short=/710012001|登录已过期|expired/i.test(it.error)?'登录过期':'查询失败';
      td.innerHTML='<span class="small" style="color:var(--bad);font-weight:600" title="'+esc(it.error)+'">'+esc(short)+'</span>';
      return;
    }
    const rem=Number(it.remaining||0),tot=Number(it.total||0),used=Number(it.used||0);
    // 不在数字后加星号：口径差异放 title 与表头提示，数字本身要能直接读。
    const txt=String(Math.round(rem*10)/10);
    const tip='豆包额度：剩余 '+rem+' / 总量 '+tot+'（已用 '+used+'）\n与 WorkBuddy 积分口径不同，不可直接相加';
    td.innerHTML='<span title="'+esc(tip)+'">'+esc(txt)+'</span>';
  });
}

function keyRow(label,value,desc){
  return '<div class="field"><label>'+esc(label)+' <span class="hint" style="margin:0">· '+esc(desc)+'</span></label>'+
    '<div class="row" style="gap:8px;flex-wrap:nowrap">'+
    '<input id="kv-'+label+'" class="grow" readonly value="'+esc(value)+'" style="font-family:ui-monospace,monospace;font-size:12px">'+
    '<button class="ghost" onclick="copyKey(\''+label+'\',this)" style="flex:none">复制</button></div></div>';
}
// 接入页 = 凭证 + 别名表。两者是客户端接入的同一套信息（地址 / Key / 可填的 model），
// 合并后一屏闭环，不必在两页间取参数。
function loadAccess(){loadKeys();loadModels();}
async function loadKeys(){
  try{
    const d=await api('/keys');
    let html=keyRow('API 地址',d.api_url||'—','填到客户端的 Base URL')+
      keyRow('统一 Key',d.api_key||'—','所有请求共用这一把');
    if((d.models||[]).length){
      html+='<div class="hint" style="margin:0">可用模型别名：'+d.models.map(m=>'<span class="tag" style="margin-right:5px">'+esc(m)+'</span>').join('')+'</div>';
    }
    document.getElementById('key-box').innerHTML=html;
  }catch(e){toast(e.message,true);}
}
async function copyKey(label,btn){
  const el=document.getElementById('kv-'+label);if(!el)return;
  const val=el.value;let ok=false;
  try{await navigator.clipboard.writeText(val);ok=true;}catch(e){}
  if(!ok){el.select();try{ok=document.execCommand('copy');}catch(e){}}
  if(ok){const old=btn.textContent;btn.textContent='已复制';setTimeout(()=>btn.textContent=old,1500);}
  else toast('复制失败，请手动选中',true);
}

async function loadModels(){
  // 数据源：GET /models 面板别名表（契约 v1.5.1 §1.8 只读版：data{aliases,total}，
  // 行形 {alias,providers[],model,context_length,failover,auto_order}，providers 归一数组）。
  // v1.5 §1.7 定案后 /v1/models 兜底已移除：浏览器拿不到统一 Key（不回显铁律、
  // 两套鉴权互不串），别名表是唯一诚实来源；端点未落地时下拉留诚实空态，不猜、不硬编码。
  let d;
  try{
    d=await api('/models');
  }catch(e1){
    aliases=[];
    const sel=document.getElementById('test-model');
    if(sel)sel.innerHTML='<option value="">别名未加载（/models 端点在途）</option>';
    const ac=document.getElementById('alias-count');if(ac)ac.textContent='0';
    const mt=document.getElementById('model-table');
    if(mt)mt.innerHTML='<tr><th>#</th><th>别名</th><th>Provider</th><th>上游模型</th><th>上下文</th></tr>'
      +emptyRow(5,'别名未接通（/models 端点在途）');
    return;
  }
  try{
    aliases=d.aliases||[];
    { const ac=document.getElementById('alias-count'); if(ac) ac.textContent=aliases.length; }
    document.getElementById('model-table').innerHTML='<tr><th>#</th><th>别名</th><th>Provider</th><th>上游模型</th><th>上下文</th></tr>'+
      (aliases.length?aliases.map(a=>{
        const ps=(a.providers&&a.providers.length)?a.providers:(a.provider?[a.provider]:[]);
        const cells=ps.map(p=>tag(p)).join(' ')||'—';
        const mark=a.failover&&ps.length>1?' <span class="tag" style="background:rgba(63,185,80,.1);color:var(--accent)">自动切换</span>':'';
        return '<tr><td class="mono" style="color:var(--dim);text-align:center;width:36px">'+esc(a.auto_order||'—')+'</td><td class="mono">'+esc(a.alias)+mark+'</td><td>'+cells+'</td><td class="mono">'+esc(a.model)+'</td><td>'+esc(a.context_length||'—')+'</td></tr>';
      }).join(''):emptyRow(5,'无别名'));
    const sel=document.getElementById('test-model');
    sel.innerHTML=aliases.map(a=>{
      const ps=(a.providers&&a.providers.length)?a.providers:(a.provider?[a.provider]:[]);
      return '<option value="'+esc(a.alias)+'">'+esc(a.alias)+' · '+esc(ps.join('|'))+'</option>';
    }).join('');
  }catch(e){toast(e.message,true);}
}

let logState=null;
function renderLogRecent(){
  const act=logState||{recent:[]};
  const f=(document.getElementById('log-filter')||{}).value||'';
  const rows=(act.recent||[]).filter(e=>!f||e.provider===f);
  renderRecent(document.getElementById('log-recent'),rows,200);
}
// rowToRecent：/requests 行（契约 §4.2）→ renderRecent 读法。
// 行内 model = 上游真实模型名 → 映射进 model_name，模型格显示「别名 → 上游模型」。
function rowToRecent(it){return Object.assign({},it,{model_name:it.model});}
// 日志页只留「请求维度」：最近请求 + 按模型汇总 + 豆包用量。
// 账号维度统一在「号池」页，签到记录统一在「任务」页，避免同一批数据两处各画一张表。
async function loadLogs(){
  try{
    // 改单7：读端点已转正（GET /requests，契约 §4.2）——单源；summary.window/models 服务端聚合好。
    const d=await api('/requests?limit=200');
    logState={recent:(d.items||[]).map(rowToRecent)};
    const win=(d.summary||{}).window||{};
    document.getElementById('log-window').textContent='（窗口内 '+(win.count||0)+' 条，满 '+(win.capacity||0)+' 条后覆盖最旧）';
    renderLogRecent();

    const ms=(d.summary||{}).models||[];
    document.getElementById('log-models').innerHTML=
      '<tr><th>上游模型</th><th>Provider</th><th>客户端别名</th><th class="tbl-num">请求</th><th class="tbl-num">成功</th>'+
      '<th class="tbl-num">失败</th><th class="tbl-num">平均耗时</th><th class="tbl-num">Token</th><th>最近</th></tr>'+
      (ms.length?ms.map(m=>'<tr><td class="mono" style="color:var(--fg)">'+esc(m.model||'—')+'</td>'+
        '<td>'+tag(m.provider)+'</td><td class="small muted">'+esc(m.alias||'—')+'</td>'+
        '<td class="tbl-num">'+esc(m.requests)+'</td><td class="tbl-num">'+esc(m.ok)+'</td>'+
        '<td class="tbl-num">'+esc(m.fail)+'</td><td class="tbl-num">'+esc(fmtDur(m.avg_ms))+'</td>'+
        '<td class="tbl-num">'+esc(fmtTok(m.tokens))+'</td>'+
        '<td class="small muted">'+esc(fmtTime(m.last_at))+'</td></tr>').join('')
        :emptyRow(9,'窗口内暂无请求'));

    // 豆包用量：M3 预留 GET /api/panel/usage 在途（列形未定案）——留诚实空态，落地后接。
    document.getElementById('log-usage').innerHTML=
      '<tr><th>密钥</th><th class="tbl-num">累计请求</th><th class="tbl-num">今日请求</th>'+
      '<th class="tbl-num">今日 Token</th><th>最近</th></tr>'+
      emptyRow(5,'用量读端点（GET /api/panel/usage）契约在途，落地后自动接入');
  }catch(e){toast(e.message,true);}
}

// checkinHasWorkBuddy 判定落盘批次里是否真的有 workbuddy 账号结果。
// 纯 CodeArts 单签也写进 data/checkin.json，不能把它画成「workbuddy 全部账号」。
// 兼容历史数据：新记录带 provider 字段，旧记录只有 uid（codearts: 前缀可识别）。
function checkinHasWorkBuddy(results){
  const arr=results||[];
  if(!arr.length)return true;
  return arr.some(x=>{
    const pv=x&&x.provider;
    if(pv)return pv!=='codearts';
    return !String((x&&x.uid)||'').startsWith('codearts:');
  });
}

// 任务页：签到状态 + 签到历史 + WorkBuddy 专属任务。
// 原「豆包专属任务」整块只有签到一个动作，与签到块重复，已合并为同一组按钮。
async function loadTasks(){
  try{
    const [c,p,tr]=await Promise.all([
      api('/checkin'),api('/pool'),
      // Trae 只提供当前签到状态（上游不落历史），取不到不影响另两家展示。
      api('/trae/accounts').catch(()=>({})),
    ]);
    // 状态行：三家各报各的时点。
    const wbNext=(c.workbuddy||{}).next, dbS=c.doubao||{};
    const parts=[
      wbNext?'WB 下次 '+new Date(wbNext).toLocaleString():'WB 未配置自动签到',
      dbS.enabled?'豆包每日 '+(dbS.hour??9)+':00':'豆包未启用自动签到',
    ];
    const traeAccs=(tr.accounts)||[];
    if(traeAccs.length){
      const signed=traeAccs.filter(a=>a.checked_in).length;
      parts.push('Trae 今日已签 '+signed+'/'+traeAccs.length);
    }
    document.getElementById('checkin-next').textContent=parts.join(' · ');

    // 三家流水合并为一张表，按时间倒序。
    // 语义差异必须保留：WorkBuddy 是「每次批量执行一条」，豆包与 Trae 是「每账号每次一条」，
    // 所以 WB 行的「账号/批次」写「全部账号」，结果列给四个计数。
    const rows=[];
    (((p.workbuddy||{}).checkins)||[]).forEach(r=>{
      const st=r.started_at?new Date(r.started_at):null,en=r.finished_at?new Date(r.finished_at):null;
      const okAt=st&&!isNaN(st);
      const dur=(st&&en&&!isNaN(st)&&!isNaN(en))?fmtDur(en-st):'—';
      // 纯 codearts 批次不冒充 WB 批次；下方仍会为其中的 codearts 结果单独出一行。
      if(checkinHasWorkBuddy(r.results)){
        rows.push({at:okAt?st.getTime():0,provider:'workbuddy',target:'全部账号',
          result:'<span class="small">成功 '+esc(r.ok??0)+' · 已签 '+esc(r.already??0)+
                 ' · 失败 '+esc(r.fail??0)+' · 跳过 '+esc(r.skipped??0)+'</span>',
          detail:'—',dur:dur});
      }
      // 额外 provider（CodeArts）与 workbuddy 共用同一份落盘，但用户要看自己那一行，
      // 否则「签到成功」只能从聚合计数里猜。
      ((r.results)||[]).forEach(x=>{
        const uid=String(x.uid||'');
        if(!(uid==='codearts'||uid.startsWith('codearts:')))return;
        rows.push({at:okAt?st.getTime():0,provider:'codearts',
          target:x.nickname||uid.slice('codearts:'.length),
          result:ckBadge(x.status),
          detail:x.detail||(x.credits!=null?('剩余 '+x.credits+' 积分'):'—'),
          dur:'—'});
      });
    });
    let dres=((c.doubao_log||{}).records)||[];
    if(!dres.length)dres=(dbS.results)||[];
    dres.forEach(r=>{
      rows.push({at:Number(r.ts||0)*1000,provider:'doubao',target:r.name||'—',
        result:ckBadge(r.status),detail:ckDetail(r),dur:'—'});
    });
    // Trae 上游不保留签到历史，只能给「当前状态」：at=0 使其排在表尾，
    // 时间列由渲染层显示为「当前状态」而不是伪造一个时间。
    traeAccs.forEach(a=>{
      const cr=a.account_credits||{};
      const credits=(cr.remaining!=null)?Math.round(Number(cr.remaining)*10)/10
                                        :(a.credits!=null?a.credits:null);
      rows.push({at:0,provider:'trae',target:a.label||a.id||'—',
        result:a.checked_in?badge('今日已签','ok'):badge('今日未签','warn'),
        detail:credits!=null?('剩余 '+credits+' 积分'):'—',dur:'—'});
    });
    rows.sort((a,b)=>b.at-a.at);
    const top=rows.slice(0,30);
    document.getElementById('task-checkin').innerHTML=
      '<tr><th style="width:150px">时间</th><th style="width:110px">Provider</th><th>账号 / 批次</th>'+
      '<th style="width:240px">结果</th><th>明细</th><th class="tbl-num" style="width:80px">耗时</th></tr>'+
      (top.length?top.map(r=>'<tr>'+
        '<td class="small muted">'+esc(r.at?fmtTime(new Date(r.at).toISOString()):'当前状态')+'</td>'+
        '<td>'+tag(r.provider)+'</td>'+
        '<td class="mono">'+esc(r.target)+'</td>'+
        '<td>'+r.result+'</td>'+
        '<td class="small muted">'+esc(r.detail)+'</td>'+
        '<td class="tbl-num">'+esc(r.dur)+'</td></tr>').join(''):emptyRow(6,'暂无签到记录'));
  }catch(e){toast(e.message,true);}
}
// ckBadge 签到状态 → 徽标（豆包与 Trae 的 status 取值一致）。
function ckBadge(st){
  const m={ok:['成功','ok'],already:['已签','warn'],no_campaign:['无活动','warn'],
           precondition:['待解锁','warn'],confirming:['确认中','warn'],
           error:['失败','bad'],fail:['失败','bad'],skipped:['跳过','muted']};
  const v=m[st]||[st||'—','warn'];
  return badge(v[0],v[1]);
}
// ckDetail 奖励 / 说明 / 连续天数拼成一行明细。
function ckDetail(r){
  const bits=[];
  if(r.reward)bits.push(r.reward);
  if(r.message)bits.push(r.message);
  if(r.days)bits.push('连续 '+r.days+' 天');
  return bits.join(' · ')||'—';
}


async function askCheckin(){
  let wb=0,db=0,tr=0;
  try{
    const d=await api('/accounts');
    wb=(d.workbuddy||[]).length;
    db=((d.doubao||{}).accounts||[]).length;
    tr=((d.trae||{}).accounts||[]).length;
  }catch(e){}
  const target='WorkBuddy '+wb+' + 豆包 '+db+(tr?(' + Trae '+tr):'');
  if(!confirm('确认立即签到全部账号？\n\n目标：'+target+' 个账号。\n已签到的账号会幂等返回，单家失败不影响其它两家。'))return;
  try{
    const d=await post('/checkin');
    const parts=['WorkBuddy '+(d.workbuddy&&d.workbuddy.ok?'成功':'失败'),
                 '豆包 '+(d.doubao_ok?'成功':'不可用')];
    if(d.trae)parts.push('Trae '+(d.trae.ok?'成功':'失败'));
    const bad=!(d.workbuddy&&d.workbuddy.ok)||!d.doubao_ok||(d.trae&&!d.trae.ok);
    toast('签到已执行：'+parts.join(' / '),bad);
    loadTasks();
  }catch(e){toast(e.message,true);}
}

document.getElementById('task-buttons').innerHTML=TASKS.map(([k,n])=>
  '<button class="ghost" data-task="'+k+'" onclick="askTask(\''+k+'\',\''+n+'\')">'+n+'</button>').join('');
async function askTask(k,n){
  if(!confirm('确认立即执行任务「'+n+'」？\n\n该任务会对其管辖的所有账号发起上游请求。'))return;
  try{await post('/tasks/'+k+'/run');toast('任务已受理：'+n);}catch(e){toast(e.message,true);}
}
/* ---------- 测试台请求目标（契约 v1.5 §1.7：POST /api/panel/test 薄代理，会话态） ----------
   调用点收拢一处：路径只在 CHAT_TARGET.url。成功不经信封（OpenAI 形直出，SSE 帧原样）；
   失败信封错误形 d.error?.message（下方读法即咬合）；上游失败一律 502 upstream_error
  （不透传上游 401，不误触登录）。鉴权=面板会话（cookie 同源自带），无 Bearer——
   统一 Key 只在服务端（不回显铁律），浏览器拿不到，原「改道 /v1/chat/completions」方案作废。 */
const CHAT_TARGET={url:'/api/panel/test'};

function addMsg(role,text){
  const box=document.getElementById('chat');const d=document.createElement('div');
  d.className='msg'+(role==='user'?' user':'');d.textContent=text;box.appendChild(d);
  box.scrollTop=box.scrollHeight;return d;
}
function clearChat(){
  chatHistory=[];
  document.getElementById('chat').innerHTML='';
  document.getElementById('chat-hint').textContent='已清空会话，上一轮不再带入历史。';
  toast('会话已清空');
}
async function sendChat(){
  const input=document.getElementById('test-input');const text=input.value.trim();
  if(!text)return;
  const model=document.getElementById('test-model').value||aliases[0]?.alias;
  if(!model){toast('请先加载别名',true);return;}
  input.value='';addMsg('user',text);
  // 把本轮 user 消息加入历史；请求携带全部历史（同一会话多轮）。
  chatHistory.push({role:'user',content:text});
  const stream=document.getElementById('test-stream').checked;
  document.getElementById('btn-send').disabled=true;
  document.getElementById('btn-stop').style.display='';
  chatAbort=new AbortController();
  try{
    // 契约 v1.5 §1.7：POST /api/panel/test（target 集中在 CHAT_TARGET）。成功 OpenAI 形直出，
    // 失败信封错误形 d.error?.message（下方读法即咬合）；超时面服务端管，停止钮 AbortController 照旧。
    const r=await fetch(CHAT_TARGET.url,{method:'POST',signal:chatAbort.signal,
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({model:model,messages:chatHistory.slice(),stream:stream})});
    if(!r.ok){const d=await r.json().catch(()=>({}));throw new Error(d.error?.message||('HTTP '+r.status));}
    if(!stream){
      const d=await r.json();
      const content=d.choices?.[0]?.message?.content||JSON.stringify(d);
      addMsg('assistant',content);
      chatHistory.push({role:'assistant',content:content});
    }
    else{
      const box=document.getElementById('chat');const d=document.createElement('div');
      d.className='msg';box.appendChild(d);let buf='',fullContent='';
      const reader=r.body.getReader(),dec=new TextDecoder();
      while(true){
        const {value,done}=await reader.read();if(done)break;
        buf+=dec.decode(value,{stream:true});
        let i;
        while((i=buf.indexOf('\n\n'))>=0){
          const frame=buf.slice(0,i);buf=buf.slice(i+2);
          for(const line of frame.split('\n')){
            if(!line.startsWith('data: '))continue;
            const raw=line.slice(6).trim();if(raw==='[DONE]')continue;
            try{const j=JSON.parse(raw);const delta=j.choices?.[0]?.delta||{};
              if(delta.reasoning_content){
                let rEl=d.querySelector('.reasoning');
                if(!rEl){rEl=document.createElement('div');rEl.className='reasoning';d.appendChild(rEl);}
                rEl.textContent=(rEl.textContent||'')+delta.reasoning_content;
              }
              if(delta.content){
                fullContent+=delta.content;
                let bEl=d.querySelector('.body');
                if(!bEl){bEl=document.createElement('div');bEl.className='body';d.appendChild(bEl);}
                bEl.textContent=fullContent;
              }
              box.scrollTop=box.scrollHeight;
            }catch(_){}
          }
        }
      }
      if(fullContent)chatHistory.push({role:'assistant',content:fullContent});
    }
    document.getElementById('chat-hint').textContent='当前会话 '+chatHistory.length+' 条消息（含本轮），下一轮将带上历史。';
  }catch(e){
    // 失败/中止：回退本轮 user 消息，避免历史里留下无回复的孤立 user。
    if(chatHistory.length&&chatHistory[chatHistory.length-1].role==='user')chatHistory.pop();
    if(e.name!=='AbortError')toast(e.message,true);
  }
  finally{document.getElementById('btn-send').disabled=false;
    document.getElementById('btn-stop').style.display='none';chatAbort=null;}
}
function stopChat(){chatAbort?.abort();}


/* ---------- 新增账号弹窗交互 ---------- */
function openDlg(title,bodyHtml,footHtml){
  document.getElementById('dlg-title').textContent=title;
  document.getElementById('dlg-body').innerHTML=bodyHtml;
  document.getElementById('dlg-foot').innerHTML=footHtml;
  document.getElementById('acct-mask').classList.add('on');
}
function closeDlg(){document.getElementById('acct-mask').classList.remove('on');}

function openWBImport(){
  openDlg('WorkBuddy · JSON 导入',
    '<div class="note">支持单条或数组。字段可用 login 工具的扁平输出（access_token/refresh_token/uid/expires_at 等），或现成 auth 文件的嵌套结构（auth/account）。密钥仅在服务端处理，不回显。</div>'+
    '<div class="field"><label>凭证 JSON <span class="req">*</span></label>'+
    '<textarea id="wb-json" placeholder=\'{"access_token":"...","refresh_token":"...","uid":"...","realm":"cn"}\' style="min-height:160px"></textarea></div>',
    '<button class="ghost" onclick="closeDlg()">取消</button>'+
    '<button onclick="submitWBImport()">导入</button>');
}
async function submitWBImport(){
  const txt=(document.getElementById('wb-json').value||'').trim();
  if(!txt){toast('请粘贴凭证 JSON',true);return;}
  let data;try{data=JSON.parse(txt);}catch(e){toast('JSON 格式错误：'+e.message,true);return;}
  if(!confirm('确认导入 '+((Array.isArray(data))?data.length:1)+' 个 WorkBuddy 账号？\n\n凭证将写入 auths/ 目录，网关每 5 秒自动加载。'))return;
  try{const r=await post('/accounts/wb/import',data);
    closeDlg();toast('导入成功：'+(r.added||[]).length+' 个账号，稍后自动生效');
    setTimeout(loadAccounts,6000);
  }catch(e){toast(e.message,true);}
}

let oauthState={realm:'cn',authURL:''};
function openWBOAuth(){
  oauthState={realm:'cn',authURL:''};
  openDlg('WorkBuddy · OAuth 登录',
    '<div class="note">步骤：① 选择 realm → ② 点「获取登录链接」→ ③ 在浏览器登录。登录成功后窗口会自动关闭（无需回来点「完成登录」）。</div>'+
    '<div class="field"><label>Realm</label><select id="wb-realm">'+
    '<option value="cn">cn（国内）</option><option value="global">global（海外）</option></select></div>'+
    '<div class="oauth-url" id="oauth-url"></div>',
    '<button class="ghost" onclick="closeDlg()">取消</button>'+
    '<button class="ghost" onclick="startWBOAuth()">获取登录链接</button>'+
    '<button onclick="finishWBOAuth()">完成登录</button>');
}
async function startWBOAuth(){
  oauthState.realm=document.getElementById('wb-realm').value;
  try{const r=await post('/accounts/wb/oauth/url',{realm:oauthState.realm});
    oauthState.authURL=r.auth_url;
    const el=document.getElementById('oauth-url');
    el.style.display='block';
    el.innerHTML='请在浏览器打开：<br><a href="'+esc(r.auth_url)+'" target="_blank" rel="noopener">'+esc(r.auth_url)+'</a>'+
      '<div class="small muted" style="margin-top:8px">已自动打开浏览器；登录完成后本窗口会自动关闭（也保留「完成登录」手动兜底）。</div>';
    // 自动打开 + 自动轮询：不再要求用户回来点「完成登录」。
    // poll 在「还没登录」时会报错，属正常，忽略继续等。
    window.open(r.auth_url,'_blank');
    toast('浏览器已打开，登录后会自动完成');
    let n=0;
    const timer=setInterval(async()=>{
      n++;
      try{
        const res=await post('/accounts/wb/oauth/poll',{});
        if(res&&(res.uid||res.added)){
          clearInterval(timer); closeDlg();
          toast('登录成功，已添加账号：'+(res.uid||res.added||''));
          setTimeout(loadAccounts,1500);
        }
      }catch(e){ /* 尚未完成授权，继续等 */ }
      if(n>100){ clearInterval(timer); toast('等待超时（5 分钟），可手动点「完成登录」',true); }
    },3000);
  }catch(e){toast(e.message,true);}
}
async function finishWBOAuth(){
  if(!oauthState.authURL){toast('请先获取登录链接',true);return;}
  try{const r=await post('/accounts/wb/oauth/poll',{});
    closeDlg();toast('登录成功，已添加账号：'+(r.uid||r.added||''));
    setTimeout(loadAccounts,6000);
  }catch(e){toast(e.message,true);}
}

function openDBCookie(){
  openDlg('豆包 · 粘贴 Cookie',
    '<div class="note">从豆包客户端或浏览器提取的登录 Cookie。落盘到 accounts.json 并在进程内即时生效。建议先完全退出豆包客户端再提取。</div>'+
    '<div class="field"><label>账号名 <span class="req">*</span></label><input id="db-name" placeholder="例如 main / account2"></div>'+
    '<div class="field"><label>Cookie <span class="req">*</span></label>'+
    '<textarea id="db-cookie" placeholder="粘贴完整 Cookie 字符串" style="min-height:100px"></textarea></div>'+
    '<div class="field"><label>备注</label><input id="db-note" placeholder="可选"></div>',
    '<button class="ghost" onclick="closeDlg()">取消</button>'+
    '<button onclick="submitDBCookie()">添加</button>');
}
async function submitDBCookie(){
  const name=(document.getElementById('db-name').value||'').trim();
  const cookie=(document.getElementById('db-cookie').value||'').trim();
  const note=(document.getElementById('db-note').value||'').trim();
  if(!name||!cookie){toast('账号名与 Cookie 不能为空',true);return;}
  if(!confirm('确认添加豆包账号「'+name+'」？\n\nCookie 将写入 accounts.json 并即时生效。'))return;
  try{await post('/accounts/db/cookie',{name:name,cookie:cookie,note:note});
    closeDlg();toast('添加成功');loadAccounts();
  }catch(e){toast(e.message,true);}
}



// 初始化：只调用确实存在的加载器。
// 注意别再写已删除视图的 loadXxx（例如 settings 页已移除）——未定义函数会在
// 这里抛 ReferenceError，把后面的 hash 深链接一起中断，且控制台之外毫无提示。
loadOverview();loadModels();
// 支持 #guide 这类深链接：刷新/分享链接时直接落到对应页签。
if(location.hash.length>1)goView(location.hash.slice(1));
