"use strict";
(() => {
const el = id => document.getElementById(id);
const txt = (id,x) => {el(id).textContent=x};
const show = (id,b) => {el(id).hidden=!b};
const esc = x => String(x).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const fmt = x => x == null ? "—" : Number(x).toLocaleString("en-US",{maximumFractionDigits:4});
const usd = (x,digits=2) => x==null ? "—" : Number(x).toLocaleString("en-US",{style:"currency",currency:"USD",maximumFractionDigits:digits,minimumFractionDigits:2});
const cents = x => fmt(Number(x)*100)+"¢";
const clock = epoch => new Date(epoch*1000).toLocaleTimeString("en-US",{hour12:false});
const when = iso => iso ? new Date(iso).toLocaleString(undefined,{month:"short",day:"numeric",hour:"2-digit",minute:"2-digit"}) : "—";
let auto=true;
let state,mode="both",tab="activity",id=null,linked=false,busy=false,polling=false,failed="",localError="";
const historyByTicker=new Map();
const token=location.hash.slice(1)||sessionStorage.getItem("session");
history.replaceState(null,"","/");
if(token && /^[a-zA-Z0-9_-]{43}$/.test(token))sessionStorage.setItem("session",token);
function waves(){
  let paths="";
  for(let j=0;j<41;++j){
    let path="";
    for(let i=0;i<=180;i++){
      const u=i/180,k=j/40,x=u*600,y=112+Math.sin(u*7+k*2.2)*45+Math.sin(u*13-2*k)*26+60*(k-.5);
      path+=(i===0?"M":"L")+x.toFixed(1)+" "+y.toFixed(1);
    }
    paths+=`<path d="${path}" fill="none" stroke="url(#flow)" opacity="${.2+.7*j/40}" stroke-width=".95"/>`;
  }
  el("waves").innerHTML=`<defs><linearGradient id="flow"><stop stop-color="#75ebbb" stop-opacity="0"/><stop offset=".22" stop-color="#75ebbb"/><stop offset=".64" stop-color="#82c8ff"/><stop offset=".97" stop-color="#8594ff" stop-opacity="0"/></linearGradient></defs>${paths}`;
}
waves();
function status(){
  const error=failed||localError||state?.error||state?.account_error||"";
  txt("alert",error);show("alert",!!error);
  el("connect").disabled=busy||!!failed||!state||state.phase!=="offline";
  el("prepare").disabled=busy||!!failed||state?.phase!=="idle"||!state?.account||state.now-state.account_time>15;
  el("startLive").disabled=el("prepare").disabled||!auto||!el("cap").value.trim();
  el("authorize").disabled=busy||!!failed||!state?.review||el("confirmation").value!=="LIVE "+state.review.cap||state.now>=state.review.expires;
}
async function request(action,body){
  const headers={Authorization:"Bearer "+token};
  const options={method:body?"POST":"GET",headers,cache:"no-store",redirect:"error",referrerPolicy:"same-origin"};
  if(body){headers["Content-Type"]="application/json";options.body=JSON.stringify(body)}
  const ctrl=new AbortController(),timer=setTimeout(()=>ctrl.abort(),5000);
  try{
    const res=await fetch("/api/"+action,{...options,signal:ctrl.signal});
    if(!res.ok)throw Error("local connection");
    return await res.json();
  }finally{clearTimeout(timer)}
}
async function send(action,body={}){
  if(busy && action!=="stop")return;
  busy=true;localError="";status();
  try{
    const data=await request(action,body);
    if(!data.ok)localError=data.error;
    else if(action==="confirm"||action==="stop")el("confirmation").value="";
  }catch{
    localError="Action unconfirmed. Verify open orders and fills in Kalshi before retrying.";
  }finally{busy=false;status();poll()}
}
function chart(q){
  if(!historyByTicker.has(q.ticker)){
    if(historyByTicker.size>=16)historyByTicker.delete(historyByTicker.keys().next().value);
    historyByTicker.set(q.ticker,[]);
  }
  let arr=historyByTicker.get(q.ticker);
  if(!arr.length||arr[arr.length-1].ts!==q.ts)arr.push({ts:q.ts,price:Number(q.yes)});
  while(arr.length&&q.ts-arr[0].ts>60)arr.shift();
  if(arr.length<2)return "";
  const vals=arr.map(s=>s.price),min=Math.min(...vals),max=Math.max(...vals),mid=(max+min)/2,span=Math.max(max-min,.04);
  const line=arr.map((s,n)=>`${n===0||s.ts-arr[n-1].ts>4?"M":"L"}${(128-(q.ts-s.ts)*2.08).toFixed(1)} ${(23-(s.price-mid)*38/span).toFixed(1)}`).join("");
  return `<svg aria-label="Live YES bid history" viewBox="0 0 132 46"><path d="${line}" stroke="#67e8b7" fill="none" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/></svg>`;
}
function books(s){
  let latest=0;
  el("books").innerHTML=[["KXBTC15M","BTC 15-minute"],["KXBTCPRICE","BTC incentive"]].map(([series,name])=>{
    const q=s.books.find(b=>b.series===series);
    if(!q||s.now-q.ts>4||failed){
      const reason=failed?"Local connection lost":q?"Waiting for a fresh price":s.issues[series]||s.issues.feed||"Waiting for Kalshi";
      return `<div class="book"><b class="instrument">${name}</b><div class="empty">${esc(reason)}</div></div>`;
    }
    latest=Math.max(latest,q.ts);
    const label=series==="KXBTC15M"?`Closes in ${Math.max(0,Math.ceil((q.close-s.now)/60))} min`:q.incentive_reachable
      ? `${usd(q.pool)} shared pool` : "Continuous skips this pool · Below $1 payout minimum";
    return `<div class="book"><div class="instrument"><b>${name}</b><div class="ticker">${esc(q.ticker)}</div><small>${label}</small></div>
      <div class="chart">${chart(q)}<small>${fmt((1-q.yes-q.no)*100)}¢ gap</small></div>
      <div class="quote">YES<strong>${cents(q.yes)}</strong><small>× ${fmt(q.yes_size)}</small></div>
      <div class="quote no">NO<strong>${cents(q.no)}</strong><small>× ${fmt(q.no_size)}</small></div></div>`;
  }).join("");
  txt("fresh",latest?"Books · "+clock(latest):"Waiting for quotes");
}
function records(s,a){
  let out="";
  const cols={
    orders:["Market","Side","Price","Remaining","Expires"],
    positions:["Market","Side","Contracts","Realized before fees","Fees"],
    fills:["Market","Side","Price","Contracts","Fee","Type","Time"]
  };
  const values={
    orders:r=>[r.ticker,r.side,cents(r.price),fmt(r.count),when(r.expires)],
    positions:r=>[r.ticker,Number(r.count)>0?"YES":"NO",fmt(Math.abs(r.count)),usd(r.realized,6),usd(r.fees,6)],
    fills:r=>[r.ticker,r.side,cents(r.price),fmt(r.count),usd(r.fee,6),r.maker?"Maker":"Taker",when(r.time)]
  };
  if(tab==="activity"){
    out=s.logs.map(r=>`<div class="log"><time>${clock(r.ts)}</time><span class="${/UNRESOLVED|OPEN EXPOSURE|UNVERIFIED/.test(r.text)?"warning":""}">${esc(r.text)}</span></div>`).join("");
  }else if(!a){out='<div class="pad">Waiting for Kalshi account data.</div>'}
  else if(a[tab].length){
    out=`<table><thead><tr>${cols[tab].map(c=>"<th>"+c+"</th>").join("")}</tr></thead><tbody>${a[tab].map(r=>"<tr>"+values[tab](r).map(c=>"<td>"+esc(c)+"</td>").join("")+"</tr>").join("")}</tbody></table>`;
  }
  el("rows").innerHTML=out||`<div class="pad">No ${tab} returned for this account.</div>`;
  show("limitNote",tab!=="activity");
  txt("limitNote",tab==="fills"?"Latest 20 account fills, including trades outside this session.":a?.truncated?"Kalshi returned a limited account history. Check the full statement for all activity.":"Primary Kalshi account · all markets");
}
function review(t){
  if(!t){id=null;el("confirmation").value="";return}
  txt("ttl","Ticket expires in "+Math.max(0,t.expires-state.now)+" seconds. A changed quote is skipped.");
  if(id===t.id)return;
  id=t.id;el("confirmation").value="";
  el("items").innerHTML=t.items.map(r=>`<div class="ticketRow"><div>${esc(r.label)}</div><div class="ticker">${esc(r.ticker)}</div>
    <div class="line"><b class="positive">${r.count} YES × ${cents(r.yes)}</b><b class="warning">${r.count} NO × ${cents(r.no)}</b></div>
    <small>Gross spread per matched pair ${cents(1-Number(r.yes)-Number(r.no))}</small>
    <small>Post only · Up to ${fmt(r.duration)}s · ${usd(r.reserve)} reserved</small><small>One side alone can lose ${usd(r.risk)}.</small>
    ${r.ceiling?`<small>Even a 100% share for this window is about ${usd(r.ceiling,4)} before payout rules. Assume no reward.</small>`:""}</div>`).join("")+
    `<div class="line ticketRow">Total reserved <strong>${usd(t.reserved)}</strong></div>
    <small>Primary cash on this exchange ${usd(t.cash,4)}. ${t.gpt?"GPT classified the recent books as stable. ":""}Each pair is separate. Best price changes trigger a cancellation request.</small>`;
  txt("phrase","Type LIVE "+t.cap+" to authorize");
}
function render(s){
  const prior=state;
  state=s;
  const p=s.phase,b=s.connected;
  if(linked!==b||prior?.connection!==s.connection){
    historyByTicker.clear();linked=b;tab="activity";id=null;auto=true;localError="";
    for(const form of ["login","settings","sign","manual"])el(form).reset();
    el("extra").open=false;
    for(const item of ["cash","portfolio","orders","positions","stamp","phase","fresh","items",
        "rows","books","remaining","metricName","scope","cycles","used","reserved","maximum",
        "campaignNote","progress","ttl","phrase","gross","fees","spread","unmatched","downside"])txt(item,"");
    el("spent").value=0;
    show("meter",false);show("ticket",false);show("totals",false);
    setMode("both");selectTab(tab);
  }
  if(s.continuous||prior?.continuous||(prior&&prior.nonce!==s.nonce)){
    el("cap").value="";el("recycle").checked=el("resume").checked=false;
  }
  if((s.continuous&&!prior?.continuous)||(!prior?.error&&s.error)||linked!==prior?.connected)window.scrollTo(0,0);
  show("bootStop",!b&&s.continuous);
  show("welcome",!b);show("desk",b);show("disconnect",b&&!s.continuous);show("quickStop",s.continuous);el("quickStop").disabled=p==="stopping";
  el("disconnect").disabled=!["idle","recovery"].includes(p);
  el("link").className=b&&!failed?"quiet live":"quiet";
  el("link").innerHTML="<i></i>"+(failed?"Disconnected":b?"Kalshi connected":"Local on this Mac");
  txt("connectNote",s.continuous?"Restoring the saved limit and verifying the Kalshi key…":p==="connecting"?"Choose your Kalshi key file in the macOS window.":s.prior?"Check Kalshi for orders and positions from earlier runs. Stopping leaves filled positions in your account.":"Connecting never submits an order.");
  txt("connect",p==="connecting"?"Connecting…":"Choose key file & connect  →");
  status();
  if(!b)return;
  const a=s.account&&s.now-s.account_time<=15&&!failed?s.account:null;
  txt("cash",usd(a?.cash,4));txt("portfolio",usd(a?.portfolio,4));txt("orders",a?.orders.length??"—");txt("positions",a?.positions.length??"—");
  txt("stamp",a?"Primary account · Received "+clock(s.account_time):"Account update pending");
  books(s);records(s,a);
  txt("phase",p);show("settings",p==="idle");show("gptBox",s.ai&&!auto);
  show("ticket",p==="review");review(s.review);
  show("stop",s.continuous||["review","running","preparing","stopping"].includes(p));
  txt("stop",p==="review"?"Discard ticket":"Stop & cancel open quotes");el("stop").disabled=p==="stopping";
  show("recover",p==="recovery");show("manual",s.manual&&p==="recovery");
  show("progress",!["idle","review"].includes(p));
  const c=s.campaign;
  const live=s.continuous;
  show("meter",c && (live || (p==="idle"&&auto) || p==="recovery"));
  show("totals",!!c?.totals);
  if(c){
    txt("scope",({both:"Both markets",fast:"BTC 15m",pool:"BTC incentive"})[c.mode]);
    txt("cycles",fmt(c.cycles)+" cycles");
    txt("remaining",usd(c.remaining,6));
    txt("metricName",live?"Available within limit":"Unused in last run");
    el("spent").value=Math.min(100,(Number(c.used)+Number(c.reserved))*100/Number(c.cap));
    txt("used",usd(c.used,6));txt("reserved",usd(c.reserved,6));txt("maximum",usd(c.cap));
    if(c.totals){
      for(const key of ["gross","fees","spread","unmatched"])txt(key,usd(c.totals[key],6));
      txt("downside",c.downside==null?"Pending":usd(c.downside,6));
      el("downside").classList.toggle("warning",Number(c.downside)<0);
      el("unmatched").classList.toggle("warning",Number(c.totals.unmatched)>0);
    }
    txt("campaignNote",c.active?(c.recycle?"Matched principal can be reused.":"All filled premiums count. No daily reset."):(c.reason||"Stopped."));
  }
  if(s.continuous && p!=="stopping"){
    txt("progress",s.detail||"Checking live conditions…");
    return;
  }
  txt("progress",({preparing:"Checking current books, fees and cash. No orders submitted.",running:"Monitoring this session. Follow orders and fills in Activity.",stopping:"Checking orders and requesting cancellations…",recovery:"A prior order is unresolved. Check your Kalshi account before continuing.",recovering:"Checking previous orders…",disconnecting:"Disconnecting…"})[p]||"");
}
async function poll(){
  if(polling)return;
  polling=true;
  try{
    const s=await request("state");
    if(!s.ok)throw Error();
    failed="";render(s);
  }catch{
    failed="Dashboard disconnected. Trading may still be active. Use Stop.command and verify orders in Kalshi.";
    if(state)render(state);else status();
  }finally{polling=false}
}
function setMode(m){
  mode=m;document.querySelectorAll("[data-mode]").forEach(btn=>{btn.classList.toggle("selected",btn.dataset.mode===m);btn.setAttribute("aria-pressed",String(btn.dataset.mode===m))});
  show("options",auto);show("manualHint",!auto);
  show("prepare",!auto);show("startLive",auto);
  show("gptBox",!auto&&state?.ai);
  show("duration",!auto&&m!=="fast");el("minutes").disabled=auto||m==="fast";
  for(const k of ["single","auto"]){
    const selected=(k==="auto")===auto;
    el(k).classList.toggle("selected",selected);el(k).setAttribute("aria-pressed",String(selected));
  }
  if(auto){
    show("callBox",false);el("calls").disabled=true;
    txt("budgetHint","$1.03 to $50 for the entire run. No daily reset. Unfilled quotes release their reserve.");
    txt("engine","One contract per side · 2–5¢ quoted spread. Repeats until Stop, the limit or a safety halt.");
    status();return;
  }
  txt("budgetHint",m==="both"?"Split equally across both markets. Unused funds stay unused.":"Your limit includes both sides and a fee reserve.");
  const ai=el("ai").checked;show("callBox",ai);el("calls").disabled=!ai;
  txt("engine",ai?"Python + GPT · Stops on uncertain conditions or exhausted calls.":"Python only · Checks prices and depth about once per second.");
}
function selectTab(value){
  tab=value;document.querySelectorAll("[data-tab]").forEach(btn=>btn.classList.toggle("selected",btn.dataset.tab===tab));
  if(state)records(state,failed||state.now-state.account_time>15?null:state.account);
}
document.querySelectorAll("[data-tab]").forEach(b=>b.onclick=()=>selectTab(b.dataset.tab));
document.querySelectorAll("[data-mode]").forEach(b=>b.onclick=()=>setMode(b.dataset.mode));
el("auto").onclick=()=>{auto=true;setMode(mode);status()};
el("single").onclick=()=>{auto=false;setMode(mode);show("meter",false);status()};
el("cap").oninput=status;
el("bootStop").onclick=()=>send("stop");
el("startLive").onclick=()=>{
  if(!auto||el("startLive").disabled||!state||state.phase!=="idle")return;
  const cap=el("cap").value.trim();
  if(!/^[0-9]{1,2}(?:[.][0-9]{1,2})?$/.test(cap)||Number(cap)<1.03||Number(cap)>50){
    localError="Set your total limit between $1.03 and $50.00.";status();return;
  }
  selectTab("activity");
  send("start",{nonce:state.nonce,cap,mode,recycle:el("recycle").checked,resume:el("resume").checked});
};
el("ai").onchange=()=>setMode(mode);
el("login").onsubmit=e=>{
  e.preventDefault();
  const key_id=el("key").value.trim(),gpt_key=el("extra").open?el("openai").value.trim():"";
  el("key").value=el("openai").value="";
  if(!/^[a-zA-Z0-9_-]{8,128}$/.test(key_id)){localError="Enter only the Kalshi key ID.";status();return}
  send("connect",{key_id,gpt_key});
};
el("disconnect").onclick=()=>send("disconnect");
el("settings").onsubmit=e=>{
  e.preventDefault();
  if(auto)return;
  send("prepare",{mode,cap:el("cap").value.trim(),minutes:mode==="fast"?1:Number(el("minutes").value),gpt:el("ai").checked,calls:el("ai").checked?Number(el("calls").value):20});
};
el("confirmation").oninput=status;
el("sign").onsubmit=e=>{e.preventDefault();if(!el("authorize").disabled)send("confirm",{id,confirm:el("confirmation").value})};
el("stop").onclick=el("quickStop").onclick=()=>send("stop");
el("manual").onsubmit=e=>{e.preventDefault();send("reviewed",{confirm:el("checked").value});el("checked").value=""};
el("recover").onclick=()=>send("recover",{confirm:"CANCEL"});
setMode("both");poll();setInterval(poll,850);
})();
