// 隔离 HTTP/WS 数据的真实浏览器回归，不连接实机。
// 运行 node tests/browser/multibus-fixture.cjs，使用已有 .tooling/edge 测试依赖。
const {chromium}=require('../../.tooling/edge/node_modules/playwright-core');
const fs=require('node:fs/promises'),path=require('node:path'),assert=require('node:assert/strict');
const root=path.resolve(__dirname,'../..');
function configuration(bus){
 const devices=[{module_id:bus+'c1',station_id:bus+'s1',station_index:1,position:1,name:'EK1100'},{module_id:bus+'m1',station_id:bus+'s1',station_index:1,position:2,name:'EL3104'},{module_id:bus+'m2',station_id:bus+'s1',station_index:1,position:3,name:'EL4134'},{module_id:bus+'c2',station_id:bus+'s2',station_index:2,position:4,name:'EK1100'},{module_id:bus+'m3',station_id:bus+'s2',station_index:2,position:5,name:'EL3104'},{module_id:bus+'m4',station_id:bus+'s2',station_index:2,position:6,name:'EL4134'},{module_id:bus+'m5',station_id:bus+'s2',station_index:2,position:7,name:'EL5152'},{module_id:bus+'m6',station_id:bus+'s2',station_index:2,position:8,name:'EL3202'}].map(d=>({...d,label:'总线 '+bus+'／耦合器 '+d.station_index+'／'+d.name,state:'0x08',al_status:'0x0000'}));
 const catalog={ai:[],ao:[],typed:[]},modules={},channels={};
 for(const device of devices){
  const kind={EL3104:'ai',EL4134:'ao',EL5152:'counter',EL3202:'temperature'}[device.name];if(!kind)continue;
  modules[device.module_id]=device.name==='EL3104'?{filter:'off'}:device.name==='EL4134'?{watchdog_ms:600}:device.name==='EL5152'?{counter_modes:['encoder','encoder']}:{sensor_types:[0,0],wire_modes:[0,0],filter:0};
  for(let i=1;i<=(['ai','ao'].includes(kind)?4:2);i++){const channel={id:device.module_id+':'+kind+i,module_id:device.module_id,station_id:device.station_id,station_index:device.station_index,slave_position:device.position,module:device.name,channel:i,kind,unit:kind==='counter'?'count':kind==='temperature'?'°C':'V',label:device.label+'／'+kind.toUpperCase()+i};catalog[['ai','ao'].includes(kind)?kind:'typed'].push(channel);if(['ai','ao'].includes(kind))channels[channel.id]={name:'',calibration:{enabled:false,gain:1,offset:0},engineering:{enabled:false,unit:'',voltage1:0,value1:0,voltage2:10,value2:100},measurements:[]};}
 }
 for(const c of catalog.typed)channels[c.id]={name:''};
 return {version:4,revision:1,bus_id:bus,hardware:{interface:'nic-'+bus,period_ms:10,sync:'current',receive_timeout_us:2000},faults:{consecutive:10,duration_ms:500,auto_reconnect:true,web_wait_ms:5000,policies:{bus:{},web:{},tcp:{}}},startup:{auto_connect:false,open_browser:true,minimized:false,login:false},modules,channels,topology:{devices,channels:catalog,fingerprint:bus},bridge:{version:1,fingerprint:bus,cards:[]}};
}
const configs={a:configuration('a'),b:configuration('b')};
configs.b.hardware.interface='';
const buses=Object.keys(configs).map(id=>({id,name:'总线 '+id,connection:'OP'}));
function status(id){const c=configs[id];return{bus_id:id,buses,controller:true,connection:c.hardware.interface?'OP':'DISCONNECTED',ready:!!c.hardware.interface,health:'NORMAL',session:1,connection_epoch:1,seq:1,interface:c.hardware.interface,period_ms:10,config_revision:c.revision,channel_profiles:c.channels,channels:c.topology.channels,devices:c.topology.devices,topology:c.topology,fingerprint:id,output_owners:Array(8).fill('locked'),targets:Array(8).fill(0),bridge:{cards:[],config:c.bridge},parameter_readback:{connected:true,values:{}},hardware_details:[],wkc:9,expected_wkc:9};}
function sample(id,seq){return{seq,session:1,time_ns:1e9+seq*1e7,ao:Array(8).fill(0),ai:Array(8).fill(0),flags:Array(8).fill({}),valid:Array(8).fill(true),typed:configs[id].topology.channels.typed.map(c=>({channel_id:c.id,kind:c.kind,unit:c.unit,value:c.kind==='counter'?123:null,valid:c.kind==='counter',flags:c.kind==='counter'?{}:{error:true}}))};}
(async()=>{
 const browser=await chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless:true});
 const page=await browser.newPage({viewport:{width:1500,height:1000}}),errors=[],commands=[];
 let configHold=null,adapterHold=null,adapterArrived,failConfig=false;
 page.setDefaultTimeout(7000);page.on('pageerror',e=>{errors.push(e.message);console.error('PAGE ERROR',e.message)});
 await page.route('http://127.0.0.1:18888/**',async route=>{
  const url=new URL(route.request().url()),id=url.searchParams.get('bus_id')||'a';let data;
  if(url.pathname==='/api/config'&&id==='b'&&failConfig)return route.fulfill({status:503,json:{detail:'测试配置暂不可用'}});
  if(url.pathname==='/api/config'&&id==='b'&&configHold)await configHold.promise;
  if(url.pathname==='/api/adapters'&&adapterHold){adapterArrived?.();await adapterHold.promise;}
  if(url.pathname==='/api/config')data={config:configs[id],buses,selected_bus_id:id,document:{version:4,buses:Object.values(configs)},path:'fixture',login:{supported:false}};
  else if(url.pathname==='/api/status')data=status(id);
  else if(url.pathname==='/api/adapters')data={items:[{name:'接口 A',interface:'nic-a',status:'Up',speed:'100 Mbps'},{name:'接口 B',interface:'nic-b',status:'Up',speed:'100 Mbps'}]};
  else if(url.pathname==='/api/bridge/network')data={addresses:['127.0.0.1']};
  else if(url.pathname==='/api/events')data={events:[],generation:'g',error:''};
  else if(url.pathname==='/api/diagnostics/history')data={rows:[]};
  else if(url.pathname==='/api/commands'){const body=route.request().postDataJSON();commands.push(body);data={ok:true,result:status(body.args.bus_id||'a'),config:configs[body.args.bus_id||'a']};if(body.action==='preview_settings')data.plan={mode:body.args.changes.every(c=>c.path.at(-1)==='name')?'live':'reconnect',changes:body.args.changes,noop:false};
   if(body.action==='apply_settings'){const c=configs[body.args.bus_id];for(const change of body.args.changes){let target=c;for(const key of change.path.slice(0,-1))target=target[key];target[change.path.at(-1)]=change.value;}c.revision++;data.config=c;data.result=status(body.args.bus_id);}}
  else{const file=path.join(root,'viewer/static',url.pathname==='/'?'index.html':url.pathname.replace('/static/',''));try{const body=await fs.readFile(file);return route.fulfill({body,contentType:file.endsWith('.js')?'text/javascript':file.endsWith('.css')?'text/css':file.endsWith('.png')?'image/png':'text/html'});}catch{return route.fulfill({status:404,body:''});}}
  return route.fulfill({json:data});
 });
 await page.addInitScript(()=>{window.WebSocket=class{static OPEN=1;readyState=1;constructor(){window.__fakeSocket=this;}send(){}close(){}};});
 await page.goto('http://127.0.0.1:18888/');
 await page.evaluate(packet=>window.__fakeSocket.onmessage({data:JSON.stringify(packet)}),{kind:'hello',token:'fixture',bus_id:'a',status:status('a'),samples:[sample('a',1)]});
 await page.waitForSelector('#module-tabs [role=tab]',{state:'attached'});
 assert.equal(await page.locator('.station-group').count(),2);
 await page.waitForFunction(()=>[...document.querySelectorAll('#topology img')].every(i=>i.complete&&i.naturalWidth>0));
 assert.equal(await page.locator('#topology img').count(),8);
 assert.ok(await page.evaluate(()=>[...document.querySelectorAll('#module-tabs [role=tab]')].every(tab=>{
  const panel=document.getElementById(tab.getAttribute('aria-controls'));
  const cards=[...document.querySelectorAll('.channel-profile')].filter(c=>c.dataset.module===tab.dataset.module);
  return panel?.getAttribute('role')==='tabpanel'&&cards.every(c=>panel.contains(c));
 })));

 assert.match(await page.locator('#devices').textContent(),/通信正常 · 2 路通道报警/);
 await page.click('[data-page=calibration]');await page.click('[data-module=am5][role=tab]');
 const nameRow=page.locator('[data-path="channels/am5:counter1/name"]');
 await nameRow.locator('input').fill('主轴计数');
 await page.waitForFunction(()=>!document.querySelector('[data-path="channels/am5:counter1/name"] button.apply-setting').disabled);
 await nameRow.locator('button.apply-setting').click();
 await page.waitForFunction(()=>settingsPanel.config.channels['am5:counter1'].name==='主轴计数');
 const nameApply=commands.find(c=>c.action==='apply_settings'&&c.args.changes[0].path.at(-1)==='name');
 assert.equal(nameApply.args.changes[0].path[1],'am5:counter1');
 await page.click('[data-page=control]');
 assert.match(await page.locator('#typed-inputs').textContent(),/主轴计数/);
 assert.match(await page.locator('#typed-inputs').textContent(),/纵轴 \/ 计数/);
 assert.equal(await page.locator('#typed-inputs .plot-empty:visible').count(),2);

 await page.click('[data-page=calibration]');await page.click('[data-module=am6][role=tab]');
 assert.equal(await page.locator('.typed-profile:not([hidden])').count(),2);
 await page.selectOption('[data-path="modules/am6/sensor_types/0"] select','2');
 let releaseConfig,releaseAdapters;
 configHold={promise:new Promise(resolve=>releaseConfig=resolve)};
 adapterHold={promise:new Promise(resolve=>releaseAdapters=resolve)};
 const adaptersRequested=new Promise(resolve=>adapterArrived=resolve);
 await page.selectOption('#bus-select','b');
 const duringConfig=await page.evaluate(async()=>{
  let blocked=false;try{await requestSetting('connect',{interface:'nic-a'});}catch(error){blocked=error.message.includes('切换总线');}
  return{blocked,selected:document.querySelector('#adapters').value,buttons:['retry','scan','disconnect','arm'].map(id=>document.getElementById(id).disabled)};
 });
 assert.equal(duringConfig.blocked,true);assert.equal(duringConfig.selected,'');assert.ok(duringConfig.buttons.every(Boolean));
 releaseConfig();configHold=null;await adaptersRequested;
 assert.ok(await page.evaluate(()=>switchingBus&&document.querySelector('#retry').disabled&&document.querySelector('#adapters').value===''));
 releaseAdapters();adapterHold=null;
 await page.waitForFunction(()=>!switchingBus&&document.querySelector('[data-module=bm6]'));
 assert.equal(await page.locator('#adapters').inputValue(),'');assert.equal(await page.locator('#retry').isDisabled(),true);
 await page.selectOption('#bus-select','a');await page.waitForFunction(()=>document.querySelector('[data-path="modules/am6/sensor_types/0"] select')?.value==='2');
 await page.click('[data-page=control]');assert.equal(await page.locator('#typed-inputs .chart-card').count(),4);
 assert.equal(await page.locator('#typed-inputs .reading').nth(2).textContent(),'—');
 await page.click('[data-page=calibration]');await page.click('[data-module=am5][role=tab]');
 await page.locator('.typed-profile:not([hidden]) .typed-control input').first().fill('1024');
 await page.locator('.typed-profile:not([hidden]) .typed-control button[type=submit]').first().click();
 await page.waitForFunction(()=>document.querySelector('.typed-profile:not([hidden])').textContent.includes('已获设备确认'));
 const preset=commands.find(c=>c.action==='encoder_preset');assert.equal(preset.args.channel_id,'am5:counter1');assert.equal(preset.args.bus_id,'a');assert.equal(preset.args.connection_epoch,1);
 await page.click('[data-page=bridge]');await page.click('#bridge-add');await page.selectOption('[data-field="协议类型"]','extended');
 assert.equal(await page.locator('.typed-mappings input').count(),4);
 await page.locator('.typed-mappings input').first().check();
 await page.selectOption('#bus-select','b');await page.waitForFunction(()=>document.querySelector('#bridge-tabs [role=tab]')===null);
 await page.selectOption('#bus-select','a');await page.waitForFunction(()=>!switchingBus);await page.waitForSelector('.typed-mappings input');assert.equal(await page.locator('.typed-mappings input').first().isChecked(),true);
 failConfig=true;await page.selectOption('#bus-select','b');
 await page.waitForFunction(()=>!switchingBus);
 assert.equal(await page.locator('#adapters').inputValue(),'');assert.equal(await page.locator('#retry').isDisabled(),true);
 failConfig=false;await page.selectOption('#bus-select','a');await page.waitForFunction(()=>!switchingBus);
 assert.equal(await page.locator('#adapters').inputValue(),'nic-a');
 await page.setViewportSize({width:390,height:844});assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),390);
 await page.focus('[data-page=diagnostics]');
 await page.waitForFunction(()=>{
  const bar=document.querySelector('.main-nav').getBoundingClientRect();
  const button=document.activeElement.getBoundingClientRect();
  return button.left>=bar.left&&button.right<=bar.right;
 });

 await page.setViewportSize({width:1500,height:1000});await page.click('[data-page=control]');
 const large=sample('a',100);large.typed[0].value=2147483647;large.typed[1].value=-2147483648;large.typed[2]={...large.typed[2],value:23.4,valid:true,flags:{},resolution:.1};
 await page.evaluate(packet=>window.__fakeSocket.onmessage({data:JSON.stringify(packet)}),{bus_id:'a',status:status('a'),samples:[large]});
 await page.waitForFunction(()=>document.querySelector('#typed-inputs').textContent.includes('2147483647'));
 assert.match(await page.locator('#typed-inputs').textContent(),/23.4 °C/);
 await page.click('[data-page=calibration]');await page.click('[data-module=am5][role=tab]');
 const image=page.locator('#module-tabs [data-module=am5] img');
 await image.evaluate(i=>i.src='/static/images/modules/missing-product.png');
 await page.waitForFunction(()=>document.querySelector('#module-tabs [data-module=am5]').textContent.includes('暂无产品图'));
 await page.evaluate(packet=>window.__fakeSocket.onmessage({data:JSON.stringify(packet)}),{bus_id:'a',status:{...status('a'),connection:'DISCONNECTED',ready:false},samples:[]});
 await page.waitForFunction(()=>[...document.querySelectorAll('.typed-profile:not([hidden]) .typed-value')].every(n=>n.textContent==='—'));
 assert.deepEqual(errors,[]);console.log(JSON.stringify({passed:true,commands:commands.length,errors}));
 await browser.close();
})().catch(e=>{console.error(e);process.exit(1)});
