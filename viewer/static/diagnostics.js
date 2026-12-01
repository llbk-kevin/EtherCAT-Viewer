"use strict";
function diagnosticDeviceName(device){return device?.label||[device?.position?"从站 "+device.position:"",device?.name].filter(Boolean).join(" · ")||"未知模块";}
const escLabels={
  invalid_frame:"无效帧",rx_error:"接收错误",forwarded_rx_error:"转发错误",lost_link:"链路中断",
  processing_unit_error:"EtherCAT 处理单元错误",pdi0_error:"PDI 接口错误",
  process_data_watchdog:"过程数据看门狗超时",pdi0_watchdog:"PDI 看门狗超时"
};
function escCounterText(counter){
  const label=escLabels[counter.name]||counter.name;
  if(counter.value==null){
    const reason={unsupported:"未实现",unconfigured:"未配置",unknown:"支持状态未知"}[counter.availability]||"读数未知";
    return label+" "+reason;
  }
  let change="首次读数";
  if(counter.saturated)change="已饱和，后续增量未知"+(counter.minimum_delta>0?"，至少增加 "+counter.minimum_delta:"");
  else if(counter.reset_suspected)change="读数下降，可能已复位，增量未知";
  else if(counter.delta!=null)change=counter.delta?"增加 "+counter.delta:"无变化";
  const previous=counter.previous!=null?"，上次 "+counter.previous:"";
  return label+" "+counter.value+"（"+change+previous+"）";
}
function escReadTime(ns){return Number.isFinite(ns)?"主机单调时间 "+(ns/1e9).toFixed(3)+" s":"";}
function escDiagnosticLines(slave){
  const lines=[],metadata=slave.fields!=null;
  const labels={errors:"端口及处理单元错误",lost_link:"链路中断计数",watchdog:"看门狗"};
  for(const [block,label] of Object.entries(labels)){
    const field=slave.fields?.[block],counters=slave.counter_changes?.[block]||[];
    if(metadata&&counters.length&&typeof counters[0].name==="string"&&(!field?.status||field.status==="ok")){
      const times=[escReadTime(field?.time_ns),escReadTime(counters[0]?.previous_ns)].filter(Boolean);
      lines.push(label+(times.length?" · 本次 "+times[0]+(times[1]?"，上次 "+times[1]:""):""));
      const ports=new Map();
      for(const counter of counters){
        const group=counter.port==null?"从站":"端口 "+counter.port;
        if(!ports.has(group))ports.set(group,[]);
        ports.get(group).push(escCounterText(counter));
      }
      for(const [group,items] of ports)lines.push(group+" · "+items.join("，"));
    }else if(metadata){
      const reason={deferred:"周期预算不足",pending:"等待本轮读取",unavailable:"从站状态未知",error:"读取失败"}[field?.status]||"尚无有效回读";
      lines.push(label+" · "+reason+(field?.last_success_ns!=null?"，上次成功于"+escReadTime(field.last_success_ns):""));
    }else{
      const raw=slave[block];
      if(!raw){lines.push(label+" · 读数未知");continue;}
      const reading=index=>{
        const value=raw[index],change=slave.counter_changes?.[block]?.[index];
        if(value==null)return "未知";
        if(value===255)return "255（达到饱和值，后续增量未知）";
        if(change?.reset)return value+"（读数下降，可能已复位）";
        return String(value);
      };
      if(block==="errors"){
        for(let port=0;port<4;port++)lines.push("端口 "+port+" · 无效帧 "+reading(2*port)+"，接收错误 "+reading(2*port+1)+"，转发错误 "+reading(8+port));
        lines.push("EtherCAT 处理单元错误 "+reading(12)+"，PDI 接口错误 "+reading(13));
      }else if(block==="lost_link")lines.push(label+" · "+raw.map((_,p)=>"端口 "+p+"："+reading(p)).join("，"));
      else lines.push("过程数据看门狗超时 "+reading(2)+"，PDI 看门狗超时 "+reading(3));
    }
  }
  const wd=slave.process_data_watchdog_status??(slave.watchdog?.length?((slave.watchdog[0]&1)?"active_or_disabled":"expired"):null);
  lines.push("过程数据看门狗状态 · "+({expired:"已超时",active_or_disabled:"运行中或已禁用"}[wd]||"未知"));
  if(!metadata)lines.push("历史原始回读，记录未核实端口与寄存器的支持状态。");
  return lines;
}
function renderEscDevices(parent,snapshot,devices=[]){
  const retained=new Map([...parent.querySelectorAll("details")].map(box=>[box.dataset.position,box]));
  if(!snapshot?.slaves?.length){parent.textContent="暂无从站诊断回读。";return;}
  if(!retained.size)parent.replaceChildren();
  for(const slave of snapshot?.slaves||[]){
    const id=String(slave.position);
    let box=retained.get(id);
    if(!box){
      box=document.createElement("details");box.dataset.position=id;
      box.append(document.createElement("summary"),document.createElement("div"));parent.append(box);
    }
    retained.delete(id);
    const title=diagnosticDeviceName(devices.find(d=>d.position===slave.position)||slave);
    if(box.firstChild.textContent!==title)box.firstChild.textContent=title;
    box.ontoggle=()=>{
      if(!box.open)return;
      const lines=escDiagnosticLines(slave),key=lines.join("\n");
      if(box.lastChild.dataset.text===key)return;
      box.lastChild.dataset.text=key;
      box.lastChild.replaceChildren(...lines.map(line=>{const p=document.createElement("p");p.className="muted";p.textContent=line;return p;}));
    };
    if(box.open)box.ontoggle();
  }
  for(const box of retained.values())box.remove();
}

