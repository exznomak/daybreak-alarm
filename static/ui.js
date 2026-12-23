"use strict";
const $ = (id) => document.getElementById(id);
let config, savedConfig, serverStatus, noticeTimer, dirty = false, lastConfigRefresh=0, editRevision=0;
let plugsBusy=false, plugState;
let autoOffBusy=false, autoOffState;
let savePromise=null, controlBusy=false, pollBusy=false, runIntent=0, pendingRun=null, undoProfile=null;
let lampDraft = new Set(), lampRows = [], lampDirty = false, lampsBusy = false;

function message(text, error = false) {
  $("message").textContent = text; $("message").hidden = false;
  $("message").classList.toggle("error", error);
  clearTimeout(noticeTimer); noticeTimer = setTimeout(() => $("message").hidden = true, error ? 9000 : 3500);
}
async function api(path, method = "GET", data) {
  const controller=new AbortController(), timeout=setTimeout(()=>controller.abort(),method==="GET"?10000:60000);
  let response;
  try{response=await fetch("/api/" + path, {method, signal:controller.signal, headers: {"Content-Type": "application/json"}, body: data === undefined ? undefined : JSON.stringify(data)});}
  finally{clearTimeout(timeout);}
  const value = await response.json();
  if (!response.ok) throw Error(value.error || "The controller could not complete this action.");
  return value;
}
// No Save button: every change saves itself shortly after the last edit
// (a slider drag or several quick taps become one save).
let saveTimer=null;
const SAVE_DELAY=600;
function changed() { editRevision++;dirty = true; $("save-state").textContent = "Saving…"; renderDirty(); draw(); saveSoon(); }
function saveSoon(delay=SAVE_DELAY) { clearTimeout(saveTimer); saveTimer=setTimeout(autoSave,delay); }
async function autoSave() {
  saveTimer=null;
  if(!dirty)return;
  if(savePromise){saveSoon();return;}
  try{await save();if(dirty)saveSoon();}
  catch(error){message("Not saved: "+error.message+" · trying again",true);saveSoon(5000);}
}
function renderDirty() {
  document.body.classList.toggle("dirty",dirty);
}
function renderRunControls() {
  // While a run is active or about to start (e.g. a test waiting on its save) the test buttons give way to
  // "<kind> running · N%" and Stop.
  const active=lampActivity()||controlBusy||Boolean(pendingRun);
  $("test-buttons").hidden=active;$("running").hidden=!active;
  if(active){
    const s=serverStatus||{},what=s.kind==="scheduled"?"Sunrise":s.kind==="test"?"Test":"Starting";
    $("run-state").textContent=s.status==="recovering"?what+" · reconnecting lamps":lampActivity()?what+" running · "+Math.round((s.progress||0)*100)+"%":"Starting…";
  }
}
// ---- Sunrise curve: brightness (how bright it looks, 0–100) and colour (K) over the run.
// Mirrors curves.py; the controller turns the same numbers into lamp commands.
const KELVIN_MIN=600,KELVIN_MAX=6500,WHITE_MIN=2500,COLOR_OUTPUT=.4,MAX_POINTS=8;
let presets=[],editSeries="brightness",editIndex=null,dragPoint=null;
function kelvinRgb(kelvin) {
  const t=kelvin/100;
  return [t<=66?255:329.698727446*Math.pow(t-60,-.1332047592),t<=66?99.4708025861*Math.log(t)-161.1195681661:288.1221695283*Math.pow(t-60,-.0755148492),t>=66?255:t<=19?0:138.5177312231*Math.log(t-10)-305.0447927307].map(x=>Math.round(Math.max(0,Math.min(255,x))));
}
function curveValue(positions,values,p) {
  const widths=positions.slice(1).map((v,i)=>v-positions[i]),slopes=values.slice(1).map((v,i)=>(v-values[i])/widths[i]);
  const end=(h0,h1,m0,m1)=>{let v=((2*h0+h1)*m0-h0*m1)/(h0+h1);if(v*m0<=0)return 0;if(m0*m1<=0&&Math.abs(v)>Math.abs(3*m0))return 3*m0;return v;};
  let derivatives;
  if(values.length===2)derivatives=[slopes[0],slopes[0]];
  else{
    derivatives=[end(widths[0],widths[1],slopes[0],slopes[1])];
    for(let i=1;i<values.length-1;i++){const before=slopes[i-1],after=slopes[i];if(before*after<=0)derivatives.push(0);else{const w1=2*widths[i]+widths[i-1],w2=widths[i]+2*widths[i-1];derivatives.push((w1+w2)/(w1/before+w2/after));}}
    const last=widths.length-1;derivatives.push(end(widths[last],widths[last-1],slopes[last],slopes[last-1]));
  }
  let i=widths.length-1;for(let n=0;n<widths.length;n++)if(positions[n]<=p&&p<=positions[n+1]){i=n;break;}
  const t=(p-positions[i])/widths[i],t2=t*t,t3=t2*t;
  const value=(2*t3-3*t2+1)*values[i]+(t3-2*t2+t)*widths[i]*derivatives[i]+(-2*t3+3*t2)*values[i+1]+(t3-t2)*widths[i]*derivatives[i+1];
  return Math.max(Math.min(values[i],values[i+1]),Math.min(Math.max(values[i],values[i+1]),value));
}
// Colour mode below 2500 K: deep red to the peach that matches the bulbs' 2500 K white (curves.py WARM_PATH).
const WARM=["#ff1400","#ff3000","#ff6000","#ff8c16","#ffb14b","#ffca83","#ffdda8"].map(c=>[1,3,5].map(i=>parseInt(c.slice(i,i+2),16)));
function colorRgb(kelvin){
  const f=Math.max(0,Math.min(1,(kelvin-KELVIN_MIN)/(WHITE_MIN-KELVIN_MIN)))*(WARM.length-1),i=Math.min(WARM.length-2,Math.floor(f)),mix=f-i;
  return WARM[i].map((a,n)=>Math.round(a+(WARM[i+1][n]-a)*mix));
}
const lightFromPerceived=level=>level<=0?0:level>8?Math.pow((level+16)/116,3):level/903.3;
function seriesAt(name,p){const pts=config.curve[name];return curveValue(pts.map(x=>x[0]),pts.map(x=>x[1]),p);}
const levelAt=p=>seriesAt("brightness",p)*config.max_brightness/100;
const kelvinAt=p=>Math.max(KELVIN_MIN,seriesAt("kelvin",p)*(1-.3*config.warmth/100));
function sample(progress) {
  const p=Math.max(0,Math.min(1,progress)),light=lightFromPerceived(levelAt(p)),kelvin=kelvinAt(p);
  if(kelvin<WHITE_MIN&&light<=COLOR_OUTPUT)return {brightness:Math.max(1,Math.min(100,Math.round(100*light/COLOR_OUTPUT))),kind:"color",rgb:colorRgb(kelvin),kelvin:Math.round(kelvin)};
  const white=Math.max(WHITE_MIN,Math.min(KELVIN_MAX,Math.round(kelvin)));
  return {brightness:Math.max(1,Math.min(100,Math.round(100*light))),kind:"white",rgb:kelvinRgb(white),kelvin:white};
}
function framePreview(frame) {
  document.documentElement.style.setProperty("--sun-color",frame.rgb.join(","));
  $("sun").style.opacity = .25 + .75 * Math.sqrt(frame.brightness/100);
  $("preview-label").textContent = (frame.kind === "white" ? frame.kelvin + " K white" : "Colour · " + frame.kelvin + " K") + " · " + frame.brightness + "%";
}
function timeLabel(minutes) {
  const normalized = ((Math.round(minutes)%1440)+1440)%1440, h=Math.floor(normalized/60),m=normalized%60;
  return new Date(2000,0,1,h,m).toLocaleTimeString([],{hour:"numeric",minute:"2-digit"});
}
function gradientStops(id) {
  const grad=$(id);grad.replaceChildren();
  for(let i=0;i<=24;i++){const stop=document.createElementNS("http://www.w3.org/2000/svg","stop");stop.setAttribute("offset",i/24);stop.setAttribute("stop-color","rgb("+sample(i/24).rgb.join(",")+")");grad.append(stop);}
}
function draw() {
  if (!config) return;
  const [h,m]=config.wake_time.split(":").map(Number),wake=h*60+m;
  $("start-time").textContent="Starts "+timeLabel(wake-config.duration);
  $("finish-time").textContent="Wake "+timeLabel(wake);
  const p=Number($("preview").value)/100,seconds=Math.round(p*config.duration*60);
  $("elapsed").value=Math.floor(seconds/60)+":"+String(seconds%60).padStart(2,"0");
  framePreview(sample(p));
  gradientStops("sun-gradient");
  const points=Array.from({length:201},(_,i)=>[10+580*i/200,100-.85*levelAt(i/200)]);
  $("line").setAttribute("points",points.map(pt=>pt.join(",")).join(" "));
  $("area").setAttribute("d","M 10,100 L "+points.map(pt=>pt.join(",")).join(" L ")+" L 590,100 Z");
  $("markers").replaceChildren();
  drawEditor();
}
// ---- Curve editor (Curve tab): drag the points of one curve at a time.
const ED={x0:20,w:560,y0:206,h:190};
const kelvinY=k=>ED.y0-ED.h*Math.log(k/KELVIN_MIN)/Math.log(KELVIN_MAX/KELVIN_MIN);
const valueY=(name,v)=>name==="brightness"?ED.y0-ED.h*v/100:kelvinY(v);
function yValue(name,y){
  const f=Math.max(0,Math.min(1,(ED.y0-y)/ED.h));
  return name==="brightness"?Math.round(100*f):Math.round(KELVIN_MIN*Math.pow(KELVIN_MAX/KELVIN_MIN,f)/50)*50;
}
function svgPoint(event){const svg=$("editor"),pt=svg.createSVGPoint();pt.x=event.clientX;pt.y=event.clientY;return pt.matrixTransform(svg.getScreenCTM().inverse());}
function pointLabel(name,i){
  const [p,v]=config.curve[name][i],[h,m]=config.wake_time.split(":").map(Number),minutes=Math.round(config.duration*(1-p));
  return (name==="brightness"?"Brightness":"Colour")+" point "+(i+1)+" · "+(minutes?minutes+" min before wake-up ("+timeLabel(h*60+m-minutes)+")":"wake-up")+" · "+(name==="brightness"?v+"%":v+" K");
}
function drawEditor(){
  if(!config||!$("editor"))return;
  const line=name=>Array.from({length:121},(_,i)=>[ED.x0+ED.w*i/120,valueY(name,seriesAt(name,i/120))].map(n=>n.toFixed(1)).join(",")).join(" ");
  $("ed-brightness").setAttribute("points",line("brightness"));
  $("ed-kelvin").setAttribute("points",line("kelvin"));
  $("ed-white").setAttribute("y1",kelvinY(WHITE_MIN));$("ed-white").setAttribute("y2",kelvinY(WHITE_MIN));
  gradientStops("ed-gradient");
  $("ed-brightness").classList.toggle("active",editSeries==="brightness");$("ed-kelvin").classList.toggle("active",editSeries==="kelvin");
  const group=$("ed-handles");group.replaceChildren();
  for(const name of ["brightness","kelvin"]){
    config.curve[name].forEach(([p,v],i)=>{
      const c=document.createElementNS("http://www.w3.org/2000/svg","circle"),active=name===editSeries;
      c.setAttribute("cx",ED.x0+ED.w*p);c.setAttribute("cy",valueY(name,v));c.setAttribute("r",active?(i===editIndex?11:9):5);
      c.setAttribute("class","handle "+name+(active?" active":"")+(active&&i===editIndex?" selected":""));
      c.setAttribute("fill",name==="kelvin"?"rgb("+(v<WHITE_MIN?colorRgb(v):kelvinRgb(v)).join(",")+")":"var(--green)");
      c.addEventListener("pointerdown",event=>{
        event.preventDefault();editSeries=name;editIndex=i;dragPoint={name,i};
        try{$("editor").setPointerCapture(event.pointerId);}catch(error){/* synthetic events */}renderSeriesPick();drawEditor();
      });
      group.append(c);
    });
  }
  const pts=config.curve[editSeries];
  $("point-readout").textContent=editIndex===null||!pts[editIndex]?"Drag a point. Tap a point to select it.":pointLabel(editSeries,editIndex);
  $("add-point").disabled=pts.length>=MAX_POINTS;
  $("remove-point").hidden=editIndex===null||editIndex===0||editIndex===pts.length-1||pts.length<=2;
  if(presets.length)renderPresetState();
}
function moveDragged(event){
  if(!dragPoint)return;
  const {name,i}=dragPoint,pts=config.curve[name],loc=svgPoint(event);
  let p=pts[i][0];
  if(i>0&&i<pts.length-1)p=Math.round(Math.max(pts[i-1][0]+.02,Math.min(pts[i+1][0]-.02,(loc.x-ED.x0)/ED.w))*1000)/1000;
  pts[i]=[p,yValue(name,loc.y)];
  draw();
}
function renderSeriesPick(){
  document.querySelectorAll("#series-pick button").forEach(b=>b.setAttribute("aria-pressed",String(b.dataset.series===editSeries)));
}
function renderCurveControls(){
  $("brightness").value=config.max_brightness;$("brightness-value").textContent=config.max_brightness+"%";
  if(editIndex!==null&&editIndex>=config.curve[editSeries].length)editIndex=null;
  renderSeriesPick();draw();
}
function renderConfig() {
  $("enabled").checked=config.enabled;$("wake").value=config.wake_time;$("duration").value=config.duration;$("timezone").value=config.timezone;
  // Wake time, on/off and repeat days are set on the alarm page only.
  renderCurveControls();
}
async function save() {
  if(savePromise)return savePromise;
  const snapshot=JSON.parse(JSON.stringify(config));
  const patch=Object.fromEntries(Object.entries(snapshot).filter(([key,value])=>!savedConfig||JSON.stringify(value)!==JSON.stringify(savedConfig[key])));
  $("save-state").textContent="Saving…";
  savePromise=(async()=>{
    try{
      const returned=await api("config","PATCH",patch);
      // A focused field may have an input value that has not emitted change yet.
      const focused=document.activeElement;
      if(focused?.matches("input,select")&&focused.closest("#workspace"))focused.dispatchEvent(new Event("change",{bubbles:true}));
      // Merge the acknowledgement with edits made while this request was pending.
      const newer=Object.fromEntries(Object.entries(config).filter(([key,value])=>JSON.stringify(value)!==JSON.stringify(snapshot[key])));
      savedConfig=JSON.parse(JSON.stringify(returned));config={...returned,...newer};
      dirty=JSON.stringify(config)!==JSON.stringify(savedConfig);
      renderConfig();$("save-state").textContent=dirty?"Saving…":"All changes saved";
      return returned;
    }catch(error){dirty=true;$("save-state").textContent="Not saved · retrying";throw error;}
    finally{savePromise=null;renderDirty();}
  })();
  return savePromise;
}
async function startRun(seconds) {
  const intent=++runIntent;
  clearTimeout(saveTimer);saveTimer=null;  // save pending edits now, so the test uses them
  await save();
  if(dirty)await save();  // edits made while the first save was on its way
  if(intent!==runIntent)return;
  if(dirty){saveSoon();message("Settings are still saving. Try the test again in a moment.",true);return;}
  pendingRun=api("run","POST",seconds===undefined?{}:{seconds});
  try{await pendingRun;}finally{pendingRun=null;}
  if(intent===runIntent)message(seconds?seconds+"-second test started. Lights finish at your wake-up setting.":"Sunrise started.");
}
async function stopRun(off=false) {
  ++runIntent;
  if(pendingRun){try{await pendingRun;}catch(error){/* Stop is still attempted. */}}
  await api("stop","POST",{off});
  message(off?"Lights off.":"Stopped. Lights hold their current setting.");
}

