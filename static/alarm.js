"use strict";
const $=id=>document.getElementById(id);
let state,pending={},saving=false,saveTimer,saveFailed=false,revision=0;
async function api(method="GET",payload){
  const response=await fetch("/api/alarm",{method,signal:method==="GET"?globalThis.AbortSignal?.timeout?.(12000):undefined,headers:{"Content-Type":"application/json"},body:payload===undefined?undefined:JSON.stringify(payload)});
  const data=await response.json();
  if(!response.ok)throw Error(data.error||"Could not save your alarm. Try again.");
  return data;
}
const DAY_NAMES=["Mon","Tue","Wed","Thu","Fri","Sat","Sun"];
function daysText(days){
  const d=[...days].sort().join("");
  return d==="0123456"?"Every day":d==="01234"?"Weekdays":d==="56"?"Weekends":days.length?[...days].sort().map(i=>DAY_NAMES[i]).join(", "):"No days";
}
function dayWord(iso,value){
  const day=new Date(iso).toLocaleDateString("en-CA",{timeZone:value.timezone});
  return day===value.today?"Today":day===value.tomorrow?"Tomorrow":new Date(iso).toLocaleDateString([],{timeZone:value.timezone,weekday:"short",month:"short",day:"numeric"});
}
// 12- or 24-hour clock, as this phone shows it.
const HOUR12=new Intl.DateTimeFormat([],{hour:"numeric"}).resolvedOptions().hour12;
function showClock(value){
  const [hour,minute]=value.split(":").map(Number),minutes=String(minute).padStart(2,"0");
  $("digits").textContent=(HOUR12?hour%12||12:String(hour).padStart(2,"0"))+":"+minutes;
  $("period").textContent=HOUR12?(hour<12?"AM":"PM"):"";
}
function confirmation(value){
  const options={timeZone:value.timezone,hour:"numeric",minute:"2-digit"};
  const time=iso=>new Date(iso).toLocaleTimeString([],options);
  const next=value.enabled&&value.next;
  $("next-alarm").textContent=next?dayWord(next.wake,value):value.enabled?"No upcoming alarm":"Alarm off";
  $("sunrise-start").textContent=next?(value.lamps?"Sunrise starts at "+time(next.start):value.sound?.enabled?"Sound only, no lamps set up":"Choose a speaker or lamps below, or nothing will happen"):value.enabled?"Check the schedule below.":"Schedule saved";
  $("enabled-label").textContent=value.date?"Once · "+dayWord(value.date+"T12:00:00Z",value):daysText(value.days);
}
let pageVersion;
function render(value){
  // A page left open overnight keeps its old code: reload once Daybreak has a newer page.
  if(value.page&&pageVersion&&value.page!==pageVersion&&!saving&&!Object.keys(pending).length&&!soundBusy&&!speakerBusy){location.reload();return;}
  pageVersion=pageVersion||value.page;
  state=value;$("enabled").checked=value.enabled;
  if($("time-editor").hidden)$("wake").value=value.wake_time;
  showClock(value.wake_time||"00:00");
  for(let i=0;i<7;i++)$("day-"+i).checked=!value.date&&value.days.includes(i);
  $("sunrise-sub").textContent=value.lamps?value.lamps+(value.lamps===1?" lamp":" lamps")+" · "+value.duration+" min":"Add your Tapo lamps";
  const problem=value.error?"Last sunrise: "+value.error:value.warning||value.notice||"";
  $("controller-error").hidden=!problem;$("controller-error").textContent=problem;
  confirmation(value);renderExtras(value);renderSound(value.sound);renderTimezone(value);renderSunrise(value);
}
// Stop / Resume sunrise: Daybreak sends value.sunrise only between the sunrise start and the wake-up time.
let sunriseBusy=false;
function renderSunrise(value){
  if(sunriseBusy)return;
  const s=value.lamps?value.sunrise:null;$("sunrise-controls").hidden=!s;if(!s)return;
  const wake=new Date(s.wake).toLocaleTimeString([],{timeZone:value.timezone,hour:"numeric",minute:"2-digit"});
  const stop=s.action==="stop";
  $("sunrise-note").textContent=stop?"Sunrise on · ends at "+wake:"Sunrise stopped · resume to end at "+wake;
  $("sunrise-action").textContent=stop?"Stop sunrise":"Resume sunrise";
  $("sunrise-action").classList.toggle("stop",stop);$("sunrise-action").dataset.action=s.action;$("sunrise-action").disabled=false;
}
$("sunrise-action").addEventListener("click",async()=>{
  if(sunriseBusy)return;
  const action=$("sunrise-action").dataset.action;
  sunriseBusy=true;$("sunrise-action").disabled=true;$("sunrise-state").classList.remove("error");
  $("sunrise-state").textContent=action==="stop"?"Stopping…":"Resuming…";
  try{
    const response=await fetch("/api/sunrise",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({action})});
    const value=await response.json();if(!response.ok)throw Error(value.error||"Could not change the sunrise.");
    sunriseBusy=false;$("sunrise-state").textContent="";render(value);
  }catch(error){
    sunriseBusy=false;$("sunrise-state").textContent=error.message;$("sunrise-state").classList.add("error");
    if(state)renderSunrise(state);
  }
});
function saveMessage(text,error=false){$("save-state").textContent=text;$("save-state").classList.toggle("error",error);}
function selectedDays(){return Array.from({length:7},(_,i)=>i).filter(i=>$("day-"+i).checked);}
function queue(patch){
  revision++;$("skip-next").disabled=true;$("undo-skip").disabled=true;
  pending={...pending,...patch};saveFailed=false;$("retry").hidden=true;saveMessage("Saving…");
  $("next-alarm").textContent="Updating your alarm…";$("sunrise-start").textContent="";
  clearTimeout(saveTimer);saveTimer=setTimeout(flush,250);
}
async function flush(){
  if(saving||!Object.keys(pending).length)return;
  saving=true;
  try{
    while(Object.keys(pending).length){
      const patch=pending;pending={};
      try{
        const value=await api("PUT",patch);
        state=value;
        if(!Object.keys(pending).length){render(value);saveFailed=false;$("retry").hidden=true;saveMessage("Saved");}
      }catch(error){
        pending={...patch,...pending};saveFailed=true;saveMessage("Not saved: "+error.message,true);
        $("next-alarm").textContent="Your changes haven’t been saved";$("sunrise-start").textContent="Check the connection and try again.";
        $("retry").hidden=false;break;
      }
    }
  }finally{saving=false;if(state)renderExtras(state);}
}
$("enabled").addEventListener("change",()=>{
  $("enabled-label").textContent=daysText(selectedDays());
  queue({enabled:$("enabled").checked});
});
// Save the wake-up time only once it is finished (field left, Enter, or the phone picker closed):
// typing "5:35" used to save 01:35, 17:35, 17:02… on the way, and a time minutes away started a real sunrise.
function saveWake(){
  const value=$("wake").value;
  if(!/^\d{2}:\d{2}$/.test(value)){if(state)$("wake").value=state.wake_time;saveMessage("Choose a wake-up time.",true);return;}
  if(state&&value===state.wake_time&&!("wake_time" in pending))return;
  queue({wake_time:value});
}
$("edit-time").addEventListener("click",()=>{
  $("edit-time").hidden=true;$("time-editor").hidden=false;
  $("wake").focus();
});
function finishTime(cancel=false){
  if($("time-editor").hidden)return;
  if(cancel)$("wake").value=state.wake_time;
  else saveWake();
  showClock($("wake").value||state.wake_time);
  $("time-editor").hidden=true;$("edit-time").hidden=false;
}
$("wake").addEventListener("blur",()=>finishTime());
$("done").addEventListener("click",()=>finishTime());
$("wake").addEventListener("keydown",event=>{
  if(["Enter","Escape"].includes(event.key)){
    event.preventDefault();finishTime(event.key==="Escape");$("edit-time").focus();
  }
});
for(let i=0;i<7;i++)$("day-"+i).addEventListener("change",()=>{
  if(!selectedDays().length){$("day-"+i).checked=true;saveMessage("Choose at least one day, or turn the alarm off.",true);return;}
  $("enabled-label").textContent=daysText(selectedDays());
  queue({days:selectedDays()});
});
$("retry").addEventListener("click",()=>{saveFailed=false;saveMessage("Saving…");flush();});
async function openAlarm(){
  const value=await api();render(value);$("load-error").hidden=true;$("alarm").hidden=false;$("loading").hidden=true;
  if(Object.keys(pending).length){saveFailed=false;saveMessage("Saving…");flush();}
}
let reading=false, opening=false;
async function refresh(){
  if(reading||opening||document.hidden)return;
  if(!$("load-error").hidden && !state)return loadAlarm();
  if($("alarm").hidden||saving||saveFailed||Object.keys(pending).length||document.activeElement?.id==="wake")return;
  const before=revision;
  reading=true;
  try{const value=await api();if(before!==revision||saving||Object.keys(pending).length||document.activeElement?.id==="wake")return;render(value);}
  catch(error){$("controller-error").textContent="Daybreak is not answering. Check that this phone is on your home Wi-Fi.";$("controller-error").hidden=false;}
  finally{reading=false;}
}
document.addEventListener("visibilitychange",()=>{if(!document.hidden)refresh();});
window.addEventListener("online",refresh);
window.addEventListener("pageshow",e=>{if(e.persisted)refresh();});
window.addEventListener("beforeunload",event=>{if(saving||soundBusy||Object.keys(pending).length){event.preventDefault();event.returnValue="";}});
function renderExtras(value){
  const busy=saving||Object.keys(pending).length>0;
  $("skip-next").hidden=!value.enabled||Boolean(value.skipped);$("undo-skip").hidden=!value.skipped;
  $("skip-next").disabled=busy||!value.enabled;$("undo-skip").disabled=busy;
  $("skip-note").textContent=value.skipped?"Skipping "+dayWord(value.skipped,value)+", "+new Date(value.skipped).toLocaleTimeString([],{timeZone:value.timezone,hour:"numeric",minute:"2-digit"})+". Later days are not affected.":"";
}
let skipBusy=false;
for(const [id,undo] of [["skip-next",false],["undo-skip",true]])$(id).addEventListener("click",async()=>{
  if(skipBusy||saving||Object.keys(pending).length)return;
  skipBusy=true;$(id).disabled=true;const before=revision;
  try{
    const response=await fetch("/api/skip",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({undo})});
    const value=await response.json();if(!response.ok)throw Error(value.error||"Could not change skip.");
    if(before===revision&&!saving&&!Object.keys(pending).length){render(value);saveMessage(undo?"Skip cancelled":"Next sunrise skipped");}
  }catch(error){saveMessage(error.message,true);}
  finally{skipBusy=false;if(state)renderExtras(state);}
});
async function loadAlarm(){
  if(opening)return;
  opening=true;
  $("loading").hidden=false;$("load-error").hidden=true;
  try{await openAlarm();}catch(error){$("loading").hidden=true;$("load-error").hidden=false;}finally{opening=false;}
}
$("reload").addEventListener("click",loadAlarm);
loadAlarm();
// Check every 15 s; every 2-3 s from the start of the sunrise until the sound is stopped,
// so Snooze/Stop appear within seconds of the alarm ringing.
// Also every 3 s inside the sunrise window (and from 20 s before it), so Stop/Resume sunrise shows up in time.
function refreshDelay(){
  const s=state?.sound;if(s?.ringing)return 2000;
  const soon=state?.enabled&&state.next&&Date.parse(state.next.start)-Date.now()<20000;
  return (s?.armed||s?.snoozed_until||state?.sunrise||soon)?3000:15000;
}
(function tick(){setTimeout(async()=>{await refresh();tick();},refreshDelay());})();
// A new Raspberry Pi is often set to London time: offer this phone's time zone when it is not the alarm's.
let zoneIgnored=false;
function renderTimezone(value){
  const here=Intl.DateTimeFormat().resolvedOptions().timeZone;
  const clock=zone=>new Date().toLocaleTimeString("en-GB",{timeZone:zone,hour:"2-digit",minute:"2-digit"});
  let differs=false;
  try{differs=Boolean(here)&&!zoneIgnored&&clock(here)!==clock(value.timezone);}catch(error){/* unknown zone name */}
  $("timezone-card").hidden=!differs;if(!differs)return;
  $("timezone-note").textContent="The alarm uses "+value.timezone+" time, but this phone is on "+here+" time.";
  $("timezone-use").textContent="Use "+here;$("timezone-use").dataset.zone=here;
}
$("timezone-use").addEventListener("click",async()=>{
  $("timezone-use").disabled=true;
  try{
    const response=await fetch("/api/config",{method:"PATCH",headers:{"Content-Type":"application/json"},body:JSON.stringify({timezone:$("timezone-use").dataset.zone})});
    const value=await response.json();if(!response.ok)throw Error(value.error||"Could not change the time zone.");
    render(await api());saveMessage("Time zone saved");
  }catch(error){saveMessage(error.message,true);}
  finally{$("timezone-use").disabled=false;}
});

