let initial = true;
let latest;
let noticeTimer;
let renderKey = "";
const $ = s => document.querySelector(s);
function show(message, error=false, sticky=false) {
  clearTimeout(noticeTimer);
  const n = $("#notice");
  n.textContent = message;
  n.hidden = false;
  n.classList.toggle("error", error);
  if (!sticky) noticeTimer = setTimeout(() => n.hidden = true, 9000);
}
async function api(path, method="GET", data) {
  const r = await fetch(path, {method, headers: data ? {"Content-Type":"application/json"} : {}, body:data ? JSON.stringify(data):undefined});
  const result = await r.json();
  if (!r.ok) throw Error(typeof result.detail === "string" ? result.detail : JSON.stringify(result.detail));
  return result;
}
function node(tag, text, cls) {
  const n = document.createElement(tag);
  if (text !== undefined) n.textContent = text;
  if (cls) n.className = cls;
  return n;
}
function button(text, callback, cls) {
  const b = node("button", text, cls);
  b.onclick = async () => {
    b.disabled = true;
    try { await callback(); await refresh(); } catch(e) { show(e.message, true); }
    finally { b.disabled = false; }
  };
  return b;
}
const stateNames = {
  starting:"Audio wird vorbereitet", connecting:"Echo wird automatisch verbunden", playing:"Echo spielt", waiting_echo:"Warte auf Echo-Bestätigung",
  waiting_setup:"Audio empfangen · Einrichtung fehlt",
  paused:"Pausiert", closed:"Beendet", error:"Audiofehler", echo_error:"Echo-Wiedergabe fehlgeschlagen", finished:"Beendet"
};
function renderDevices(devices) {
  // Avoid replacing an active audio element on each polling update.
  const key = JSON.stringify(devices.map(d => [d.id,d.name,d.paired,d.receiver,d.airplay_mode,d.session?.state,d.session?.error,d.session?.title,d.session?.listen_url]));
  if (key === renderKey) return;
  renderKey = key;
  const container = $("#device-list");
  container.replaceChildren();
  if (!devices.length) {
    container.append(node("div","Noch keine Geräte. Verbinde Amazon unter „Einrichtung“ oder suche nach neuen Geräten.","empty"));
    return;
  }
  for (const d of devices) {
    const card = node("article",undefined,"card");
    card.append(node("span", !d.online ? "OFFLINE · NICHT IN AIRPLAY" : d.receiver ? "AIRPLAY BEREIT" : "STARTET / FEHLER", "badge"+(d.receiver?"":" off")));
    card.append(node("h3",d.name));
    card.append(node("p",!d.online ? "Amazon meldet dieses Echo offline. Es wird nicht als AirPlay-Ziel angekündigt." : d.paired ? "Mit Alexa-Skill verbunden" : "Verbindet sich beim ersten Stream automatisch"));
    card.append(node("div",d.session ? stateNames[d.session.state] || d.session.state : "Wartet auf Audio","status-line"));
    if (d.session?.title) card.append(node("p",d.session.title+(d.session.artist?" · "+d.session.artist:"")));
    if (d.session?.error) card.append(node("p",d.session.error));
    const actions=node("div",undefined,"controls");
    const base="/api/devices/"+encodeURIComponent(d.id);
    if (d.online) actions.append(button("Verbinden",async()=>{
      show("Echo wird automatisch mit dem Skill verbunden …",false,true);
      await api(base+"/connect","POST");
      show("Echo ist mit dem Skill verbunden.");
    }));
    card.append(actions);
    const modeLabel=node("label","AirPlay-Modus");
    const mode=node("select");
    for(const [value,text] of [["airplay2","AirPlay 2 · iPhone / Mac"],["classic","Classic · ältere Quellen / Windows"]]){
      const option=node("option",text);option.value=value;option.selected=d.airplay_mode===value;mode.append(option);
    }
    mode.onchange=()=>api(base,"PUT",{airplay_mode:mode.value}).then(refresh).catch(e=>show(e.message,true));
    modeLabel.append(mode);card.append(modeLabel);
    if (d.receiver) {
      const controls=node("div",undefined,"controls");
      for (const [label,action] of [["Zurück","previous"],["Pause","pause"],["Weiter","play"],["Nächster","next"]])
        controls.append(button(label,()=>api(base+"/command","POST",{action})));
      card.append(controls);
      const label=node("label","Echo-Lautstärke");
      const slider=node("input"); slider.type="range"; slider.min=0; slider.max=latest.settings.max_volume; slider.value=d.volume??30;
      slider.onchange=()=>api(base+"/volume","POST",{volume:Number(slider.value)}).catch(e=>show(e.message,true));
      label.append(slider); card.append(label);
    }
    if (d.session && !["paused","closed","error"].includes(d.session.state)) {
      card.append(button("Stream im Browser prüfen",()=>{
        if (card.querySelector("audio")) return;
        const a=node("audio"); a.controls=true; a.src=d.session.listen_url; a.preload="none"; card.append(a);
        a.play().catch(()=>{});
      }));
    }
    container.append(card);
  }
}
async function refresh() {
  latest=await api("/api/status");
  $("#amazon-status").textContent=latest.amazon.status;
  $("#amazon-dot").classList.toggle("ok",latest.amazon.ready);
  $("#tools-status").textContent=Object.values(latest.binaries).every(Boolean)?"Audio-Dienste installiert":"Audio-Komponenten fehlen";
  $("#login-status").textContent=latest.amazon.status;
  $("#skill-endpoint").textContent=latest.settings.public_url ? latest.settings.public_url+"/alexa/skill" : "HTTPS-Adresse zuerst speichern";
  if(initial) {
    const form=$("#settings-form");
    for (const [key,value] of Object.entries(latest.settings)) {
      const input=form.elements.namedItem(key); if(!input)continue;
      if(input.type==="checkbox") input.checked=value; else input.value=value;
    }
    initial=false;
  }
  renderDevices(latest.devices);
  const events=$("#event-list"); events.replaceChildren();
  for(const e of latest.events) {
    const row=node("div",undefined,"event");
    row.append(node("time",new Date(e.time*1000).toLocaleTimeString("de-DE")));
    row.append(node("span",e.message)); events.append(row);
  }
  if(!latest.events.length)events.append(node("p","Noch keine Ereignisse."));
}
document.querySelectorAll("[data-tab]").forEach(button=>{
  button.onclick=()=>{
    document.querySelectorAll(".tab").forEach(tab=>tab.hidden=tab.id!==button.dataset.tab);
    document.querySelectorAll("[data-tab]").forEach(b=>b.classList.toggle("selected",b===button));
  };
});
$("#settings-form").onsubmit=async e=>{
  e.preventDefault();
  const form=e.target, data=Object.fromEntries(new FormData(form));
  data.max_volume=Number(data.max_volume); data.auto_start=form.elements.auto_start.checked;
  try{await api("/api/settings","PUT",data); show("Einstellungen gespeichert."); await refresh();}
  catch(e){show(e.message,true);}
};
for(const [id,field] of [["login-form","password"],["cookies-form","cookies"]]) {
  $("#"+id).onsubmit=async e=>{
    e.preventDefault(); const form=e.target; const submit=form.querySelector("button"); submit.disabled=true;
    try{
      show("Amazon-Anmeldung läuft …",false,true);
      const r=await api("/api/amazon/login","POST",Object.fromEntries(new FormData(form)));
      form.elements[field].value=""; if(form.elements.code)form.elements.code.value="";
      show(r.status,!r.ready,true); await refresh();
    }catch(e){show(e.message,true,true);}finally{submit.disabled=false;}
  };
}
$("#amazon-browser").onclick=async()=>{
  const button=$("#amazon-browser");button.disabled=true;
  try{
    const result=await api("/api/amazon/browser","POST");
    location.assign(result.url);
  }catch(e){show(e.message,true,true);button.disabled=false;}
};
$("#discover").onclick=async()=>{try{await api("/api/discover","POST");await refresh();}catch(e){show(e.message,true);}};
refresh().catch(e=>show(e.message,true));
setInterval(()=>refresh().catch(()=>{}),4000);