function lampActivity() {
  return Boolean(serverStatus && ["connecting","running","recovering"].includes(serverStatus.status));
}
// Lamps that share a name and end in a number ("Bedroom 1", "Bedroom 2") are one tick box.
function lampChoices(){
  const groups=new Map();
  for(const lamp of lampRows){
    const base=lamp.name.trim().replace(/\s+\d+$/,"")||lamp.name;
    if(!groups.has(base))groups.set(base,[]);
    groups.get(base).push(lamp);
  }
  return [...groups].map(([base,lamps])=>({name:lamps.length>1?base:lamps[0].name,lamps}));
}
let lampSaveTimer=0;
function saveLampsSoon(){
  clearTimeout(lampSaveTimer);$("lamp-state").textContent="Saving…";
  lampSaveTimer=setTimeout(()=>lampWork(async()=>{
    try{const value=await api("lamps","PUT",{ips:Array.from(lampDraft)});acceptLamps(value,true);$("lamp-state").textContent="Saved.";}
    catch(error){$("lamp-state").textContent="Not saved.";message(error.message||"Could not save the lamps.",true);}
  }),700);
}
function renderLamps() {
  $("lamp-list").replaceChildren();
  const locked=lampsBusy||lampActivity();
  for(const choice of lampChoices()){
    const on=choice.lamps.filter(lamp=>lampDraft.has(lamp.ip)).length,all=on===choice.lamps.length;
    const down=choice.lamps.filter(lamp=>lamp.error||!lamp.available).length;
    const tile=document.createElement("button");tile.type="button";
    tile.className="tile"+(on?" on":"")+(on&&!all?" some":"")+(down===choice.lamps.length?" unreach":"");
    tile.setAttribute("aria-pressed",String(all));
    tile.disabled=locked||choice.lamps.every(lamp=>!lamp.available&&!lamp.selected);
    const mark=document.createElement("span");mark.className="tick";mark.setAttribute("aria-hidden","true");mark.textContent=all?"✓":on?"–":"";
    const name=document.createElement("strong");name.textContent=choice.name;
    const sub=document.createElement("span");sub.className="small"+(down?" warn":"");
    sub.textContent=down?(choice.lamps.length>1?down+" of "+choice.lamps.length+" not reachable":"Not reachable"):on&&!all?on+" of "+choice.lamps.length+" lamps":all?(choice.lamps.length>1?choice.lamps.length+" lamps · in sunrise":"In sunrise"):"Not used";
    tile.append(mark,name,sub);
    tile.addEventListener("click",()=>{const add=!all;for(const lamp of choice.lamps){if(add&&(lamp.available||lamp.selected))lampDraft.add(lamp.ip);else if(!add)lampDraft.delete(lamp.ip);}lampDirty=true;renderLamps();saveLampsSoon();});
    $("lamp-list").append(tile);
  }
  for(const id of ["scan-lamps","probe-lamp","use-lamps"]){$(id).disabled=locked;}
  $("lamp-help").textContent=lampActivity()?"Stop the sunrise or test to change lamps.":"Tap a lamp to add it to the sunrise or take it out.";
}
function remapLampDraft(previous, current, draft) {
  return new Set(Array.from(draft).flatMap(ip=>{
    const old=previous.find(row=>row.ip===ip), identity=old?.identity||{};
    if(!identity.mac&&!identity.device_id)return current.some(row=>row.ip===ip)?[ip]:[];
    const matches=current.filter(row=>{
      const found=row.identity||{};
      if(identity.mac&&found.mac)return identity.mac===found.mac;
      return Boolean(identity.device_id&&identity.device_id===found.device_id);
    });
    return matches.length===1?[matches[0].ip]:[];
  }));
}
function acceptLamps(value, reset=false) {
  $("lamp-picker").hidden=!value.supported;$("no-lamps").hidden=value.supported;
  if(reset||!lampDirty){lampDraft=new Set(value.lamps.filter(row=>row.selected).map(row=>row.ip));lampDirty=false;}
  else lampDraft=remapLampDraft(lampRows,value.lamps,lampDraft);
  lampRows=value.lamps;
  renderLamps();
}
async function lampWork(work) {
  lampsBusy=true;renderLamps();
  try { await work(); } finally {lampsBusy=false;renderLamps();}
}
async function poll() {
  if ($("workspace").hidden || document.hidden || pollBusy) return;
  pollBusy=true;
  try {
    const wasActive=lampActivity();serverStatus=await api("status");
    if(!dirty&&!savePromise&&Date.now()-lastConfigRefresh>15000&&!document.activeElement?.matches("input,select")){
      const before=editRevision;
      const latest=await api("config");
      if(!dirty&&!savePromise&&before===editRevision&&!document.activeElement?.matches("input,select")){config=latest;savedConfig=JSON.parse(JSON.stringify(latest));renderConfig();}
      lastConfigRefresh=Date.now();
    }
    if(wasActive!==lampActivity())renderLamps();
    const demo=serverStatus.backend==="demo";
    document.querySelector(".sunrise-card").hidden=serverStatus.backend==="none";
    $("mode").textContent=demo?"Simulation · no real lights":serverStatus.backend==="none"?"Sound alarm · no lamps":"Tapo lamps · local network";
    $("mode").classList.toggle("demo",demo);
    if (["running","recovering"].includes(serverStatus.status) && serverStatus.frame){$("preview").value=serverStatus.progress*100;draw();framePreview(serverStatus.frame);}
    // A lamp that stops replying shows "Not reachable" on its tile; during a run it shows here too.
    const problem=[serverStatus.error,serverStatus.recovery,serverStatus.warning,serverStatus.storage_notice,serverStatus.settings_notice,serverStatus.features_notice].filter(Boolean).join(" · ");
    $("run-error").hidden=!problem;$("run-error").textContent=problem;
    renderHistory(serverStatus);renderPlugs(serverStatus.plugs);renderAutoOff(serverStatus.auto_off);
    if(dirty&&!savePromise&&!saveTimer)saveSoon(0);  // a save that failed earlier: try again
    renderRunControls();renderDirty();
  } catch(error) { if(!$("workspace").hidden){$("run-error").textContent="Daybreak is not answering. Check the home Wi-Fi.";$("run-error").hidden=false;} } finally {pollBusy=false;}
}
async function openWorkspace() {
  // Ask for everything at once: on a phone away from home each round trip is slow.
  const [loaded,lamps]=await Promise.all([api("config"),api("lamps")]);
  config=loaded;savedConfig=JSON.parse(JSON.stringify(config));lastConfigRefresh=Date.now();
  $("loading").hidden=true;$("load-error").hidden=true;$("workspace").hidden=false;renderConfig();acceptLamps(lamps,true);
  loadPresets().catch(()=>{});
  await poll();
}
function action(id,work) {$(id).addEventListener("click",async()=>{
  const group=["test","test-short","start"], controlled=group.includes(id);
  if(controlled&&controlBusy)return;
  const buttons=controlled?group.map($):[$(id)];
  if(controlled)controlBusy=true;buttons.forEach(b=>b.disabled=true);
  renderRunControls();
  try{await work();await poll();}catch(error){message(error.message,true);}
  finally{if(controlled)controlBusy=false;buttons.forEach(b=>b.disabled=false);renderRunControls();}
});}
function selectTab(name){
  document.querySelectorAll('[role="tab"]').forEach(tab=>{
    const active=tab.dataset.tab===name;
    tab.setAttribute("aria-selected",String(active));tab.tabIndex=active?0:-1;
    $("panel-"+tab.dataset.tab).hidden=!active;
  });
  try{localStorage.setItem("daybreak-tab",name);}catch(error){/* Storage is optional. */}
}
document.querySelectorAll('[role="tab"]').forEach((tab,index,tabs)=>{
  tab.addEventListener("click",()=>selectTab(tab.dataset.tab));
  tab.addEventListener("keydown",event=>{
    const step={ArrowRight:1,ArrowLeft:-1}[event.key];if(!step)return;
    const next=tabs[(index+step+tabs.length)%tabs.length];selectTab(next.dataset.tab);next.focus();
  });
});
try{const remembered=localStorage.getItem("daybreak-tab");if(remembered&&$("panel-"+remembered))selectTab(remembered);}catch(error){/* Storage is optional. */}
["enabled","wake","duration","timezone"].forEach(id=>$(id).addEventListener("change",()=>{config.enabled=$("enabled").checked;config.wake_time=$("wake").value;config.duration=Number($("duration").value);config.timezone=$("timezone").value.trim();changed();}));
$("brightness").addEventListener("input",()=>{config.max_brightness=Number($("brightness").value);$("brightness-value").textContent=config.max_brightness+"%";changed();});
$("editor").addEventListener("pointermove",moveDragged);
for(const type of ["pointerup","pointercancel"])$("editor").addEventListener(type,()=>{if(dragPoint){dragPoint=null;changed();}});
document.querySelectorAll("#series-pick button").forEach(b=>b.addEventListener("click",()=>{editSeries=b.dataset.series;editIndex=null;renderSeriesPick();drawEditor();}));
$("add-point").addEventListener("click",()=>{
  const pts=config.curve[editSeries];if(pts.length>=MAX_POINTS)return;
  let best=0,index=0;for(let i=0;i<pts.length-1;i++){const gap=pts[i+1][0]-pts[i][0];if(gap>best){best=gap;index=i;}}
  const p=Math.round((pts[index][0]+pts[index+1][0])/2*1000)/1000,v=seriesAt(editSeries,p);
  pts.splice(index+1,0,[p,editSeries==="brightness"?Math.round(v):Math.round(v/50)*50]);editIndex=index+1;changed();
});
$("remove-point").addEventListener("click",()=>{
  const pts=config.curve[editSeries];if(editIndex===null||editIndex===0||editIndex===pts.length-1||pts.length<=2)return;
  pts.splice(editIndex,1);editIndex=null;changed();
});
$("preview").addEventListener("input",draw);
action("scan-lamps",()=>lampWork(async()=>{message("Scanning for lamps…");const value=await api("lamps/scan","POST",{});acceptLamps(value);message("Scan complete. Tick the lamps to use; it saves by itself.");}));
action("probe-lamp",()=>lampWork(async()=>{const ip=$("lamp-ip").value.trim();const model=$("lamp-model").value||null;const value=await api("lamps/probe","POST",{ip,model});acceptLamps(value);lampDraft.add(ip);lampDirty=true;$("lamp-ip").value="";message("Lamp found and added.");saveLampsSoon();}));
action("use-lamps",()=>lampWork(async()=>{const value=await api("lamps","PUT",{ips:Array.from(lampDraft)});acceptLamps(value,true);message("Selected lamps connected and saved.");}));
action("test",()=>startRun(120));
action("test-short",()=>startRun(30));
action("start",()=>startRun());
action("stop",()=>stopRun());
action("off",()=>stopRun(true));
function profileValue(){return JSON.parse(JSON.stringify({duration:config.duration,curve:config.curve,max_brightness:config.max_brightness,warmth:config.warmth}));}
async function loadPresets(){
  presets=(await api("presets")).presets;
  $("presets").replaceChildren(...presets.map(row=>{const b=document.createElement("button");b.type="button";b.dataset.preset=row.id;
    const name=document.createElement("strong"),length=document.createElement("span");name.textContent=row.label.replace(/ \d+ min$/,"");length.textContent=row.duration+" min";b.append(name,length);
    b.addEventListener("click",()=>{rememberProfile();config.duration=row.duration;config.curve=JSON.parse(JSON.stringify(row.curve));editIndex=null;renderConfig();changed();message(row.label+" is now your sunrise. Undo brings the previous curve back.");});return b;}));
  renderPresetState();
}
function renderPresetState(){
  const same=row=>JSON.stringify(row.curve)===JSON.stringify(config.curve)&&row.duration===config.duration;
  document.querySelectorAll("#presets button").forEach(b=>b.setAttribute("aria-pressed",String(same(presets.find(row=>row.id===b.dataset.preset)))));
}
function rememberProfile(){undoProfile=profileValue();$("undo-profile").hidden=false;}
function runSummary(row){
  if(!row)return "No recorded runs yet.";
  const result={complete:"Completed",partial:"Finished with missing lamps",error:"Could not complete",cancelled:"Stopped"}[row.status]||row.status;
  const time=new Date(row.ended).toLocaleString([],{timeZone:config.timezone,month:"short",day:"numeric",hour:"numeric",minute:"2-digit"});
  return time+" · "+(row.kind==="scheduled"?"Sunrise":"Test")+" · "+result+
    (["complete","partial"].includes(row.status)&&row.total?" · "+row.confirmed+"/"+row.total+" final settings confirmed":"")+
    (row.late_seconds>2?" · started "+Math.round(row.late_seconds)+"s late":"")+
    (row.recovery_seconds?" · longest full outage "+Math.round(row.recovery_seconds)+"s":"");
}
function renderHistory(value){
  const recent=value.recent||[];
  $("recent-history").replaceChildren();
  for(const row of [...recent].reverse()){const item=document.createElement("p");item.textContent=runSummary(row);$("recent-history").append(item);}
}
action("undo-profile",async()=>{if(!undoProfile)return;Object.assign(config,undoProfile);undoProfile=null;$("undo-profile").hidden=true;renderConfig();changed();message("Previous curve restored.");});