// The Bluetooth speaker (/api/speaker): find, choose, forget.
let speakerBusy=false,speakerValue;
async function speakerApi(path="",payload){
  const response=await fetch("/api/speaker"+path,payload===undefined?{}:{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)});
  const data=await response.json();if(!response.ok)throw Error(data.error||"Could not reach the speaker.");return data;
}
function speakerMessage(text,error=false){$("speaker-state").textContent=text;$("speaker-state").classList.toggle("error",error);}
function renderSpeaker(value){
  speakerValue=value;
  $("speaker-sub").textContent=value.mac?value.name:"Not chosen yet";
  $("speaker-steps").hidden=Boolean(value.mac)&&!speakerBusy&&!value.found.length;
  $("speaker-scan").textContent=value.mac?"Change speaker":"Find speakers";
  $("speaker-forget").hidden=!value.mac;
  $("speaker-list").replaceChildren(...value.found.map(row=>{
    const button=document.createElement("button"),name=document.createElement("span"),note=document.createElement("small");
    button.type="button";button.disabled=speakerBusy;name.textContent=row.name;
    note.textContent=row.mac===value.mac?"In use":row.paired?"Paired before":"Tap to use";
    button.classList.toggle("on",row.mac===value.mac);button.append(name,note);
    button.addEventListener("click",()=>speakerWork("/choose",{mac:row.mac},"Pairing with "+row.name+"… this can take half a minute.",()=>"Connected. Now try Test sound under Sound."));
    return button;
  }));
  if(value.notice)speakerMessage(value.notice,true);
}
async function speakerWork(path,payload,busyText,doneText){
  if(speakerBusy)return;
  speakerBusy=true;$("speaker-scan").disabled=$("speaker-forget").disabled=true;
  if(speakerValue)renderSpeaker(speakerValue);
  speakerMessage(busyText);
  let text="",failed=false,value=speakerValue;
  try{value=await speakerApi(path,payload);text=doneText(value);}catch(error){text=error.message;failed=true;}
  speakerBusy=false;$("speaker-scan").disabled=$("speaker-forget").disabled=false;
  if(value)renderSpeaker(value);
  speakerMessage(text,failed);
  refresh();
}
$("speaker-scan").addEventListener("click",()=>speakerWork("/scan",{},"Looking for speakers… about 15 seconds.",
  value=>value.found.length?"Tap your speaker.":"No speakers found. Is it in pairing mode and close by?"));