const fragmentLabels={complete:"片段完整",missing:"片段有缺失",incomplete:"片段未完成",expired:"片段已过期",collecting:"故障后片段采集中"};
function faultFragmentData(event){
  const source=[...(event.before?.rows||[]),...(event.after?.rows||[])].sort((a,b)=>a[0]-b[0]);
  const seen=new Set(),rows=[];
  for(const row of source){
    const key=JSON.stringify(row[10]!=null?["cycle",...row.slice(6,11)]:["point",...row]);
    if(!seen.has(key)){seen.add(key);rows.push(row);}
  }
  const coverage=event.coverage,ranges=coverage?.missing_ranges||[],schedule=coverage?.schedule_gaps||[],data=[[],[],[],[],[]];
  const entireSequence=coverage?.received_cycles===rows.filter(row=>row[10]!=null).length;
  let previous=null,gapIndex=0,scheduleIndex=0,displayed=0;
  function gap(x){data[0].push(x/1000);for(let i=1;i<5;i++)data[i].push(null);}
  for(const row of rows){
    // 后端先对原始周期判断断点，再抽稀。空行只有横坐标，无周期身份。
    if(row[10]==null&&row.slice(1,6).every(v=>v==null)){gap(row[0]);previous=null;continue;}
    if(previous){
      const different=previous.slice(6,10).some((v,i)=>v!==row[i+6]);
      const left=previous[10],right=row[10],sequenced=left!=null&&right!=null;
      while(sequenced&&gapIndex<ranges.length&&ranges[gapIndex][1]<=left)gapIndex++;
      const reportedGap=sequenced&&gapIndex<ranges.length&&ranges[gapIndex][0]<right&&ranges[gapIndex][1]>left;
      while(sequenced&&scheduleIndex<schedule.length&&schedule[scheduleIndex].next_cycle_seq<=left)scheduleIndex++;
      const skipped=sequenced&&scheduleIndex<schedule.length&&schedule[scheduleIndex].previous_cycle_seq<right&&schedule[scheduleIndex].next_cycle_seq>left;
      const slotCounterRose=row.length>=21&&previous.length>=21&&row[19]!=null&&previous[19]!=null&&row[19]>previous[19];
      const period=Math.max(previous[3]||0,row[3]||0);
      // interval_ms 来自该周期的实际相邻发送间隔，显示点间距会受抽稀影响。
      if(different||reportedGap||skipped||slotCounterRose||sequenced&&entireSequence&&right>left+1||period>0&&row[1]>period*1.5)gap((previous[0]+row[0])/2);
    }
    data[0].push(row[0]/1000);data[1].push(row[1]);data[2].push(row[1]==null||row[3]==null?null:row[1]-row[3]);
    data[3].push(row[2]);data[4].push(row[4]);previous=row;displayed++;
  }
  const parts=[fragmentLabels[event.fragment_state]||"历史片段"];
  if(coverage){
    parts.push(coverage.expected_cycles==null?"应有周期数未知":"应有 "+coverage.expected_cycles+" 周期",
               coverage.received_cycles==null?"实收周期数未知":"实收 "+coverage.received_cycles+" 周期");
    if(coverage.known_missing_cycles>0){
      const list=ranges.slice(0,3).map(([a,b])=>a===b?String(a):a+"–"+b);
      parts.push("已确认缺失 "+coverage.known_missing_cycles+" 周期"+(list.length?"（序号 "+list.join("、")+(ranges.length>list.length?" 等":"")+"）":""));
    }
    if(coverage.schedule_status){
      parts.push("应有计划时隙 "+(coverage.expected_scheduled_slots??"未知"));
      if(coverage.missed_scheduled_slots!=null)parts.push("调度漏期 "+coverage.missed_scheduled_slots+" 个时隙");
      else parts.push("调度漏期总数未知"+(coverage.known_missed_scheduled_slots>0?"，已证实 "+coverage.known_missed_scheduled_slots+" 个时隙":""));
    }
    if(coverage.anchor_present===false)parts.push("未取得故障锚点周期");
    if(coverage.left_covered===false||coverage.right_covered===false)parts.push("窗口边界尚未覆盖完整");
  }else parts.push("历史记录未保存原始周期覆盖数");
  parts.push(displayed+" 个显示样本");
  if(rows.length)parts.push(new Date(rows[0][0]).toLocaleTimeString()+" 至 "+new Date(rows.at(-1)[0]).toLocaleTimeString());
  return {data,caption:parts.join(" · ")};
}
function parameterEventLines(event){
  const parameter=event.parameter;if(!parameter)return[];
  const path=String(parameter.path||""),parts=path.split("/"),moduleId=parts[1];
  const device=(event.devices||[]).find(d=>(d.module_id||d.id)===moduleId);
  let key=parts[0]==="modules"?parts[2]:parts[0]==="hardware"?parts[1]:parts[0]==="faults"?"policy":parts.at(-1);
  const labels={filter:"输入滤波",watchdog_ms:"硬件看门狗",sync:"同步模式",sensor_types:"探头类型",wire_modes:"接线制",counter_modes:"计数工作模式",policy:"失联策略",period_ms:"通信周期",receive_timeout_us:"收包超时"};
  const sensors=["Pt100","Ni100","Pt1000","Pt500","Pt200","Ni1000","Ni1000 TK5000","Ni120"];
  const tables={sensor_types:sensors,wire_modes:["两线","三线"],counter_modes:{encoder:"增量编码器",counter:"加减计数"},sync:{current:"保留设备模式",freerun:"自由运行",sm:"帧同步",dc:"DC 分布式时钟"}};
  const format=value=>{if(value==null)return"未知";if(Array.isArray(value))return value.map(format).join(" / ");if(typeof value==="object")return({zero:"归零",hold:"保持",value:"指定电压",continue:"继续任务"}[value.action]||JSON.stringify(value))+(value.action==="value"?" "+value.voltage+" V":"");return tables[key]?.[value]??String(value);};
  const channel=parts[0]==="modules"&&/^\d+$/.test(parts[3]||"")?"通道 "+(Number(parts[3])+1):"";
  const origin=device?diagnosticDeviceName(device):path;
  return [[origin,channel,labels[key]||"参数 "+key,"期望："+format(event.expected)].filter(Boolean).join(" · "),parameter.error?"读取失败："+parameter.error+"；最后成功值："+format(parameter.last_success_value)+(parameter.last_success_ns?"（单调时钟 "+(parameter.last_success_ns/1e9).toFixed(3)+" 秒）":"（尚无成功记录）"):"实际回读："+format(parameter.value)];
}
class DiagnosticCharts {
  constructor(visible){this.visible=visible;this.rows=new Map();this.generation=null;this.requestEpoch=0;this.clearing=false;this.emptyMessage="";this.width=30;this.end=null;this.plots=[];this.busy=false;this.events=[];
    for(const[id,label,color]of[["interval-chart","间隔",traceColors[0]],["jitter-chart","偏差",traceColors[1]],["roundtrip-chart","耗时",traceColors[2]],["wkc-chart","WKC",traceColors[3]]]){
      const box=document.getElementById(id);const plot=new uPlot({width:Math.max(1,box.clientWidth),height:170,legend:{show:false},scales:{x:{time:true}},axes:[{stroke:"#354b64",values:(_u,values)=>values.map(v=>new Date(v*1000).toLocaleTimeString("zh-CN",{hour12:false})),grid:{stroke:"#e7edf4"}},{stroke:"#354b64",size:55,grid:{stroke:"#e7edf4"}}],series:[{},{label,stroke:color,width:1.5,spanGaps:false}],cursor:{drag:{x:true,y:false,setScale:false,dist:6}},hooks:{setSelect:[u=>{if(u.select.width<6)return;const a=u.posToVal(u.select.left,"x"),b=u.posToVal(u.select.left+u.select.width,"x");u.setSelect({left:0,top:0,width:0,height:0},false);this.width=Math.max(.05,b-a);this.end=b;this.update();}],draw:[u=>{const ctx=u.ctx;ctx.save();ctx.strokeStyle="#bc706780";for(const e of this.events){const x=u.valToPos(e.time_ms/1000,"x",true);if(x>=u.bbox.left&&x<=u.bbox.left+u.bbox.width){ctx.beginPath();ctx.moveTo(x,u.bbox.top);ctx.lineTo(x,u.bbox.top+u.bbox.height);ctx.stroke();}}ctx.restore();}]}},[[],[]],box);
      plot.over.addEventListener("wheel",e=>{e.preventDefault();const fraction=(e.clientX-plot.over.getBoundingClientRect().left)/Math.max(1,plot.over.clientWidth);this.zoom(e.deltaY<0?.8:1.25,fraction);},{passive:false});
      plot.over.addEventListener("dblclick",()=>this.follow());new ResizeObserver(()=>{if(box.clientWidth)plot.setSize({width:box.clientWidth,height:170});}).observe(box);this.plots.push(plot);
    }
    document.getElementById("diag-zoom-in").onclick=()=>this.zoom(.5);document.getElementById("diag-zoom-out").onclick=()=>this.zoom(2);document.getElementById("diag-follow").onclick=()=>this.follow();
    this.escPanel=document.createElement("details");this.escPanel.className="panel";
    const escTitle=document.createElement("summary");escTitle.textContent="从站硬件错误计数";
    this.escValues=document.createElement("div");this.escOffline=document.createElement("p");this.escOffline.hidden=true;
    this.escOffline.textContent="总线已离线，显示最后一次取得的诊断。";
    this.escPanel.append(escTitle,this.escOffline,this.escValues);
    document.getElementById("event-list").closest("article").before(this.escPanel);
    this.escPanel.ontoggle=()=>this.updateEsc();
    document.getElementById("event-filter").onchange=()=>this.renderEvents();document.getElementById("clear-diagnostics").onclick=()=>this.clear();setInterval(()=>{document.getElementById("clear-diagnostics").disabled=!canManage()||this.clearing;this.update();},1000);
  }
  updateEsc(){
    if(!this.escPanel.open)return;
    const snapshot=state.diagnostic,key=JSON.stringify([state.bus_id,state.connection_epoch,state.connection,snapshot?.started_ns,snapshot?.time_ns,snapshot?.pending]);
    if(key===this.escKey)return;this.escKey=key;
    if(this.escBus!==state.bus_id){this.escBus=state.bus_id;this.escValues.replaceChildren();}
    renderEscDevices(this.escValues,snapshot,state.devices||[]);
    this.escOffline.hidden=state.connection==="OP"||!snapshot?.slaves?.length;
  }
  follow(){this.end=null;this.width=30;this.update();}
  zoom(factor,anchor=.5){const end=this.end??Date.now()/1000,point=end-this.width+this.width*anchor;this.width=Math.max(.05,Math.min(1800,this.width*factor));this.end=point+this.width*(1-anchor);this.update();}
  async update(){if(!this.visible()||this.busy)return;this.busy=true;const epoch=this.requestEpoch;try{this.updateEsc();const end=this.end??Date.now()/1000,start=end-this.width;
      const response=await fetch(busUrl('/api/diagnostics/history?start='+start*1000+'&end='+end*1000+'&limit=4000'));if(!response.ok)throw Error("诊断历史读取失败");const data=await response.json();
      const x=data.rows.map(r=>r[0]/1000),ys=[data.rows.map(r=>r[1]),data.rows.map(r=>r[1]==null?null:r[1]-r[3]),data.rows.map(r=>r[2]),data.rows.map(r=>r[4])];
      this.plots.forEach((u,i)=>u.batch(()=>{u.setData([x,ys[i]],false);u.setScale("x",{min:start,max:end});u.setScale("y",{min:null,max:null});}));
      document.getElementById("diag-window").textContent=this.width.toFixed(this.width<1?2:0)+" 秒 · "+(this.end===null?"实时":"历史");
      const events=await fetch(busUrl("/api/events")).then(r=>r.json());if(epoch!==this.requestEpoch)return;if(this.generation!==events.generation){this.requestEpoch++;this.resetEvents();this.generation=events.generation;}this.events=events.events;this.renderEvents();document.getElementById("journal-error").textContent=events.error||"";
    }catch(error){document.getElementById("journal-error").textContent=error.message;}finally{this.busy=false;}}
  resetEvents(){for(const row of this.rows.values())row.clip?.destroy();this.rows.clear();this.events=[];document.getElementById("event-list").replaceChildren();}
  async clear(){
    if(this.clearing||!canManage())return;
    const dialog=document.getElementById("clear-diagnostics-dialog");if(dialog.open)return;dialog.returnValue="cancel";const confirmation=new Promise(resolve=>dialog.addEventListener("close",()=>resolve(dialog.returnValue==="clear"),{once:true}));dialog.showModal();if(!await confirmation||!canManage())return;
    this.clearing=true;this.requestEpoch++;document.getElementById("clear-diagnostics").disabled=true;
    try{const result=await requestSetting("clear_diagnostics");this.requestEpoch++;this.resetEvents();this.generation=result.diagnostics.generation;this.emptyMessage="诊断日志已清空。随后发生的新事件会继续记录。";document.getElementById("event-list").textContent=this.emptyMessage;document.getElementById("journal-error").textContent="";}
    catch(error){document.getElementById("journal-error").textContent="清空失败："+error.message+"；请重新读取确认。";}
    finally{this.clearing=false;document.getElementById("clear-diagnostics").disabled=!canManage();}
  }
  renderEvents(){
    const parent=document.getElementById("event-list"),filter=document.getElementById("event-filter").value;
    const retained=this.events.slice(-100),ids=new Set(retained.map(e=>e.event_id));
    for(const[id,row]of this.rows)if(!ids.has(id)){row.clip?.destroy();row.element.remove();this.rows.delete(id);}
    const wanted=retained.filter(e=>!filter||e.category===filter).reverse();
    if(!wanted.length){if(!parent.querySelector(".event"))parent.textContent=!this.events.length&&this.emptyMessage?this.emptyMessage:"当前分类暂无事件。";else for(const row of this.rows.values())row.element.hidden=true;return;}
    if(!parent.querySelector(".event"))parent.replaceChildren();
    for(const row of this.rows.values())row.element.hidden=true;
    for(let i=0;i<wanted.length;i++){
      const event=wanted[i];let row=this.rows.get(event.event_id);
      if(!row){const element=document.createElement("details"),summary=document.createElement("summary"),body=document.createElement("div");element.className="event severity-"+event.severity;element.dataset.eventId=event.event_id;element.append(summary,body);row={element,summary,body,event,loadedRevision:null,loading:false,clip:null};this.rows.set(event.event_id,row);element.addEventListener("toggle",()=>{if(element.open){this.load(row);row.clip?.resize();}});}
      row.event=event;row.element.hidden=false;row.summary.textContent=new Date(event.time_ms).toLocaleTimeString()+" · "+({connection:"连接",runtime:"运行",alarm:"报警",control:"控制"}[event.category]||event.category)+" · "+event.message+(fragmentLabels[event.fragment_state]?" · "+fragmentLabels[event.fragment_state]:"");
      if(parent.children[i]!==row.element)parent.insertBefore(row.element,parent.children[i]||null);
      if(row.element.open)this.load(row);
    }
  }
  async load(row,force=false){
    if(row.loading||!force&&row.loadedRevision===row.event.revision)return;
    const epoch=this.requestEpoch,generation=this.generation,revision=row.event.revision;row.loading=true;
    if(!row.loadedRevision)row.body.textContent="正在加载事件详情…";
    try{const response=await fetch(busUrl("/api/events/"+encodeURIComponent(row.event.event_id)+"?generation="+encodeURIComponent(generation)),{signal:AbortSignal.timeout(10000)});const result=await response.json();if(!response.ok)throw Error(result.detail||"读取失败");if(epoch!==this.requestEpoch||result.generation!==this.generation)return;
      const event=result.event;row.loadedRevision=revision;
      if(!row.content){row.body.replaceChildren();row.content=document.createElement("div");row.body.append(row.content);}row.content.replaceChildren();
      const line=(text)=>{if(!text)return;const p=document.createElement("p");p.className="muted";p.textContent=text;row.content.append(p);};
      line(event.time+" · "+(event.wkc!=null?"WKC "+event.wkc+" / "+event.expected_wkc:""));
      line(event.nic?.items?.map(i=>i.name+" "+(i.status==="Up"?"链路正常":"链路断开")+" "+i.speed).join("；"));
      line(event.devices?.map(d=>diagnosticDeviceName(d)+" "+({"0x08":"运行 OP","0x04":"安全运行 SAFEOP","0x02":"预运行 PREOP","0x01":"初始化 INIT"}[d.state]||d.state)).join(" → "));
      for(const text of parameterEventLines(event))line(text);
      if(event.diagnostic?.slaves?.length){
        row.esc??=document.createElement("div");row.content.append(row.esc);
        renderEscDevices(row.esc,event.diagnostic,event.devices||[]);
      }
      line(event.reason);line(event.related?"原记录关联说明："+event.related:"");
      if(event.before||event.after||event.fragment_state!=="none"){
        if(!row.clip){row.clip=new FaultFragment(row.body);}
        row.clip.update(event);
      }
    }catch(error){if(epoch!==this.requestEpoch)return;row.body.replaceChildren();row.content=null;row.clip?.destroy();row.clip=null;const p=document.createElement("p"),retry=document.createElement("button");p.textContent="事件详情加载失败："+error.message;retry.textContent="重试加载";retry.onclick=()=>this.load(row,true);row.body.append(p,retry);}
    finally{row.loading=false;}
  }
}

