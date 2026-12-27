const $ = id => document.getElementById(id);
const token = location.hash.slice(1) || sessionStorage.wizard;
sessionStorage.wizard = token;
history.replaceState(null, "", "/");
let entries = [], revision, offers = [], selected, fingerprint, currentPage = 0, keyPreview = "";
async function api(action, data = {}) {
  $("error").textContent = "";
  const reply = await fetch("/api/" + action, {method:"POST",
    headers:{"Content-Type":"application/json","X-Wizard":token}, body:JSON.stringify(data)});
  if (reply.status === 403) throw Error("Open the private link printed by wizard.py.");
  const result = await reply.json();
  if (result.error) throw Error(result.error);
  return result;
}
window.addEventListener("unhandledrejection", e => $("error").textContent = e.reason?.message || String(e.reason));
const titles = {disk:"SSD size · GB",ram:"Min RAM · GB",vram:"Min VRAM · GB",cores:"Min vCPU",
  download:"Min down · Mbps",upload:"Min up · Mbps"};
async function init(){
  const data = await api("init");
  if(data.stage) return poll();
  for(const [id,items] of [["timezone",data.zones],["keyboard",data.layouts]]){
    for(const text of items) $(id).add(new Option(text,text));
    $(id).value=data[id];
  }
  historyList(data.history);
  if(data.last) $("notice").textContent = "Last instance: " + data.last + ". Check Vast before renting another.";
  keyPreview = data.key_preview || "";
  $("key").placeholder = data.key ? `Configured · ${keyPreview} · leave blank or enter a replacement` : "Required for search and rental";
  $("key").required = !data.key;
  for(const [id,title] of Object.entries(titles)){
    const label = document.createElement("label");
    label.textContent = title;
    const field = document.createElement("input");
    Object.assign(field,{id,type:"number",min:id==="disk"?100:0,value:data.fields[id],required:true});
    label.append(field); $("numbers").append(label);
  }
  for(const id of ["share","user","path"]) $(id).value = data[id];
  $("password").placeholder = data.saved ? "Saved · leave blank to reuse" : "Required";
  $("smb").checked = !!data.share;
  $("vhdx").checked = !!data.path && data.vhdx;
  storage();
}
function storage(){
  $("storage").disabled = !$("smb").checked;
  $("path").disabled = !$("vhdx").checked;
}
$("smb").onchange = $("vhdx").onchange = storage;
const usd = value => Number.isFinite(Number(value)) ? "$" + Number(value).toFixed(5) : "Unknown";
$("filters").onsubmit = async e => {
  e.preventDefault();
  $("results").hidden = true;
  const data = {key:$("key").value};
  for(const id in titles) data[id] = +$(id).value;
  const button = e.target.querySelector("button");
  button.disabled = true;
  try {
    const result = await api("search",data);
    historyList(result.history);
    offers = result.rows;
    revision = result.revision;
    keyPreview = result.key_preview;
    $("key").value = "";
    $("key").required = false;
    $("key").placeholder = `Configured · ${keyPreview} · leave blank or enter a replacement`;
    $("criteria").open = false;
    $("results").hidden = false;
    currentPage = 0;
    render();
  } finally { button.disabled = false; }
};
$("filters").oninput = () => $("results").hidden = true;
$("filter").oninput = () => { currentPage=0; render(); };
function render(){
  const container = $("rows");
  container.replaceChildren();
  const query = $("filter").value.trim().toLowerCase();
  const filtered = offers.filter(o => [o.id,o.geolocation,o.gpu_name,o.cpu_name,o.machine_id,o.host_id]
    .join(" ").toLowerCase().includes(query));
  // Keep the offer area within a normal desktop viewport. Smaller screens
  // show fewer cards per page instead of adding an inner scrolling panel.
  const perPage = window.innerWidth < 1050 || window.innerHeight < 960 ? 2 : 4;
  const pages = Math.max(1,Math.ceil(filtered.length/perPage));
  currentPage = Math.min(currentPage,pages-1);
  const start = currentPage*perPage;
  $("count").textContent = `${filtered.length} offers · USD · Sorted by total hourly price`;
  $("pageInfo").textContent = `Page ${currentPage+1} of ${pages}`;
  $("previous").disabled = currentPage === 0;
  $("next").disabled = currentPage >= pages-1;
  for(const o of filtered.slice(start,start+perPage)){
    const machineHistory = entries.filter(h => o.machine_id != null && h.hardware?.machine_id != null && String(h.hardware.machine_id) === String(o.machine_id));
    const hostHistory = entries.filter(h => o.host_id != null && h.hardware?.host_id != null && String(h.hardware.host_id) === String(o.host_id));
    const related = [...new Map([...machineHistory,...hostHistory].map(h=>[h.instance,h])).values()];
    const badge = machineHistory.length ? `Same machine · ${machineHistory.length}` : hostHistory.length ? `Same host · ${hostHistory.length}` : "New";
    const historyComments = related.filter(h=>h.comment).map(h=>{
      const hardware=h.hardware||{};
      return `Machine ${hardware.machine_id ?? "?"} / Host ${hardware.host_id ?? "?"}: ${h.comment}`;
    });
    const offerComments = (o.private_comments||[]).map(h=>`Offer ${h.offer_id}: ${h.comment}`);
    const comments = [...historyComments,...offerComments].join("\n");
    const card = document.createElement("article");
    card.className = "offer";
    const head = document.createElement("div");
    head.className = "offer-head";
    const button = document.createElement("button");
    button.textContent = `Offer ${o.id}`;
    button.onclick = () => {
      selected = o.id;
      $("confirmation").value = "";
      $("confirmLabel").textContent = `Type RENT ${selected} to confirm`;
      $("search").hidden = true; $("options").hidden = false;
      $("summary").textContent = `Offer ${o.id} · Machine ${o.machine_id} · Host ${o.host_id} · ${o.geolocation} · ${o.gpu_name} · ${o.cpu_name} · ${o.cpu_cores_effective} advertised vCPU · guest CPU topology unknown · ${$("disk").value} GB · ${usd(o.dph_total)}/h total · UDP 41641 mapping requested`;
      scrollTo(0,0);
    };
    const label = document.createElement("span"); label.className="badge"; label.textContent=badge;
    const ids = document.createElement("span"); ids.className="ids"; ids.textContent=`Machine ${o.machine_id} · Host ${o.host_id}`;
    head.append(button,label,ids); card.append(head);
    const specs = document.createElement("div"); specs.className="specs";
    const values = [
      ["Location",o.geolocation], ["GPU / VRAM",`${o.gpu_name} · ${(o.gpu_ram/1000).toFixed(1)} GB`],
      ["CPU model",o.cpu_name], ["Host vCPU count",o.cpu_cores ?? "Unknown"],
      ["Advertised vCPU",o.cpu_cores_effective], ["Guest CPU layout","Unknown before rental"],
      ["RAM",`${(o.cpu_ram/1000).toFixed(1)} GB`], ["Disk available",`${Math.floor(o.disk_space)} GB`],
      ["Network ↓ / ↑",`${Math.floor(o.inet_down)} / ${Math.floor(o.inet_up)} Mbps`],
      ["Reliability",`${(o.reliability*100).toFixed(1)}%`],
      ["VM / h",usd(o.dph_base)], ["SSD / h",usd(o.storage_total_cost)],
      ["Total / h",usd(o.dph_total)], ["Traffic in / out per GB",`${usd(o.inet_down_cost)} / ${usd(o.inet_up_cost)}`]
    ];
    for(const [name,value] of values){
      const item=document.createElement("div"); item.className="spec";
      const key=document.createElement("b"); key.textContent=name+":";
      const val=document.createElement("span"); val.textContent=value ?? "Unknown";
      item.append(key,val); specs.append(item);
    }
    card.append(specs);
    const note=document.createElement("div"); note.className="comment";
    const noteLabel=document.createElement("b"); noteLabel.textContent="Previous comments:";
    const noteText=document.createElement("span"); noteText.textContent=comments || "No comments for this machine or host.";
    note.append(noteLabel,noteText); card.append(note); container.append(card);
  }
}
$("previous").onclick = () => { currentPage=Math.max(0,currentPage-1); render(); };
$("next").onclick = () => { currentPage++; render(); };
window.addEventListener("resize", () => { if (!$("results").hidden) render(); });
$("back").onclick = () => { $("search").hidden=false; $("options").hidden=true; };
$("rent").onclick = async () => {
  const data = {id:selected, revision, comment:$("comment").value};
  for(const id of ["share","user","password","path","confirmation"]) data[id] = $(id).value;
  for(const id of ["smb","vhdx","pair"]) data[id] = $(id).checked;
  $("rent").disabled = $("back").disabled = true;
  try {
    await defaults();
    await api("rent",data);
    $("password").value = "";
    await poll();
  } finally { $("rent").disabled = $("back").disabled = false; }
};
async function poll(){
  $("search").hidden = $("options").hidden = true;
  $("progress").hidden = false;
  const s = await api("status");
  $("message").textContent = s.message;
  $("stepSince").textContent = s.since ? "This step started: " + new Date(s.since).toLocaleString() : "";
  const steps=$("events");
  steps.replaceChildren();
  for(const event of s.events||[]){
    const item=document.createElement("li");
    const time=event.time ? (event.approximate ? "≈" : "") + new Date(event.time).toLocaleString() : "Time unknown";
    item.textContent=`${time} · ${event.message}`;
    steps.append(item);
  }
  $("login").hidden = !s.link;
  if(s.link) $("login").href = s.link;
  fingerprint = s.fingerprint;
  $("approve").hidden = s.stage !== "verify";
  if(["working","verify"].includes(s.stage)) setTimeout(poll, 2500);
}
$("approve").onclick = async () => {
  $("approve").hidden = true;
  await api("approve",{key:fingerprint});
};
async function defaults(){
  await api("preferences", {timezone:$("timezone").value, keyboard:$("keyboard").value});
  $("saved").textContent="Saved locally";
}
$("defaults").onclick=defaults;
function historyList(list){
  entries=list;
  $("total").textContent=list.length;
  $("entries").replaceChildren();
  for(const h of list){
    const box=document.createElement("details");
    const title=document.createElement("summary");
    const o=h.hardware||{};
    title.textContent = new Date(h.started).toLocaleString()+" · "+o.gpu_name+" · Machine "+o.machine_id+" · Host "+(o.host_id ?? "?")+" · "+h.status;
    const info=document.createElement("p");
    info.textContent = ["Instance "+h.instance, o.geolocation, o.cpu_name, o.cpu_cores_effective+" advertised vCPUs",
      o.gpu_ram+" MB VRAM", h.disk+" GB disk", o.disk_name, h.timezone, h.keyboard,
      h.windows ? "Windows: "+h.windows.NumberOfLogicalProcessors+" logical CPUs, "+h.windows.NumberOfProcessors+" sockets, "+(h.windows.TotalPhysicalMemory/2**30).toFixed(1)+" GiB RAM" : ""].filter(Boolean).join(" · ");
    const steps=document.createElement("ol"); steps.className="events";
    for(const event of h.events||[]){
      const item=document.createElement("li");
      const time=event.time ? (event.approximate ? "≈" : "") + new Date(event.time).toLocaleString() : "Time unknown";
      item.textContent=`${time} · ${event.message}`;
      steps.append(item);
    }
    const note=document.createElement("textarea");
    note.value=h.comment; note.maxLength=2000; note.placeholder="Private comment";
    const button=document.createElement("button");
    button.textContent="Save comment";
    button.onclick=async()=>{
      const result=await api("comment",{instance:h.instance,comment:note.value});
      entries=result.history;
      button.textContent="Saved";
      render();
    };
    note.oninput=()=>button.textContent="Save comment";
    box.append(title,info,steps,note,button);
    $("entries").append(box);
  }
}
init();