$("speaker-forget").addEventListener("click",()=>{
  if(confirm("Forget this speaker? The wake-up sound switches off until you choose one again."))
    speakerWork("/forget",{},"Forgetting…",()=>"Speaker forgotten.");
});
speakerApi().then(value=>{renderSpeaker(value);$("speaker").open=!value.mac;}).catch(()=>{});

// Wake-up sound on the Bluetooth speaker (/api/sound).
let soundBusy=false,soundState;
const soundQueue=[];
async function soundApi(path,method,payload){
  const response=await fetch("/api/sound"+path,{method,headers:{"Content-Type":"application/json"},body:payload===undefined?undefined:JSON.stringify(payload)});
  const data=await response.json();if(!response.ok)throw Error(data.error||"Could not change the sound.");return data;
}
function renderSound(value){
  if(!value||soundBusy)return;soundState=value;
  // Chosen or forgotten on another phone: read the speaker again.
  if(speakerValue&&!speakerBusy&&value.speaker!==(speakerValue.mac?speakerValue.name:null)){speakerValue=null;speakerApi().then(renderSpeaker).catch(()=>{});}
  $("sound-enabled").checked=value.enabled;$("sound-controls").hidden=!value.enabled;
  $("sound-enabled").disabled=!value.speaker;
  if(document.activeElement!==$("sound-lead")){
    const options=[...$("sound-lead").options].map(option=>option.value);
    if(!options.includes(String(value.lead)))$("sound-lead").add(new Option(value.lead+" min before",value.lead));
    $("sound-lead").value=value.lead;
  }
  $("sound-sub").textContent=!value.speaker?"Choose a speaker first":value.enabled?value.speaker+" · "+value.volume+"% · "+soundStartText(value):"Off";
  $("sound-gradual").checked=value.gradual!==false;
  if(document.activeElement!==$("sound-volume"))$("sound-volume").value=value.volume;
  volumeLabel($("sound-volume").value);$("speaker-volume").hidden=!value.software_volume;
  const snoozed=Boolean(value.snoozed_until&&!value.ringing);
  const active=Boolean(value.ringing||snoozed);
  $("ring-controls").hidden=!active;$("schedule").hidden=active;
  $("sound-snooze").hidden=value.ringing!=="alarm";$("sound-snooze").textContent="Snooze "+value.snooze_minutes+" min";
  const test=value.ringing==="test";
  $("sound-stop").textContent=test?"Stop test":"Stop alarm";
  $("ring-label").textContent=snoozed?"Snoozed":test?"Speaker test":"Ringing";
  $("remaining").hidden=!snoozed;
  $("snooze-note").textContent=snoozed?"Rings again at "+alarmTime(value.snoozed_until):
    test?value.speaker+" · 15 seconds":value.speaker;
  if(active)updateClock();
  $("sound-test").disabled=Boolean(value.ringing||snoozed||value.checking);
  // Only problems are shown here; a successful test needs no message.
  const soundProblem=value.notice||(value.volume_confirmed===false?"Speaker volume unconfirmed. Retrying…":"")||(/failed|did not|could not/i.test(value.result||"")?value.result:"");
  $("sound-state").textContent=soundProblem;
  $("sound-state").classList.toggle("error",Boolean(soundProblem));
}
// The sound starts `lead` minutes early, but never before the sunrise (it is armed when the sunrise starts).
function soundStartText(value){
  const lead=Math.min(value.lead,state?.duration??value.lead);
  return lead?lead+" min early":"At wake-up";
}
function alarmTime(iso){
  return new Date(iso).toLocaleTimeString([],{timeZone:state?.timezone,hour:"numeric",minute:"2-digit"});
}
let clockTimer;
function updateClock(){
  clearTimeout(clockTimer);
  const s=soundState;
  if(document.hidden||!s||$("ring-controls").hidden)return;
  if(s.ringing){
    $("ring-clock").textContent=s.ringing==="test"?s.volume+"%":alarmTime(Date.now());
    if(s.ringing==="alarm")clockTimer=setTimeout(updateClock,60000-Date.now()%60000);
    return;
  }
  // Derive remaining time from Daybreak after every wake, reload or timer delay.
  const left=Math.max(0,Date.parse(s.snoozed_until)-Date.now());
  const seconds=Math.ceil(left/1000);
  if(left)clockTimer=setTimeout(updateClock,(left%1000||1000)+5);
  const pad=n=>String(n).padStart(2,"0");
  $("ring-clock").textContent=pad(Math.floor(seconds/60))+":"+pad(seconds%60);
  $("remaining").max=s.snooze_minutes*60;$("remaining").value=seconds;
}
function volumeLabel(volume){
  $("sound-volume-value").textContent=volume+"%";
  $("sound-test").textContent="Test "+volume+"%";
}
document.addEventListener("visibilitychange",updateClock);
async function soundAction(path,method,payload,note){
  revision++;
  const last=soundQueue.at(-1);
  if(method==="PUT"&&last?.method==="PUT")Object.assign(last.payload,payload);
  else soundQueue.push({path,method,payload,note});
  if(soundBusy)return;
  soundBusy=true;
  $("sound-stop").disabled=$("sound-snooze").disabled=$("sound-test").disabled=true;
  let failure="";
  while(soundQueue.length){
    const job=soundQueue.shift();
    $("sound-state").classList.remove("error");
    $("sound-state").textContent=job.note;
    try{soundState=await soundApi(job.path,job.method,job.payload);}
    catch(error){failure="Not saved: "+error.message;}
  }
  revision++;
  soundBusy=false;
  $("sound-stop").disabled=$("sound-snooze").disabled=false;
  if(state)state.sound=soundState;
  renderSound(soundState);
  if(failure){$("sound-state").textContent=failure;$("sound-state").classList.add("error");}
}
$("sound-enabled").addEventListener("change",event=>soundAction("","PUT",{enabled:event.target.checked},"Saving…"));
$("sound-gradual").addEventListener("change",event=>soundAction("","PUT",{gradual:event.target.checked},"Saving…"));
$("sound-lead").addEventListener("change",event=>soundAction("","PUT",{lead:Number(event.target.value)},"Saving…"));
$("sound-volume").addEventListener("input",event=>{volumeLabel(event.target.value);});
$("sound-volume").addEventListener("change",event=>soundAction("","PUT",{volume:Number(event.target.value)},"Saving…"));
$("sound-test").addEventListener("click",()=>soundAction("/test","POST",{volume:Number($("sound-volume").value)},"Connecting to the speaker…"));
$("sound-stop").addEventListener("click",()=>soundAction("/stop","POST",{},"Stopping…"));
$("sound-snooze").addEventListener("click",()=>soundAction("/snooze","POST",{},"Snoozing…"));
