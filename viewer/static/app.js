"use strict";
let requestSequence=0;
try{requestSequence=Number(sessionStorage.getItem("viewer-command-sequence"))||0;}catch{}
function nextRequestSequence(){requestSequence+=1;try{sessionStorage.setItem("viewer-command-sequence",String(requestSequence));}catch{}return requestSequence;}
const el=id=>document.getElementById(id);
const charts=new SharedCharts(el("time-window"));
let selectedBusId="",busList=[],switchingBus=false;
const busStates=new Map(),busSamples=new Map(),busViews=new Map();
const sampleReceivedAt=new Map();
const pageStatus=new Map();
let statusRequest=null;
try{selectedBusId=sessionStorage.getItem("viewer-bus")||"";}catch{}
let socket,token,lastSample,state={},pending=0,lastFrame=0,activePage=null,channelLayout="",aoCount=0,commandEpoch=0;
const pageScroll=new Map();
history.scrollRestoration="manual";
const channelCards=[];
const typedCards=[];
const notifications=new Notifications();
const settingsPanel=new SettingsPanel(requestSetting,showMessage,canManage);
const bridgePanel=new BridgePanel(command,settingsPanel,showMessage);
let selectedAdapter=null,adapterEdited=false,lastOperationError="",claimPending=false;
const diagnosticCharts=new DiagnosticCharts(()=>activePage==="diagnostics"&&!document.hidden);
charts.visible=()=>activePage==="control"&&!document.hidden;
function text(id,value){const node=el(id);if(node&&node.textContent!==value)node.textContent=value;}
function showMessage(message,error=false){notifications.show(message,error);}
function format(value,digits=3,unit=" ms"){return Number.isFinite(value)?value.toFixed(digits)+unit:"—";}
function rows(id,values){const body=el(id),key=JSON.stringify(values);if(body.dataset.key===key)return;body.dataset.key=key;body.replaceChildren();for(const valuesRow of values){const row=body.insertRow();for(const value of valuesRow)row.insertCell().textContent=value;}}
function selectPage(name){if(!["ethercat","control","bridge","calibration","diagnostics","system"].includes(name))name="ethercat";
  const changed=name!==activePage;
  if(changed&&activePage)pageScroll.set(activePage,window.scrollY);
  activePage=name;
  for(const node of document.querySelectorAll("[data-view]"))node.hidden=node.dataset.view!==name;
  el("output-actions").hidden=name!=="control"&&name!=="bridge";el("control-hint").hidden=name!=="control";
  for(const button of document.querySelectorAll("[data-page]")){const selected=button.dataset.page===name;button.classList.toggle("selected",selected);if(selected){button.setAttribute("aria-current","page");requestAnimationFrame(()=>revealInStrip(document.querySelector(".main-nav"),button));}else button.removeAttribute("aria-current");}
  if(name==="calibration")settingsPanel.revealModule();if(name==="bridge")bridgePanel.revealSelected();charts.schedule();diagnosticCharts.update();render();
  if(changed)window.scrollTo({top:pageScroll.get(name)??0,behavior:"instant"});
}
function navigatePage(name){if(location.hash!=="#"+name)history.pushState(null,"","#"+name);selectPage(name);}
for(const button of document.querySelectorAll("[data-page]"))button.onclick=()=>navigatePage(button.dataset.page);
window.addEventListener("hashchange",()=>selectPage(location.hash.slice(1)));
const revealNavigation=()=>requestAnimationFrame(()=>revealInStrip(document.querySelector(".main-nav"),document.querySelector(".main-nav .selected")));
document.querySelector(".main-nav").addEventListener("focusin",event=>{
  const button=event.target.closest("[data-page]");
  if(button)requestAnimationFrame(()=>revealInStrip(document.querySelector(".main-nav"),button));
});
new ResizeObserver(revealNavigation).observe(document.querySelector(".main-nav"));window.addEventListener("pageshow",revealNavigation);document.fonts.ready.then(revealNavigation);
document.addEventListener("visibilitychange",()=>{if(!document.hidden){charts.schedule();diagnosticCharts.update();}});
function hasManagement(){return token&&socket?.readyState===WebSocket.OPEN&&state.controller;}
function canManage(){return hasManagement()&&!switchingBus&&!state.status_pending;}
function currentBusName(){return busList.find(bus=>bus.id===selectedBusId)?.name||state.bus_name||"当前总线";}
function currentChannelProfiles(){
  const config=settingsPanel.config;
  return config&&config.revision>=(state.config_revision??0)?config.channels:state.channel_profiles||config?.channels||{};
}
function sampleAvailability(){
  if(switchingBus||!state.connection||state.connection==="CONNECTING")return "waiting";
  if(socket?.readyState!==WebSocket.OPEN)return "offline";
  if(state.connection==="STALE")return "stale";
  if(state.connection!=="OP")return "offline";
  if(state.health==="TOLERATING")return "stale";
  if(!lastSample||!sameConnection(lastSample,state))return "waiting";
  return performance.now()-(sampleReceivedAt.get(selectedBusId)??0)>3000?"stale":"live";
}
function busUrl(url,busId=selectedBusId){if(!busId)return url;return url+(url.includes("?")?"&":"?")+"bus_id="+encodeURIComponent(busId);}
function canOutput(index){return canManage()&&state.connection==="OP"&&state.ready&&state.output_owners?.[index]==="web"&&!pending;}
function ownerLabel(owner){if(owner==="web")return"网页控制";if(!owner||owner==="locked")return"锁定";const card=state.bridge?.cards.find(c=>c.id===owner);return"TCP · "+(card?.name||owner)+(card?.controller?"":"（待客户端）");}
function channelCard(channel,output,source){const name=(output?"AO":"AI")+(source?.channel||channel),card=document.createElement("article");card.className="chart-card";card.style.setProperty("--trace",traceColors[(channel-1)%4]);card.dataset.module=source?.module_id||"";
  card.innerHTML='<div class="chart-head"><strong></strong><output class="reading">—</output></div><p class="channel-origin"></p><p class="channel-state"></p><div class="plot"></div><p class="engineering-reading"></p>';
  card.querySelector("strong").textContent=name;card.querySelector(".reading").setAttribute("aria-label",name+" 电压");card.querySelector(".channel-origin").textContent=source?.label||"等待真实模块";
  if(output){const actions=document.createElement("div");actions.className="group channel-actions";actions.innerHTML='<button class="arm-channel">允许网页控制</button><button class="lock-channel">清零并锁定本通道</button>';actions.querySelector(".arm-channel").onclick=()=>command("arm",{channel_ids:[source.id]});actions.querySelector(".lock-channel").onclick=()=>command("lock_channel",{channel_ids:[source.id]});card.append(actions);
    const form=document.createElement("form");form.className="generator";form.innerHTML='<div class="generator-form"><label>波形<select class="shape"><option value="dc">直流</option><option value="sine">正弦波</option><option value="triangle">三角波</option><option value="square">方波</option></select></label><label><span class="voltage-label">目标电压 / V</span><input class="voltage" type="number" step="any" min="-10" max="10" required value="0"></label><label>频率 / Hz<input class="frequency" type="number" min="0.01" step="any" required value="0.2"></label></div><label class="engineering-mode" hidden>直流输入单位<select class="input-unit"><option value="voltage">电压 / V</option><option value="engineering">物理量</option></select></label><p class="wave-info"></p><div class="group"><button class="apply primary">应用</button><button class="stop" type="button">停波清零</button></div>';
    for(const node of form.querySelectorAll("input,select"))node.setAttribute("aria-label",name+" "+({shape:"波形",voltage:"目标电压或峰值",frequency:"频率","input-unit":"直流输入单位"}[node.className]||"参数"));
    form.oninput=()=>{form.dataset.dirty="yes";renderGenerator(form,channel-1);};
    form.onsubmit=async e=>{e.preventDefault();const shape=form.querySelector(".shape").value,value=form.querySelector(".voltage").valueAsNumber,frequency=form.querySelector(".frequency").valueAsNumber;
      const args={channel_id:source.id};let action;if(shape==="dc"){action="set_output";args[form.querySelector(".input-unit").value==="engineering"?"engineering":"voltage"]=value;}else{action="wave";Object.assign(args,{shape,peak:value,frequency});}
      if(await command(action,args))form.dataset.dirty="";
    };form.querySelector(".stop").onclick=async()=>{if(await command("stop_wave",{channel_id:source.id})){form.dataset.dirty="";form.querySelector(".shape").value="dc";form.querySelector(".voltage").value=0;}};card.append(form);
  }
  el(output?"outputs":"inputs").append(card);channelCards.push(card);charts.attach(card.querySelector(".plot"),channelCards.length-1,output);
}
function renderBusSelector(){
  if(state.buses)busList=state.buses;
  const select=el("bus-select"),key=JSON.stringify(busList.map(b=>[b.id,b.name,b.connection]));
  if(select.dataset.key!==key){
    select.dataset.key=key;
    select.replaceChildren();
    for(const bus of busList)select.add(new Option(bus.name+" · "+({OP:"已连接",CONNECTING:"连接中",REVIEW:"待核对",DISCOVERED:"待核对",FAULT:"故障",STALE:"数据过期"}[bus.connection]||"未连接"),bus.id));
    if(!busList.length)select.add(new Option("请添加 EtherCAT 总线",""));
  }
  select.value=selectedBusId;
  const busy=!!pending||switchingBus||!!document.querySelector(".typed-control[data-busy]")||[...settingsPanel.controls.values()].some(c=>c.busy);
  select.disabled=busy;
  el("bus-add").disabled=!canManage()||busy;
  el("bus-rename").disabled=!canManage()||busy||!selectedBusId;
  el("bus-remove").disabled=!canManage()||busy||!selectedBusId||state.connection==="OP"||state.connection==="CONNECTING";
  const online=busList.filter(b=>b.connection==="OP").length;
  text("bus-runtime-summary",busList.length+" 条总线 · "+online+" 条运行");
}
function saveBusView(){
  if(!selectedBusId)return;
  busViews.set(selectedBusId,{
    store:settingsPanel.store,module:settingsPanel.module,config:settingsPanel.config,
    channelTabs:settingsPanel.channelTabs,calibrationMethods:settingsPanel.calibrationMethods,
    draft:bridgePanel.draft,base:bridgePanel.base,remote:bridgePanel.remote,selected:bridgePanel.selected,
    quantityDrafts:bridgePanel.quantityDrafts,dirty:bridgePanel.dirty,conflict:bridgePanel.conflict,
    chart:{following:charts.following,width:charts.width,from:charts.from,to:charts.to}
  });
}
function selectBusView(id){
  saveBusView();selectedBusId=id;
  statusRequest?.abort();statusRequest=null;
  try{sessionStorage.setItem("viewer-bus",id);}catch{}
  const saved=busViews.get(id);
  settingsPanel.store=saved?.store||new DraftStore();
  settingsPanel.module=saved?.module||null;
  settingsPanel.config=saved?.config||null;
  settingsPanel.channelTabs=saved?.channelTabs||new Map();
  settingsPanel.calibrationMethods=saved?.calibrationMethods||new Map();
  settingsPanel.schema="";settingsPanel.ready=false;
  for(const c of settingsPanel.controls.values())clearTimeout(c.timer);
  settingsPanel.controls.clear();
  bridgePanel.draft=saved?.draft||null;bridgePanel.base=saved?.base||null;bridgePanel.remote=saved?.remote||null;
  bridgePanel.selected=saved?.selected||null;bridgePanel.quantityDrafts=saved?.quantityDrafts||new Map();
  bridgePanel.dirty=!!saved?.dirty;bridgePanel.conflict=!!saved?.conflict;bridgePanel.pages.clear();
  bridgePanel.runtimeKey="";bridgePanel.saveFeedback="";
  el("bridge-config").replaceChildren();el("bridge-tabs").replaceChildren();
  state={...busStates.get(id),controller:state.controller,buses:busList,bus_id:id};
  lastSample=busSamples.get(id)?.at(-1)||null;
  selectedAdapter=null;adapterEdited=false;channelLayout="";
  el("adapters").value="";
  diagnosticCharts.requestEpoch++;diagnosticCharts.resetEvents();diagnosticCharts.generation=null;
  return saved;
}
async function switchBus(id){
  if(id===selectedBusId||switchingBus)return;
  if(pending||document.querySelector(".typed-control[data-busy]")||[...settingsPanel.controls.values()].some(c=>c.busy))return;
  switchingBus=true;
  const saved=selectBusView(id);
  render();
  try{
    const loaded=await settingsPanel.load();
    if(!loaded)throw Error("当前总线配置读取失败，请重新选择总线后重试");
    if(!busStates.has(id)){
      const transport=socket,sessionToken=token;
      const response=await fetch(busUrl("/api/status",id),{headers:{"x-viewer-session":sessionToken},signal:AbortSignal.timeout(10000)});
      if(!response.ok)throw Error("总线状态读取失败");
      const snapshot=await response.json();
      if(socket===transport&&token===sessionToken&&selectedBusId===id&&!busStates.has(id)&&snapshot.bus_id===id){
        state=snapshot;busStates.set(id,snapshot);
      }
    }
    ensureChannels();
    if(saved?.chart)Object.assign(charts,saved.chart);
    await refresh();
  }catch(error){
    state={...state,connection:"DISCONNECTED",ready:false,interface:"",reason:error.message};
    selectedAdapter=null;el("adapters").value="";
    showMessage(error.message,true);
  }
  finally{switchingBus=false;render();diagnosticCharts.update();completePageStatus();}
}
el("bus-select").onchange=()=>switchBus(el("bus-select").value);
function openBusDialog(action){
  const dialog=el("bus-dialog"),name=el("bus-name");
  dialog.dataset.action=action;el("bus-dialog-error").textContent="";
  el("bus-dialog-title").textContent={bus_add:"添加 EtherCAT 总线",bus_rename:"重命名总线",bus_remove:"移除总线"}[action];
  name.hidden=action==="bus_remove";name.required=action!=="bus_remove";
  name.previousElementSibling.hidden=name.hidden;
  name.value=action==="bus_add"?"总线 "+(busList.length+1):busList.find(b=>b.id===selectedBusId)?.name||"";
  el("bus-dialog-message").textContent=action==="bus_remove"?"将移除当前总线配置和该总线的虚拟卡。请先断开接口。":"每条总线绑定一块专用有线网卡，连接和周期独立管理。";
  el("bus-dialog-apply").textContent=action==="bus_remove"?"确认移除":"保存";
  dialog.showModal();if(!name.hidden)name.focus();
}
for(const action of ["add","rename","remove"])el("bus-"+action).onclick=()=>openBusDialog("bus_"+action);
el("bus-dialog-cancel").onclick=()=>el("bus-dialog").close();
el("bus-dialog").querySelector("form").onsubmit=async event=>{
  event.preventDefault();const dialog=el("bus-dialog"),action=dialog.dataset.action;
  el("bus-dialog-apply").disabled=true;
  try{
    const result=await requestSetting(action,{name:el("bus-name").value.trim()});
    const response=await fetch(busUrl("/api/config")).then(r=>r.json());
    busList=response.buses||result.buses||[];
    dialog.close();
    const target=action==="bus_add"?(result.selected_bus_id||result.bus_id||busList.at(-1)?.id):action==="bus_remove"?busList[0]?.id:selectedBusId;
    if(target!==selectedBusId)await switchBus(target||"");else await settingsPanel.load();
    render();
  }catch(error){el("bus-dialog-error").textContent=error.message;}
  finally{el("bus-dialog-apply").disabled=false;}
};
function inputReports(channels,sample,availability){
  const reports=new Map();
  (channels.ai||[]).forEach((source,i)=>{
    const entry=sample&&{value:sample.ai?.[i],valid:sample.valid?.[i],flags:sample.flags?.[i]};
    reports.set(source.id,{source,status:channelStatus(entry,availability)});
  });
  for(const source of channels.typed||[])reports.set(source.id,{source,status:channelStatus(typedSample(sample,source),availability)});
  return reports;
}
function topologyDiagnostic(device,reports,availability){
  if(device.issues?.length)return device.issues.map(issue=>typeof issue==="string"?issue:issue.message||"核对失败").join("；");
  if(device.supported===false||device.kind==="unsupported")return "尚未支持";
  if(state.connection==="REVIEW"||state.connection==="DISCOVERED")return Number(device.state)&16?"已发现 · 设备报告状态错误":"已发现 · 等待拓扑核对";
  if(availability==="offline")return "离线 · 等待连接";
  if(availability==="stale")return "通信数据过期";
  if(state.connection!=="OP")return "等待通信";
  if(device.al_status&&Number(device.al_status)!==0)return "设备通信报警";
  if(Number(device.state)!==8)return "等待从站 OP";
  const channels=[...reports.values()].filter(row=>row.source.module_id===(device.module_id||device.id));
  const alarm=channels.filter(row=>row.status.kind==="alarm");
  if(alarm.length)return "通信正常 · "+alarm.length+" 路通道报警（"+alarm.map(row=>channelDisplayName(row.source,currentChannelProfiles())).join("、")+"）";
  if(channels.some(row=>row.status.kind==="waiting"))return "通信正常 · 等待通道数据";
  return channels.length?"通信正常 · 通道数据有效":"通信正常";
}
function renderTopology(reports,availability){
  const topology=state.discovery||state.topology||settingsPanel.config?.topology||{};
  const devices=state.devices?.length?state.devices:topology.devices||[];
  text("topology-identity-note",topology.identity_notice||"");
  const connected=state.connection==="OP"&&availability!=="offline"&&availability!=="stale";
  const reviewing=state.connection==="REVIEW"||state.connection==="DISCOVERED";
  rows("devices",devices.map((d,i)=>[d.position||i+1,d.label||d.name,connected||reviewing?ethercatStateText(d.state):"等待连接",topologyDiagnostic(d,reports,availability)]));
  const key=JSON.stringify([selectedBusId,currentBusName(),devices.map(d=>[d.module_id,d.station_id,d.station_index,d.name,d.supported])]);
  if(el("topology").dataset.key!==key){
    el("topology").dataset.key=key;el("topology").replaceChildren();
    const groups=new Map();
    for(const [index,device]of devices.entries()){
      const stationId=device.station_id||"unassigned";
      if(!groups.has(stationId)){
        const section=document.createElement("section");section.className="station-group";
        const title=document.createElement("h4");title.className="station-heading";
        title.textContent=currentBusName()+"／"+(device.station_index?"耦合器 "+device.station_index:"未确认站组");
        const modules=document.createElement("div");modules.className="station-modules";section.append(title,modules);el("topology").append(section);groups.set(stationId,modules);
      }
      const box=document.createElement("div"),button=document.createElement("button");
      box.className="slave-node";button.className="module-link";button.type="button";
      button.dataset.module=device.module_id||device.id;
      button.append(modulePicture(device.name));
      const label=document.createElement("strong");label.textContent="从站 "+(device.position||index+1)+" · "+device.name;button.append(label);
      button.setAttribute("aria-label","查看"+(device.label||label.textContent));
      button.onclick=()=>{settingsPanel.selectModule(button.dataset.module,{focus:true});navigatePage("calibration");};
      box.append(button);groups.get(stationId).append(box);
    }
  }
  const review=!!state.discovery||state.connection==="REVIEW"||state.connection==="DISCOVERED"||state.topology_review_required;
  el("topology-review").hidden=!review;
  const issues=topology.issues||state.topology_issues||[];
  text("topology-review-message",topology.review_reason||state.reason||"请核对站组、模块和通道。确认后建立零输出连接。");
  const list=el("topology-review-issues"),issueKey=JSON.stringify(issues);
  if(list.dataset.key!==issueKey){list.dataset.key=issueKey;list.replaceChildren();for(const issue of issues){const li=document.createElement("li");li.textContent=typeof issue==="string"?issue:issue.message||JSON.stringify(issue);list.append(li);}}
  el("confirm-topology").disabled=!canManage()||!!pending||topology.supported===false||topology.can_confirm===false||issues.some(i=>typeof i==="string"||i.blocking!==false);
  text("bus-summary",devices.length?devices.length+" 个从站 · "+new Set(devices.map(d=>d.station_id).filter(Boolean)).size+" 组耦合器":"等待扫描");
}
function typedSample(sample,source){
  if(!sample)return null;
  const find=values=>Array.isArray(values)?values.find(v=>(v.channel_id||v.id)===source.id):values?.[source.id];
  const value=find(sample.typed),reported=find(state.typed);
  return value?.valid&&reported?.valid===false?reported:value;
}
function typedCard(source,index){
  const card=document.createElement("article");
  card.className="chart-card";
  card.dataset.module=source.module_id;
  card.innerHTML='<div class="chart-head"><strong></strong><output class="reading">—</output></div><p class="channel-origin"></p><p class="channel-state"></p><div class="plot"></div><p class="typed-extra muted"></p>';
  card.style.setProperty("--trace",traceColors[index%4]);
  card.querySelector("strong").textContent=channelDisplayName(source,currentChannelProfiles());
  card.querySelector(".channel-origin").textContent=channelOrigin(source,currentBusName());
  card.querySelector(".reading").setAttribute("aria-label",source.label+" "+unitDisplay(source.unit));
  if(source.kind==="counter")card.querySelector(".channel-state").after(encoderSignalInfo());
  el("typed-inputs").append(card);
  typedCards.push({card,source});
  charts.attach(card.querySelector(".plot"),index,false,source);
}
function ensureChannels(){
  const channels=state.channels||settingsPanel.config?.topology?.channels||{ai:[],ao:[],typed:[]};
  const key=JSON.stringify([selectedBusId,state.fingerprint,channels]);
  if(key===channelLayout)return;
  channelLayout=key;
  charts.reset();
  channelCards.length=0;
  typedCards.length=0;
  for(const id of ["outputs","inputs","typed-inputs"])el(id).replaceChildren();
  aoCount=channels.ao.length;
  for(const output of [true,false])channels[output?"ao":"ai"].forEach((source,i)=>channelCard(i+1,output,source));
  (channels.typed||[]).forEach((source,i)=>typedCard(source,channels.ao.length+channels.ai.length+i));
  const filter=el("module-filter"),previous=filter.value;
  filter.replaceChildren(new Option("全部模块",""));
  const modules=new Map([...channels.ai,...channels.ao,...(channels.typed||[])].map(c=>[c.module_id,c.label?.split(/\s*[/／]\s*/).slice(0,-1).join("／")||c.module]));
  for(const[id,label]of modules)filter.add(new Option(label,id));
  filter.value=[...filter.options].some(o=>o.value===previous)?previous:"";
  filter.onchange();
  const saved=busSamples.get(selectedBusId)||[];
  if(saved.length)charts.append(saved);
}
el("module-filter").onchange=()=>{
  for(const card of [...channelCards,...typedCards.map(row=>row.card)])card.hidden=!!el("module-filter").value&&card.dataset.module!==el("module-filter").value;
  el("outputs-title").hidden=!channelCards.slice(0,aoCount).some(c=>!c.hidden);
  el("inputs-title").hidden=!channelCards.slice(aoCount).some(c=>!c.hidden);
  el("typed-title").hidden=!typedCards.some(row=>!row.card.hidden);
  el("scope-empty").hidden=channelCards.some(c=>!c.hidden)||typedCards.some(row=>!row.card.hidden);
  charts.schedule();
};
function renderGenerator(form,index){const shape=form.querySelector(".shape"),voltage=form.querySelector(".voltage"),frequency=form.querySelector(".frequency"),unit=form.querySelector(".input-unit"),dc=shape.value==="dc",period=state.period_ms||10,limit=Math.min(100,250/period),enabled=canOutput(index);
  const ident=state.channels?.ao[index]?.id,profile=state.channel_profiles?.[ident]||{},engineering=!!profile.engineering?.enabled;
  form.querySelector(".engineering-mode").hidden=!engineering||!dc;if(!engineering||!dc)unit.value="voltage";
  voltage.min=unit.value==="engineering"?"":dc?"-10":"0";voltage.max=unit.value==="engineering"?"":"10";frequency.max=String(limit);
  form.querySelector(".voltage-label").textContent=unit.value==="engineering"?"目标 / "+profile.engineering.unit:dc?"目标电压 / V":"峰值 / V";
  for(const node of form.querySelectorAll("input,select,button"))node.disabled=!enabled;frequency.disabled=!enabled||dc;
  const points=1000/period/frequency.valueAsNumber,info=form.querySelector(".wave-info");info.classList.toggle("warning",!dc&&points<20);info.textContent=dc?"物理目标 −10 至 +10 V":"约 "+(Number.isFinite(points)?points.toFixed(1):"—")+" 点 / 波形周期"+(points<20?" · 台阶明显":"");
  if(!form.dataset.dirty&&document.activeElement?.closest("form")!==form){const wave=state.wave_tasks?.[index];if(wave&&wave.shape!=="table"){shape.value=wave.shape;frequency.value=wave.frequency;voltage.value=wave.peak;}else if(!wave){shape.value="dc";if(unit.value==="voltage"&&Number.isFinite(state.targets?.[index]))voltage.value=state.targets[index].toFixed(5);}}
}
function renderDiagnostics(reports,availability){const online=state.connection==="OP",stats=state.timing||{};text("target-metric",(state.period_ms||10)+" ms");text("interval-metric",online?format(stats.interval?.latest):"—");text("roundtrip-metric",online?format(stats.roundtrip?.latest):"—");text("rate-metric",online?format(stats.update_hz,1," Hz"):"—");text("wkc",online?(state.wkc??"—")+" / "+(state.expected_wkc??"—"):"—");text("error-metric",String(state.errors??0));text("missed-metric",String(state.missed??0));text("fault-detail",[state.reason,state.zero,state.health==="TOLERATING"?"容错中："+state.bad_count+" 次，"+format(state.bad_duration_ms):"",!online&&state.last_error?"上次异常："+state.last_error:""].filter(Boolean).join(" · "));
  el("fault-detail").classList.toggle("error",state.health==="FAULT"||state.health==="TOLERATING");
  rows("timing-details",[["实际周期间隔",stats.interval],["主站收发耗时",stats.roundtrip]].map(([name,s])=>[name,...["latest","median","p95","max"].map(k=>format(s?.[k])),s?.count??0]));
  text("viewer-drops","原始源遗漏 "+(state.source_drops??0)+" · 工作进程网页遥测遗漏 "+(state.dropped??0)+" · 本页推送遗漏 "+(state.viewer_drops??0));
  const parent=el("input-alarms"),diagnostics=[];
  for(const {source,status} of reports.values()){
    const name=channelDisplayName(source,currentChannelProfiles());
    diagnostics.push([name,channelOrigin(source,currentBusName()),status.label,status.kind]);
  }
  for(const module of state.hardware_details||[]){
    if(module.kind!=="ao")continue;
    const device=state.devices?.find(d=>d.module_id===module.id)||settingsPanel.config?.topology.devices.find(d=>d.module_id===module.id);
    const source=device?.label||"从站 "+module.position+" / "+module.name;
    const sync=availability==="live"?module.sync_error===true?{kind:"alarm",label:"同步报警"}:module.sync_error===false?{kind:"normal",label:"最近同步检查正常（低频读取）"}:{kind:"waiting",label:"等待同步状态"}:channelStatus(null,availability);
    diagnostics.push(["输出模块同步",currentBusName()+" / "+source,sync.label+" · 端子电压需实测",sync.kind]);
  }
  const key=JSON.stringify(diagnostics);
  if(parent.dataset.key!==key){
    parent.dataset.key=key;parent.replaceChildren();
    for(const [name,origin,message,kind] of diagnostics){
      const node=document.createElement("div");
      node.className="channel-alarm";node.dataset.status=kind;
      const title=document.createElement("strong"),detail=document.createElement("div");
      title.textContent=name+" · "+message;detail.className="channel-origin";detail.textContent=origin;
      node.append(title,detail);parent.append(node);
    }
  }
}
function render(){ensureChannels();const connected=state.connection==="OP",managed=canManage(),transport=socket?.readyState===WebSocket.OPEN,operating=state.operation?.state==="running";
  const availability=sampleAvailability(),tolerating=state.health==="TOLERATING",reviewing=state.connection==="REVIEW"||state.connection==="DISCOVERED";
  text("connection",!transport?"管理离线":tolerating?"容错中":availability==="stale"?"通信数据过期":connected?"已连接 · OP":reviewing?"待核对拓扑":state.connection==="CONNECTING"?"正在连接":state.connection==="FAULT"?"通信故障":"未连接");
  el("connection-item").classList.toggle("online",connected&&transport&&!tolerating&&availability!=="stale");
  el("connection-item").classList.toggle("offline",!transport||(!connected&&!reviewing&&state.connection!=="CONNECTING"&&availability!=="stale"));
  el("connection-item").classList.toggle("connecting",transport&&(reviewing||state.connection==="CONNECTING"||tolerating||availability==="stale"));
  renderBusSelector();document.querySelector('[href^="/api/diagnostics/export"]').href=busUrl("/api/diagnostics/export");text("station-count",connected||reviewing?(state.devices?.length||state.discovery?.devices?.length||0)+" 从站":"— 从站");text("tcp-count","TCP "+(state.bridge?.cards||[]).reduce((n,c)=>n+c.connections,0));
  text("management-state",!transport?"管理离线":managed?"本页管理":"本页只读");const manager=el("management-button");manager.disabled=!!managed||!transport||claimPending;manager.classList.toggle("is-manager",!!managed);manager.setAttribute("aria-label",managed?"本页管理，AO 写权限独立授权":transport?"本页只读，点击切换管理到本页":"管理离线");manager.title=managed?"本页拥有管理身份；AO 写权限仍按通道独立授权":"点击取得管理身份，原管理页会转为只读";
  el("refresh").disabled=!transport||!!pending;el("adapters").disabled=!managed||!!pending||operating;
  if(state.interface&&![...el("adapters").options].some(o=>o.value===state.interface))el("adapters").add(new Option("当前接口 · "+(state.nic?.items?.find(i=>i.interface===state.interface)?.name||state.interface),state.interface));
  if(!switchingBus&&!adapterEdited&&!selectedAdapter)selectedAdapter=state.interface||settingsPanel.config?.hardware.interface||"";
  if(!switchingBus&&selectedAdapter&&[...el("adapters").options].some(o=>o.value===selectedAdapter))el("adapters").value=selectedAdapter;
  if(settingsPanel.config){
    const saved=settingsPanel.config.hardware.interface;
    const name=[...el("adapters").options].find(option=>option.value===saved)?.dataset.name||state.nic?.items?.find(item=>item.interface===saved)?.name;
    text("saved-adapter",saved?"已保存网卡："+(name?name+" · ":"")+saved:"尚未保存网卡");
  }
  const selected=el("adapters").value;el("retry").disabled=!managed||!!pending||operating||!selected||(connected&&selected===state.interface);el("disconnect").disabled=!managed||!!pending||operating||["DISCONNECTED",undefined].includes(state.connection);el("retry").classList.toggle("selected",connected&&selected===state.interface);el("disconnect").classList.toggle("selected",state.connection==="DISCONNECTED");
  text("operation",operating?state.operation.message:"");el("operation").hidden=!operating;
  if(state.operation?.state==="failed"&&state.operation.id!==lastOperationError){lastOperationError=state.operation.id;showMessage(state.operation.message,true);}
  el("global-zero").disabled=!hasManagement();el("scan").disabled=!managed||!!pending||operating||!selected||connected;
  el("export").href=busUrl("/api/recording");
  const owners=state.output_owners||[],free=owners.some(x=>x==="locked");el("arm").disabled=!managed||!state.ready||!free||!!pending;el("record").disabled=!managed||(!connected&&!state.recording)||!!pending;text("record",state.recording?"停止记录":"开始记录");el("export").hidden=!state.export;
  const sample=availability==="live"?lastSample:null;
  const catalog=state.channels||settingsPanel.config?.topology.channels||{},profiles=currentChannelProfiles();
  const reports=inputReports(catalog,sample,availability);
  renderTopology(reports,availability);
  channelCards.forEach((card,index)=>{const output=index<aoCount,i=output?index:index-aoCount,value=output?sample?.ao?.[i]:sample?.ai?.[i],source=catalog[output?"ao":"ai"][i],profile=profiles[source.id];
    const readingStatus=output?channelStatus(sample&&{value,valid:sample.ao_valid??Number.isFinite(value)},availability):reports.get(source.id).status;
    card.querySelector(".reading").textContent=readingStatus.kind==="normal"?format(value,3," V"):"—";
    card.querySelector("strong").textContent=channelDisplayName(source,profiles);
    card.querySelector(".channel-origin").textContent=channelOrigin(source,currentBusName());
    paintChannelStatus(card.querySelector(".channel-state"),output?{kind:readingStatus.kind,label:readingStatus.label+" · "+ownerLabel(owners[i])}:readingStatus);
    const engineering=output?sample?.ao_engineering?.[i]:sample?.engineering?.[i];card.querySelector(".engineering-reading").textContent=profile?.engineering?.enabled&&readingStatus.kind==="normal"?format(engineering,3," "+profile.engineering.unit):"";
    if(output){card.querySelector(".arm-channel").disabled=!managed||!state.ready||owners[i]!=="locked"||!!pending;card.querySelector(".lock-channel").disabled=!managed||owners[i]!=="web"||!!pending;renderGenerator(card.querySelector("form"),i);}
  });
  for(const {card,source} of typedCards){
    const value=typedSample(sample,source);
    card.querySelector("strong").textContent=channelDisplayName(source,profiles);
    card.querySelector(".channel-origin").textContent=channelOrigin(source,currentBusName());
    card.querySelector(".reading").textContent=typedReading(value,source,availability);
    paintChannelStatus(card.querySelector(".channel-state"),reports.get(source.id).status);
    card.querySelector(".typed-extra").textContent=typedMeasurements(value,availability);
  }
  const alarmCount=[...reports.values()].filter(row=>row.status.kind==="alarm").length;
  text("alarm-count",alarmCount?String(alarmCount):"");renderDiagnostics(reports,availability);bridgePanel.render(state,!!pending,settingsPanel.config);settingsPanel.render({...state,currentSample:sample,sampleAvailability:availability});const dirty=settingsPanel.store.dirty||bridgePanel.dirty;text("config-warning",dirty?"有未应用修改":"");el("config-warning").hidden=!dirty;
}
async function refresh(){try{const response=await fetch("/api/adapters",{signal:AbortSignal.timeout(10000)}),data=await response.json();if(!response.ok)throw Error(data.detail);const select=el("adapters"),selected=selectedAdapter??(state.interface||select.value||settingsPanel.config?.hardware.interface);select.replaceChildren(new Option(data.items.length?"请选择专用有线网卡":"未发现物理有线网卡",""));for(const item of data.items){const option=new Option([item.name,item.status==="Up"?"链路已连接":"链路未连接",item.speed,!item.interface?"Npcap 不可用":""].filter(Boolean).join(" · "),item.interface||"");option.dataset.name=item.name;option.disabled=item.status!=="Up"||!item.interface;select.add(option);if(item.interface===selected)option.selected=true;}if(data.error)showMessage(data.error,true);}catch(error){showMessage(error.message,true);}render();}
async function requestSetting(action,args={}){const requestBusId=selectedBusId;if(switchingBus&&action!=="zero")throw Error("正在切换总线，请等待当前总线加载完成");if(!(action==="zero"?hasManagement():canManage()))throw Error("本页为只读，请先切换管理到本页");const response=await fetch("/api/commands",{method:"POST",headers:{"content-type":"application/json","x-viewer-session":token},body:JSON.stringify({id:crypto.randomUUID(),sequence:nextRequestSequence(),action,args:{...args,bus_id:requestBusId,connection_epoch:state.connection_epoch??state.session}}),signal:AbortSignal.timeout(action==="apply_settings"?45000:18000)});const data=await response.json();if(!response.ok||!data.ok){const error=Error(typeof data.detail==="string"?data.detail:data.detail?.message||data.error||"命令失败");error.paths=data.detail?.paths||[];throw error;}if(data.result){const resultState={...busStates.get(requestBusId),...data.result};busStates.set(requestBusId,resultState);if(requestBusId===selectedBusId)state=resultState;}
if(data.buses)busList=data.buses;return data;}
async function command(action,args={}){if(!(action==="zero"?hasManagement():canManage())||pending&&action!=="zero")return;if(action==="zero")commandEpoch++;const epoch=commandEpoch;pending++;render();try{const data=await requestSetting(action,args);if(epoch!==commandEpoch)return;const messages={zero:"已确认全路零目标并锁定",connect:"正在连接所选接口",scan:"已完成从站扫描",confirm_topology:"拓扑已确认，可建立零输出连接",disconnect:"接口已断开",arm:"网页控制权限已更新",lock_channel:"本通道已清零并锁定",set_output:"输出目标已应用",wave:"波形已启动",stop_wave:"已停波并清零",record_start:"已开始记录",record_stop:"记录已停止",bridge_start:"已开始监听",bridge_stop:bridgeStopSummary(data),bridge_authorize:"已允许 TCP 控制本卡输出"};if(action==="zero"&&data.bus_results){
      const results=data.bus_results.map(result=>{
        const name=busList.find(bus=>bus.id===result.bus_id)?.name||result.bus_id;
        return name+" · "+(result.ok?(result.zero||"已撤销输出权限，零值回执未知"):"输出状态无法确认"+(result.error?"（"+result.error+"）":""));
      });
      showMessage(results.join("；"),data.bus_results.some(result=>!result.ok));
    }else if(messages[action])showMessage(messages[action]);return data;}catch(error){if(epoch!==commandEpoch)return;if(action==="bridge_save")throw error;showMessage(error.name==="TimeoutError"?"请求超时，请查看后台操作状态后重试。":error.message,true);}finally{pending--;render();}}