window.addEventListener("beforeunload",e=>{if(dirty||lampDirty||savePromise){e.preventDefault();e.returnValue="";}});
function plugStatus(plug){
  const when=value=>new Date(value).toLocaleString([], {weekday:"short",hour:"numeric",minute:"2-digit"});
  const labels={on:"switched on",missed:"missed",failed:"failed",cancelled:"cancelled",uncertain:"not confirmed",pending:"waiting",attempting:"switching on"};
  const parts=[];
  if(plug.available===false)parts.push("Not reachable");
  if(plug.last_action)parts.push("Last: "+(labels[plug.last_action.status]||plug.last_action.status)+" "+when(plug.last_action.due));
  return parts.join(" · ");
}
function renderPlugs(value){
  if(!value||plugsBusy)return;
  const wasChecking=plugState?.checking;
  plugState=value;
  $("alarm-plugs").hidden=!value.supported;
  if(!value.supported)return;
  $("no-plugs").hidden=value.devices.length>0;$("check-plugs").hidden=!value.devices.length;
  for(const tile of [...$("plug-list").children])if(!value.devices.some(plug=>"plug-"+plug.id===tile.id))tile.remove();
  for(const plug of value.devices){
    let tile=$("plug-"+plug.id);
    if(!tile){
      tile=document.createElement("div");tile.id="plug-"+plug.id;tile.className="tile plug-tile";
      const toggle=document.createElement("button");toggle.type="button";toggle.className="tile-hit";
      const mark=document.createElement("span");mark.className="tick";mark.setAttribute("aria-hidden","true");
      const name=document.createElement("strong"),state=document.createElement("span");state.className="small";
      toggle.append(mark,name,state);
      const minutes=document.createElement("label");minutes.className="tile-minutes";
      const offset=document.createElement("input");offset.type="number";offset.min="0";offset.max="120";offset.step="1";offset.required=true;
      offset.setAttribute("aria-label",plug.name+": minutes before wake-up");
      const unit=document.createElement("span");unit.textContent="min before";minutes.append(offset,unit);
      tile.append(toggle,minutes);$("plug-list").append(tile);
      toggle.addEventListener("click",()=>savePlug(plug.id,{enabled:!plugState.devices.find(row=>row.id===plug.id).enabled}));
      offset.addEventListener("change",()=>{if(!offset.reportValidity())return;savePlug(plug.id,{offset_minutes:-Number(offset.value)});});
    }
    tile.classList.toggle("on",plug.enabled);tile.classList.toggle("unreach",plug.available===false);
    const toggle=tile.querySelector(".tile-hit");toggle.setAttribute("aria-pressed",String(plug.enabled));
    toggle.setAttribute("aria-label",plug.name+(plug.enabled?": switches on before wake-up. Tap to stop.":": not used. Tap to switch it on before wake-up."));
    tile.querySelector(".tick").textContent=plug.enabled?"✓":"";
    const offset=tile.querySelector('input[type="number"]');if(document.activeElement!==offset)offset.value=Math.abs(plug.offset_minutes);
    tile.querySelector(".tile-minutes").hidden=!plug.enabled;
    tile.querySelector("strong").textContent=plug.name;
    const status=plugStatus(plug);
    tile.querySelector(".small").textContent=status||(plug.enabled?"Switches on":"Not used");
    tile.querySelector(".small").classList.toggle("warn",plug.available===false);
  }
  $("check-plugs").disabled=value.checking;
  if(wasChecking&&!value.checking)$("plug-save-state").textContent=value.devices.every(plug=>plug.available===true)?"All plugs reachable.":"Some plugs are not reachable.";
  $("plug-notice").hidden=!value.notice;$("plug-notice").textContent=value.notice||"";
}
async function savePlug(id,patch){
  if(plugsBusy)return;
  plugsBusy=true;
  $("plug-list").querySelectorAll("input,button").forEach(field=>field.disabled=true);
  $("plug-save-state").textContent="Saving…";
  try{
    const result=await api("plugs","PUT",Object.fromEntries(Object.entries(patch).map(([key,value])=>[key,{[id]:value}])));
    plugsBusy=false;renderPlugs(result);$("plug-save-state").textContent="Saved · scheduled alarms only";
  }catch(error){
    plugsBusy=false;renderPlugs(plugState);$("plug-save-state").textContent="Not saved · "+error.message;message(error.message,true);
  }finally{
    plugsBusy=false;$("plug-list").querySelectorAll("input,button").forEach(field=>field.disabled=false);
  }
}
function renderAutoOff(value){
  if(!value||autoOffBusy)return;
  autoOffState=value;
  $("auto-off-enabled").checked=value.enabled;
  const minutes=$("auto-off-minutes");if(document.activeElement!==minutes)minutes.value=value.minutes;
  $("auto-off-devices").textContent=value.devices.length?"Turns off: "+value.devices.join(", "):"Nothing to turn off yet: choose lamps or plugs first.";
  const labels={off:"lights turned off",partial:"some lights did not confirm off",missed:"missed"};
  const parts=[];
  if(value.enabled)parts.push(value.next?"Next: "+new Date(value.next).toLocaleString([], {weekday:"short",hour:"numeric",minute:"2-digit"}):"No alarm scheduled");
  if(value.last&&value.last.status!=="off")parts.push("Last: "+labels[value.last.status]);
  $("auto-off-state").textContent=parts.join(" · ");
  $("auto-off-notice").hidden=!value.notice;$("auto-off-notice").textContent=value.notice||"";
}
async function saveAutoOff(patch){
  if(autoOffBusy)return;
  autoOffBusy=true;
  const fields=[$("auto-off-enabled"),$("auto-off-minutes")];
  fields.forEach(field=>field.disabled=true);
  $("auto-off-save-state").textContent="Saving…";
  try{
    const result=await api("auto-off","PUT",patch);
    autoOffBusy=false;renderAutoOff(result);$("auto-off-save-state").textContent="Saved · scheduled alarms only";
  }catch(error){
    autoOffBusy=false;renderAutoOff(autoOffState);$("auto-off-save-state").textContent="Not saved · "+error.message;message(error.message,true);
  }finally{
    autoOffBusy=false;fields.forEach(field=>field.disabled=false);
  }
}
$("auto-off-enabled").addEventListener("change",event=>saveAutoOff({enabled:event.target.checked}));
$("auto-off-minutes").addEventListener("change",event=>{if(!event.target.reportValidity())return;saveAutoOff({minutes:Number(event.target.value)});});
action("find-plugs",async()=>{$("plug-save-state").textContent="Looking for plugs…";const value=await api("plugs/scan","POST",{});renderPlugs(value);$("plug-save-state").textContent=value.devices.length?"Tick the plugs to use.":"No Tapo plugs answered.";});
action("check-plugs",async()=>{renderPlugs(await api("plugs/check","POST",{}));$("plug-save-state").textContent="Checking; power is unchanged.";});
let opening=false;
async function loadWorkspace(){
  if(opening)return;
  opening=true;
  $("loading").hidden=false;$("load-error").hidden=true;
  try{await openWorkspace();}catch(error){$("loading").hidden=true;$("load-error").hidden=false;message(error.message,true);}
  finally{opening=false;}
}
$("reload").addEventListener("click",loadWorkspace);
function reconnect(){
  if(document.hidden)return;
  if(!$("load-error").hidden && $("workspace").hidden)loadWorkspace();
  else if(!dirty)poll();
}
window.addEventListener("online",reconnect);
window.addEventListener("pageshow",e=>{if(e.persisted)reconnect();});
document.addEventListener("visibilitychange",reconnect);
loadWorkspace();setInterval(poll,1500);
