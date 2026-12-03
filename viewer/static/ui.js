"use strict";
const uiIcons={
  network:'<path d="M4 8h16v12H4zM7 8V4h10v4M8 16v4m4-4v4m4-4v4"/>',
  user:'<circle cx="12" cy="8" r="3"/><path d="M5 20v-3c0-5 14-5 14 0v3"/>',
  rack:'<path d="M3 4h5v16H3zm7 0h5v16h-5zm7 0h4v16h-4"/>',
  transfer:'<path d="M3 8h17m-4-4 4 4-4 4M21 16H4m4-4-4 4 4 4"/>',
  bell:'<path d="M5 16h14l-2-4V8a5 5 0 0 0-10 0v4zm5 4h4"/>',
  // Lucide rotate-cw（ISC）；对应原图与许可保存在 vendor/lucide/。
  refresh:'<path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/>'
};
function uiIcon(name){const box=document.createElement("span");box.className="ui-icon";box.innerHTML='<svg viewBox="0 0 24 24" aria-hidden="true">'+(uiIcons[name]||uiIcons.rack)+'</svg>';return box;}
for(const box of document.querySelectorAll("[data-icon]"))box.replaceChildren(uiIcon(box.dataset.icon));
function infoButton(help){const b=document.createElement("button");b.type="button";b.className="info";b.textContent="i";b.dataset.help=help;b.setAttribute("aria-label","查看说明");return b;}
for(const button of document.querySelectorAll(".info[data-help]")){const text=button.parentElement.textContent.replace(/\s*i\s*$/,"").trim();button.setAttribute("aria-label","查看"+text+"说明");}
function moduleIdentity(position,name){return "s"+position+":"+name;}
function bridgeStopSummary(data){
  const receipts=data.card_stops||(data.card_stop?[data.card_stop]:[]);
  const zero=new Set(),unaffected=new Set();
  for(const receipt of receipts.filter(Boolean)){
    for(const id of receipt.zero_confirmed||[])zero.add(id);
    for(const item of receipt.unaffected||[])unaffected.add(item.channel_id);
  }
  return "已停止监听"+(zero.size?"；"+zero.size+" 路零目标已获回执":"")+
    (unaffected.size?"；"+unaffected.size+" 路由其他控制方保持":"");
}
const modulePresentation={
  EK1100:{image:"ek1100.png",description:"EtherCAT 耦合器"},
  EL3104:{image:"el3104.png",description:"4 路电压输入"},
  EL4134:{image:"el4134.png",description:"4 路电压输出"},
  EL5152:{image:"el5152.png",description:"2 路增量编码器 / 计数输入"},
  EL3202:{image:"el3202.png",description:"2 路热电阻温度输入"}
};
function modulePicture(name){
  const fallback=()=>{const box=document.createElement("span");box.className="module-picture picture-fallback";box.textContent="暂无产品图";return box;};
  const file=modulePresentation[name]?.image;
  if(!file)return fallback();
  const image=document.createElement("img");image.className="module-picture";image.alt=name+" 产品图";
  image.onerror=()=>image.replaceWith(fallback());
  image.src="/static/images/modules/"+file;return image;
}
function channelDisplayName(source,profiles={}){
  const name=profiles?.[source.id]?.name;
  if(name)return name;
  const kind={counter:"计数 ",temperature:"温度 ",frequency:"频率 ",period:"脉冲周期 ",ai:"AI",ao:"AO"}[source.kind];
  return kind?kind+source.channel:source.label||source.id;
}
function channelOrigin(source,busName){
  const label=source.label||[source.station_index&&"耦合器 "+source.station_index,source.module,source.id.split(":").at(-1)].filter(Boolean).join(" / ");
  const parts=label.split(/\s*[/／]\s*/);
  if(busName&&parts[0]!==busName)parts.unshift(busName);
  return parts.join(" / ");
}
function unitDisplay(unit){return unit==="count"?"计数":unit||"";}
const channelAlarms={underrange:"欠量程",overrange:"超量程",error:"通道错误",sync_error:"同步错误",invalid:"数据无效",open_circuit:"探头断线",overflow:"计数溢出",underflow:"计数下溢"};
function channelStatus(value,availability="live"){
  if(availability==="offline")return {kind:"offline",label:"离线"};
  if(availability==="stale")return {kind:"stale",label:"数据过期 · 等待新样本"};
  if(availability==="waiting"||!value)return {kind:"waiting",label:"等待数据"};
  const flags=value.flags||{},alarms=Object.keys(channelAlarms).filter(key=>flags[key]).map(key=>channelAlarms[key]);
  if(!alarms.length&&(flags.status&0x6043))alarms.push("模块状态异常");
  if(!alarms.length&&(value.valid===false||(Object.hasOwn(value,"value")&&!Number.isFinite(value.value))))alarms.push("读数无效");
  if(alarms.length)return {kind:"alarm",label:"报警 · "+alarms.join("、")};
  return value.valid===true?{kind:"normal",label:value.kind==="counter"?"正常 · 计数数据有效":"正常"}:{kind:"waiting",label:"等待数据"};
}
function paintChannelStatus(node,status){
  node.dataset.status=status.kind;node.textContent=status.label;
}
function typedStatus(value,availability){return channelStatus(value,availability).label;}
function typedReading(value,source,availability="live"){
  if(!value||!Number.isFinite(value.value)||channelStatus(value,availability).kind!=="normal")return "—";
  const digits=source.kind==="counter"?0:source.kind==="temperature"?(value.resolution===0.01?2:1):3;
  return value.value.toFixed(digits)+" "+unitDisplay(value.unit||source.unit);
}
function pulsePeriod(ns){
  if(!Number.isFinite(ns))return "—";
  const [scale,unit]=ns>=1e9?[1e9,"s"]:ns>=1e6?[1e6,"ms"]:ns>=1e3?[1e3,"μs"]:[1,"ns"];
  return Number((ns/scale).toFixed(3))+" "+unit;
}
function typedMeasurements(value,availability="live"){
  if(value?.kind!=="counter"||channelStatus(value,availability).kind!=="normal")return "";
  const parts=[];
  if(Object.hasOwn(value,"period_ns"))parts.push("脉冲周期 "+pulsePeriod(value.period_ns));
  if(Object.hasOwn(value,"frequency_hz"))parts.push("频率 "+(Number.isFinite(value.frequency_hz)?Number(value.frequency_hz.toFixed(3))+" Hz":"—"));
  for(const phase of ["a","b"]){const level=value.flags?.["input_"+phase];if(typeof level==="boolean")parts.push(phase.toUpperCase()+" "+(level?"高":"低"));}
  if(value.flags?.extrapolation_stall)parts.push("脉冲外推停滞");
  if(value.value===0)parts.push("计数为 0，请核对输入脉冲");
  return parts.join(" · ");
}
const encoderSignalHelp="A、B 表示采样时两路输入的电平。脉冲周期是输入信号相邻脉冲的间隔，主站通信周期见通信诊断。计数为 0 时，请让编码器转动并观察计数与 A/B 电平变化，以确认接线和信号。";
function encoderSignalInfo(){
  const help=infoButton(encoderSignalHelp);
  help.setAttribute("aria-label","查看计数、A/B 电平与脉冲周期说明");return help;
}
function revealInStrip(strip,item){if(!strip||!item||!strip.getClientRects().length)return;const a=strip.getBoundingClientRect(),b=item.getBoundingClientRect();if(b.left<a.left+4)strip.scrollLeft+=b.left-a.left-4;else if(b.right>a.right-4)strip.scrollLeft+=b.right-a.right+4;}
function wireTabKeys(parent){parent.onkeydown=event=>{const current=event.target.closest('[role="tab"]');if(!current)return;const tabs=[...parent.querySelectorAll('[role="tab"]')],index=tabs.indexOf(current);let next;
  if(event.key==="ArrowRight")next=(index+1)%tabs.length;else if(event.key==="ArrowLeft")next=(index+tabs.length-1)%tabs.length;else if(event.key==="Home")next=0;else if(event.key==="End")next=tabs.length-1;else return;
  event.preventDefault();tabs[next].click();document.getElementById(tabs[next].id)?.focus();
};}
class Notifications{
  constructor(){this.items=[];this.active=new Map();this.next=0;const button=document.getElementById("notification-toggle"),panel=document.getElementById("notification-history");
    button.setAttribute("popovertarget",panel.id);button.setAttribute("aria-label","查看通知历史");
    panel.addEventListener("beforetoggle",event=>{if(event.newState==="open")this.placeHistory();});
    panel.addEventListener("toggle",event=>{button.setAttribute("aria-expanded",String(event.newState==="open"));if(event.newState==="open"){this.items.forEach(i=>i.read=true);this.history();}});
    document.getElementById("notification-history-close").onclick=()=>{panel.hidePopover();button.focus();};
    const reposition=()=>{if(panel.matches(":popover-open"))this.placeHistory();};window.addEventListener("resize",reposition);window.addEventListener("scroll",reposition,true);
  }
  placeHistory(){const panel=document.getElementById("notification-history"),button=document.getElementById("notification-toggle"),nav=document.querySelector(".main-nav");let top=Math.max(12,button.getBoundingClientRect().bottom+10,nav.getBoundingClientRect().bottom+10);
    for(const zero of document.querySelectorAll(".global-zero")){const r=zero.getBoundingClientRect();if(r.width&&r.bottom>0&&r.top<innerHeight)top=Math.max(top,r.bottom+10);}
    panel.style.top=Math.min(top,innerHeight-100)+"px";panel.style.maxHeight=Math.max(80,innerHeight-top-12)+"px";
  }
  show(message,error=false){if(!message)return;const key=(error?"error":"success")+message;let record=this.active.get(key);
    if(record){record.count++;record.time=Date.now();record.text.textContent=message+"（"+record.count+" 次）";this.history();return;}
    record={id:++this.next,message,error,count:1,time:Date.now(),read:false};this.items.push(record);if(this.items.length>100)this.items.shift();
    const node=document.createElement("div");node.className="notification "+(error?"notification-error":"notification-success");node.setAttribute("role",error?"alert":"status");
    const mark=document.createElement("span");mark.className="notification-mark";mark.textContent=error?"!":"✓";
    const text=document.createElement("span");text.textContent=message;const close=document.createElement("button");close.type="button";close.className="notification-close";close.setAttribute("aria-label","关闭通知");close.textContent="×";
    const remove=()=>{node.remove();this.active.delete(key);};close.onclick=remove;node.append(mark,text,close);document.getElementById("notifications").append(node);
    record.node=node;record.text=text;this.active.set(key,record);if(!error)setTimeout(remove,4000);this.history();
  }
  history(){const badge=document.getElementById("notification-count"),unread=this.items.filter(i=>!i.read).length;badge.textContent=String(unread);badge.hidden=!unread;const parent=document.getElementById("notification-items");parent.replaceChildren();
    for(const i of this.items.slice(-30).reverse()){const row=document.createElement("p");row.className=i.error?"notification-error-text":"";row.textContent=new Date(i.time).toLocaleTimeString()+" · "+i.message+(i.count>1?"（"+i.count+" 次）":"");parent.append(row);}if(!parent.children.length)parent.textContent="暂无通知";
  }
}
function ethercatStateText(value){
  if(value===null||value===undefined||value==="")return "状态未回读";
  const state=Number(value);
  if(!Number.isInteger(state)||state<0)return "状态无法解析";
  const label={1:"初始化 INIT",2:"预运行 PREOP",3:"引导 BOOT",4:"安全运行 SAFEOP",8:"运行 OP"}[state&15]||"未知状态";
  return label+((state&16)?" · 错误标志":"");
}