el("refresh").onclick=refresh;el("adapters").onchange=()=>{selectedAdapter=el("adapters").value;adapterEdited=true;render();};el("scan").onclick=()=>command("scan",{interface:el("adapters").value});el("confirm-topology").onclick=async()=>{if(await command("confirm_topology",{fingerprint:state.discovery?.fingerprint||state.fingerprint}))await settingsPanel.load();};el("retry").onclick=async()=>{const result=await command("connect",{interface:el("adapters").value});if(result){adapterEdited=false;selectedAdapter=el("adapters").value;}};el("disconnect").onclick=()=>command("disconnect");
el("management-button").onclick=()=>{if(!canManage())commandClaim();};
async function commandClaim(){if(!token||claimPending)return;claimPending=true;render();try{const response=await fetch("/api/commands",{method:"POST",headers:{"content-type":"application/json","x-viewer-session":token},body:JSON.stringify({id:crypto.randomUUID(),sequence:nextRequestSequence(),action:"claim",args:{takeover:true}}),signal:AbortSignal.timeout(5000)});const data=await response.json();if(!response.ok||!data.ok)throw Error(typeof data.detail==="string"?data.detail:data.error||"管理身份切换失败");state=data.result;render();}catch(error){showMessage(error.message,true);}finally{claimPending=false;render();}}
el("global-zero").onclick=()=>command("zero");el("arm").onclick=()=>command("arm",{channel_ids:(state.channels?.ao||[]).filter((_,i)=>state.output_owners?.[i]==="locked").map(c=>c.id)});el("record").onclick=()=>command(state.recording?"record_stop":"record_start");
el("zoom-in").onclick=()=>charts.zoom(.5);el("zoom-out").onclick=()=>charts.zoom(2);el("follow").onclick=()=>charts.follow();
function sameConnection(a,b){
  return a?.bus_id===b?.bus_id&&a?.run_id===b?.run_id&&a?.connection_epoch===b?.connection_epoch&&a?.session===b?.session;
}
function sameStatusScope(a,b){return sameConnection(a,b)&&a?.config_revision===b?.config_revision;}
async function completePageStatus(){
  const id=selectedBusId,entry=pageStatus.get(id),transport=socket,sessionToken=token;
  if(!entry?.url||!sessionToken||switchingBus||statusRequest||performance.now()<entry.retryAt)return;
  const request=new AbortController();statusRequest=request;
  const current=()=>socket===transport&&token===sessionToken&&selectedBusId===id&&pageStatus.get(id)===entry&&statusRequest===request;
  try{
    const response=await fetch(entry.url,{headers:{"x-viewer-session":sessionToken},cache:"no-store",
      signal:AbortSignal.any([request.signal,AbortSignal.timeout(10000)])});
    if(!response.ok)throw Error(response.status===413?"当前总线状态超过网页读取上限":"当前总线完整状态读取失败");
    const snapshot=await response.json();
    if(current()&&sameStatusScope(snapshot,entry.partial)){
      entry.details=snapshot;
      state={...snapshot,...entry.partial,status_pending:false};busStates.set(id,state);
      render();
    }
  }catch(error){
    if(current()&&!entry.details&&!entry.reported){entry.reported=true;showMessage(error.message,true);}
  }finally{
    entry.retryAt=performance.now()+3000;
    if(statusRequest===request)statusRequest=null;
  }
}
function acceptPacket(packet){
  if(packet.buses)busList=packet.buses;
  if(packet.status?.buses)busList=packet.status.buses;
  const id=packet.bus_id||packet.status?.bus_id||selectedBusId||busList[0]?.id;
  if(id&&id!==selectedBusId&&(packet.kind==="hello"||!selectedBusId)){
    if(selectedBusId&&settingsPanel.config)selectBusView(id);
    else{
      selectedBusId=id;
      try{sessionStorage.setItem("viewer-bus",id);}catch{}
    }
  }
  let status=packet.status,incoming=[];
  if(packet.status&&id){
    const previous=busStates.get(id);
    status={...status,bus_id:id,viewer_drops:packet.viewer_drops??status.viewer_drops};
    if(previous&&!sameConnection(previous,status)){busSamples.delete(id);sampleReceivedAt.delete(id);}
    const prior=pageStatus.get(id);
    if(packet.status_incremental&&previous&&sameStatusScope(previous,status)){
      if(prior)prior.partial={...prior.partial,...status};
      status={...previous,...status};
    }else if(packet.status_complete===false){
      const entry=prior?.url===packet.status_url&&sameStatusScope(prior.partial,status)?prior:{url:packet.status_url,retryAt:0};
      entry.partial=status;
      pageStatus.set(id,entry);
      status={...entry.details,...status,status_pending:!entry.details};
    }else pageStatus.delete(id);
    busStates.set(id,status);
  }
  if(packet.samples?.length&&id){
    let samples=busSamples.get(id)||[];
    const last=samples.at(-1);
    incoming=packet.samples.filter(s=>sameConnection(s,status||busStates.get(id))&&(!last||s.seq>last.seq));
    if(incoming.length){
      sampleReceivedAt.set(id,performance.now());
      samples.push(...incoming);
      const cutoff=samples.at(-1).time_ns-HISTORY_SECONDS*1e9;
      samples=samples.filter(s=>s.time_ns>=cutoff);
      busSamples.set(id,samples);
    }
  }
  if(id===selectedBusId){
    if(status&&!sameConnection(state,status)){lastSample=null;channelLayout="";}
    state=status||state;
    if(packet.controller!=null)state.controller=packet.controller;
    lastSample=busSamples.get(id)?.at(-1)||null;
    ensureChannels();
    if(incoming.length)charts.append(incoming);
    completePageStatus();
  }else if(packet.status?.buses||packet.buses){
    state={...state,buses:busList};
  }
  render();
}
function connectWebSocket(){
  let resume="";
  try{resume=sessionStorage.getItem("viewer-session")||"";}catch{}
  const transport=socket=new WebSocket("ws://"+location.host+"/ws?resume="+encodeURIComponent(resume)+(selectedBusId?"&bus_id="+encodeURIComponent(selectedBusId):""));
  transport.onmessage=event=>{
    try{
      if(socket!==transport)return;
      lastFrame=performance.now();
      const packet=JSON.parse(event.data);
      if(packet.kind==="hello"){
        token=packet.token;
        try{sessionStorage.setItem("viewer-session",token);}catch{}
        acceptPacket(packet);
        refresh();
        if(!settingsPanel.config)settingsPanel.load();
      }else acceptPacket(packet);
    }catch(error){showMessage("页面状态处理失败："+error.message,true);}
  };
  transport.onclose=()=>{
    if(socket!==transport)return;
    statusRequest?.abort();statusRequest=null;pageStatus.clear();
    token=null;render();setTimeout(connectWebSocket,1000);
  };
  transport.onerror=()=>{};
}
setInterval(()=>{
  if(socket?.readyState===WebSocket.OPEN){if(token&&performance.now()-lastFrame>3000)socket.close();else socket.send("heartbeat");}
  if(settingsPanel.state.sampleAvailability!==sampleAvailability())render();
},500);
const tooltip=el("tooltip");function showTip(node){tooltip.textContent=node.dataset.help;tooltip.hidden=false;const r=node.getBoundingClientRect();tooltip.style.left=Math.max(8,Math.min(innerWidth-340,r.left))+"px";tooltip.style.top=Math.min(innerHeight-160,r.bottom+8)+"px";node.setAttribute("aria-describedby","tooltip");}
document.addEventListener("mouseover",e=>{if(e.target.closest(".info"))showTip(e.target.closest(".info"));});document.addEventListener("mouseout",e=>{if(e.target.closest(".info"))tooltip.hidden=true;});document.addEventListener("focusin",e=>{if(e.target.closest(".info"))showTip(e.target.closest(".info"));});document.addEventListener("focusout",()=>tooltip.hidden=true);document.addEventListener("click",e=>{if(e.target.closest(".info")){e.preventDefault();showTip(e.target.closest(".info"));}else tooltip.hidden=true;});
window.addEventListener("pagehide",()=>{if(socket?.readyState===WebSocket.OPEN)socket.send("pagehide");});
selectPage(location.hash.slice(1));connectWebSocket();

document.addEventListener("keydown",event=>{if(event.key==="Escape")tooltip.hidden=true;});