class FaultFragment {
  constructor(parent){this.box=document.createElement("section");this.box.className="fault-fragment";this.caption=document.createElement("p");this.controls=document.createElement("div");this.controls.className="toolbar";this.grid=document.createElement("div");this.grid.className="fault-fragment-grid";this.box.append(this.caption,this.controls,this.grid);parent.append(this.box);this.plots=[];this.window=null;
    const reset=document.createElement("button");reset.textContent="显示完整片段";reset.onclick=()=>{this.window=null;this.draw();};this.controls.append(reset);
    for(const[label,color]of[["实际周期 / ms",traceColors[0]],["周期偏差 / ms",traceColors[1]],["收发耗时 / ms",traceColors[2]],["WKC",traceColors[3]]]){const box=document.createElement("div"),title=document.createElement("p"),target=document.createElement("div");title.textContent=label;box.append(title,target);this.grid.append(box);const plot=new uPlot({width:Math.max(200,target.clientWidth),height:150,legend:{show:false},scales:{x:{time:true}},series:[{},{label,stroke:color,width:1.5,spanGaps:false}],axes:[{stroke:"#354b64",values:(_u,values)=>values.map(v=>new Date(v*1000).toLocaleTimeString("zh-CN",{hour12:false}))},{stroke:"#354b64",size:50}],cursor:{drag:{x:true,y:false,setScale:false,dist:6}},hooks:{setSelect:[u=>{if(u.select.width<6)return;this.window=[u.posToVal(u.select.left,"x"),u.posToVal(u.select.left+u.select.width,"x")];u.setSelect({left:0,top:0,width:0,height:0},false);this.draw();}]}},[[],[]],target);plot.over.addEventListener("wheel",e=>{e.preventDefault();if(!this.data?.[0].length)return;const [a,b]=this.window||[this.data[0][0],this.data[0].at(-1)],fraction=(e.clientX-plot.over.getBoundingClientRect().left)/Math.max(1,plot.over.clientWidth),anchor=a+(b-a)*fraction,width=Math.max(.01,(b-a)*(e.deltaY<0?.8:1.25));this.window=[anchor-width*fraction,anchor+width*(1-fraction)];this.draw();},{passive:false});this.plots.push(plot);}
    this.observer=new ResizeObserver(()=>this.resize());this.observer.observe(this.grid);
  }
  update(event){
    const {data,caption}=faultFragmentData(event);this.data=data;this.caption.textContent=caption;
    this.grid.hidden=!data[0].length;this.controls.hidden=this.grid.hidden;this.draw();
  }
  draw(){if(!this.data?.[0].length)return;this.plots.forEach((plot,i)=>plot.batch(()=>{plot.setData([this.data[0],this.data[i+1]],false);plot.setScale("x",{min:this.window?.[0]??this.data[0][0],max:this.window?.[1]??Math.max(this.data[0][0]+.001,this.data[0].at(-1))});plot.setScale("y",{min:null,max:null});}));}
  resize(){this.plots.forEach(plot=>{const width=plot.root.parentElement.clientWidth;if(width)plot.setSize({width,height:150});});}
  destroy(){this.observer.disconnect();for(const plot of this.plots)plot.destroy();this.box.remove();}
}
