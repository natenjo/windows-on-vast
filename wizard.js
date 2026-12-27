const $ = id => document.getElementById(id);
const token = location.hash.slice(1) || sessionStorage.wizard;
sessionStorage.wizard = token;
history.replaceState(null, "", "/");
let entries = [], revision, offers = [], selected, selectedExisting, currentPage = 0, keyPreview = "";
let lastStatusResponseAt = 0;
function updateStatusFreshness(){
  const label=$("statusUpdated");
  if(!label)return;
  if(!lastStatusResponseAt){label.textContent="Waiting for the first status response from the Wizard server…";return;}
  const age=Math.max(0,Math.floor((Date.now()-lastStatusResponseAt)/1000));
  const elapsed=age<2?"just now":age<60?`${age}s ago`:`${Math.floor(age/60)}m ${age%60}s ago`;
  label.textContent=`Last status response from the Wizard server: ${new Date(lastStatusResponseAt).toLocaleString()} · ${elapsed}`;
}
setInterval(updateStatusFreshness,1000);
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
  historyList(data.history);
  refreshInstances();
  for(const [id,items] of [["timezone",data.zones],["keyboard",data.layouts]]){
    for(const text of items) $(id).add(new Option(text,text));
    $(id).value=data[id];
  }
  keyPreview = data.key_preview || "";
  $("europeOnly").checked = !!data.europe_only;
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
  if(data.stage && data.stage !== "idle") return poll();
}
async function refreshInstances(){
  const status=$("instanceStatus"), button=$("refreshInstances");
  status.textContent="Loading rented instances from Vast…";
  button.disabled=true;
  try{
    const data=await api("instances");
    renderInstances(data.instances||[]);
  }catch(error){
    status.textContent="Could not load rented instances. Check the Wizard API connection, then refresh.";
    $("error").textContent=error?.message||String(error);
  }finally{button.disabled=false;}
}
function renderInstances(list){
  const root=$("instanceRows"); root.replaceChildren();
  $("instanceStatus").textContent=list.length ? `${list.length} rented instance${list.length===1?"":"s"} · prices are current API values` : "No rented instances found.";
  for(const item of list){
    const card=document.createElement("article"); card.className="offer";
    const head=document.createElement("div"); head.className="offer-head";
    const title=document.createElement("strong"); title.textContent=`Instance ${item.id}`;
    const status=document.createElement("span"); status.className="badge"; status.textContent=item.actual_status||"status unknown";
    const ids=document.createElement("span"); ids.className="ids"; ids.textContent=`Machine ${item.machine_id??"?"} · Host ${item.host_id??"?"}`;
    head.append(title,status,ids); card.append(head);
    const specs=document.createElement("div"); specs.className="specs";
    const values=[
      ["Label",item.label], ["Location",item.geolocation], ["Image",item.image_uuid||"Unknown"],
      ["GPU",item.gpu_name], ["VRAM",item.gpu_ram?`${(item.gpu_ram/1000).toFixed(1)} GB`:"Unknown"],
      ["CPU",item.cpu_name], ["vCPU",item.cpu_cores_effective??item.cpu_cores],
      ["RAM",item.cpu_ram?`${(item.cpu_ram/1000).toFixed(1)} GB`:"Unknown"],
      ["Disk",item.disk_space?`${item.disk_space} GB`:"Unknown"],
      ["Total / h",item.dph_total==null?"Unknown":usd(item.dph_total)],
      ["Traffic in / out per GB",`${usd(item.inet_down_cost)} / ${usd(item.inet_up_cost)}`],
      ["Address",item.public_ipaddr||"Unknown"]
    ];
    for(const [name,value] of values){const row=document.createElement("div");row.className="spec";const key=document.createElement("b");key.textContent=name+":";const val=document.createElement("span");val.textContent=value??"Unknown";row.append(key,val);specs.append(row);}
    card.append(specs);
    const actions=document.createElement("div");actions.className="instance-actions";
    const image=String(item.image_uuid||item.image_name||"").toLowerCase();
    const isKvm=image.includes("vastai/kvm")||/(^|\/)kvm(?:[:/@]|$)/.test(image);
    const ssh=(item.ports||{})["22/tcp"]||[];
    const canDeploy=item.actual_status==="running"&&isKvm&&ssh.length>0&&!!item.public_ipaddr;
    if(canDeploy){
      const deploy=document.createElement("button");deploy.textContent="Deploy Windows on this instance";
      deploy.onclick=()=>{
        selectedExisting=item.id;selected=null;$("confirmation").value=`DEPLOY ${item.id}`;
        $("confirmLabel").textContent=`Type DEPLOY ${item.id} to erase this VM's system disk and install Windows`;
        $("actionHeading").textContent="03 · Review existing rental";
        $("actionDescription").textContent=`No new Vast rental will be created. Before Windows setup, the wizard checks the Linux CPU topology and Tailscale UDP readiness. It then pins the first SSH host key automatically and erases the system disk on instance ${item.id}. Existing data on that disk will be lost.`;
        $("rent").textContent="Deploy Windows on existing instance";
        $("search").hidden=true;$("options").hidden=false;$("progress").hidden=true;scrollTo(0,0);
      };
      actions.append(deploy);
    }else{
      const note=document.createElement("small");
      note.textContent=item.actual_status!=="running"?"Start this instance in Vast before deploying; compute billing resumes then.":!isKvm?"Deploy is disabled because Vast does not identify this as a KVM image.":"Direct TCP SSH port 22 is not mapped.";
      actions.append(note);
    }
    const confirmation=document.createElement("input");confirmation.placeholder=`Type DESTROY ${item.id}`;confirmation.setAttribute("aria-label",`Type DESTROY ${item.id} to confirm`);
    const destroy=document.createElement("button");destroy.className="alt";destroy.textContent="Destroy rental";
    destroy.onclick=async()=>{
      const phrase=`DESTROY ${item.id}`;
      if(confirmation.value!==phrase){$("error").textContent=`Type ${phrase} in the field first.`;return;}
      if(!confirm(`Permanently destroy Vast instance ${item.id} and its disk? This cannot be undone.`))return;
      destroy.disabled=true;
      try{await api("destroy-instance",{id:item.id,confirmation:confirmation.value});await refreshInstances();historyList((await api("init")).history);const current=await api("status");if(String(current.instance)===String(item.id))await poll();}
      finally{destroy.disabled=false;}
    };
    actions.append(confirmation,destroy);card.append(actions);root.append(card);
  }
}
$("refreshInstances").onclick=refreshInstances;
function storage(){
  $("storage").disabled = !$("smb").checked;
  $("path").disabled = !$("vhdx").checked;
}
$("smb").onchange = $("vhdx").onchange = storage;
const usd = value => Number.isFinite(Number(value)) ? "$" + Number(value).toFixed(5) : "Unknown";
$("filters").onsubmit = async e => {
  e.preventDefault();
  $("results").hidden = true;
  const data = {key:$("key").value,europe_only:$("europeOnly").checked};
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
      return {
        kind:"history", instance:h.instance,
        scope:`Machine ${hardware.machine_id ?? "?"} / Host ${hardware.host_id ?? "?"}`,
        comment:h.comment
      };
    });
    const offerComments = (o.private_comments||[]).map(h=>{
      const when=h.observed_at ? ` · ${new Date(h.observed_at).toLocaleString()}` : "";
      const source=h.source||"user-offer";
      const ids=[];
      for(const field of ["offer_id","machine_id","host_id"]){if(h[field]!=null)ids.push(`${field.replace("_id","").replace(/^./,c=>c.toUpperCase())} ${h[field]}`);}
      const sourceLabel=source.split("-").map(part=>part.charAt(0).toUpperCase()+part.slice(1)).join(" ");
      const scope=source==="linux-preflight" ? `Host ${h.host_id} · Linux preflight${when}` :
        source==="user-offer" ? `Offer ${h.offer_id}` : `${sourceLabel}${ids.length?` · ${ids.join(" · ")}`:""}${when}`;
      const reference={source};
      for(const field of ["offer_id","machine_id","host_id","instance_id","run"]){
        if(h[field]!=null) reference[field]=h[field];
      }
      return {kind:"offer",scope,reference,comment:h.manual_comment??h.comment??""};
    });
    const comments = [...historyComments,...offerComments];
    const card = document.createElement("article");
    card.className = "offer";
    const head = document.createElement("div");
    head.className = "offer-head";
    const button = document.createElement("button");
    button.textContent = `Offer ${o.id}`;
    button.onclick = () => {
      selected = o.id; selectedExisting=undefined;
      $("confirmation").value = "";
      $("confirmLabel").textContent = `Type RENT ${selected} to confirm`;
      $("actionHeading").textContent="03 · Review and rent";
      $("actionDescription").textContent="Starts a paid rental. Before changing the disk, the wizard checks Linux CPU topology and Tailscale UDP readiness, then pins the first SSH host key automatically. Windows Setup erases the new guest's Linux disk. Keep this program running. Stop or destroy the instance in Vast to manage charges. Storage can still accrue while stopped.";
      $("rent").textContent="Rent and set up Windows";
      $("search").hidden = true; $("options").hidden = false;
      $("summary").textContent = `Offer ${o.id} · Machine ${o.machine_id} · Host ${o.host_id} · ${o.geolocation} · ${o.gpu_name} · ${o.cpu_name} · ${o.cpu_cores_effective} advertised vCPU · ${$("disk").value} GB · ${usd(o.dph_total)}/h total · UDP 41641 mapping requested`;
      scrollTo(0,0);
    };
    const label = document.createElement("span"); label.className="badge"; label.textContent=badge;
    const ids = document.createElement("span"); ids.className="ids"; ids.textContent=`Machine ${o.machine_id} · Host ${o.host_id}`;
    head.append(button,label,ids); card.append(head);
    const specs = document.createElement("div"); specs.className="specs";
    const values = [
      ["Location",o.geolocation], ["GPU / VRAM",`${o.gpu_name} · ${(o.gpu_ram/1000).toFixed(1)} GB`],
      ["CPU model",o.cpu_name], ["Host vCPU count",o.cpu_cores ?? "Unknown"],
      ["Advertised vCPU",o.cpu_cores_effective],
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
    const ownRentals=o.host_account_rental_count==null ? "your rental count unavailable" :
      `your rentals: ${o.host_account_rental_count}`;
    const hostStats=document.createElement("p"); hostStats.className="host-stats";
    hostStats.textContent=`Host activity: ${o.host_offer_count??0} matching offer${o.host_offer_count===1?"":"s"} in this API search · ${ownRentals}.`;
    card.append(hostStats);
    const note=document.createElement("div"); note.className="comment";
    const noteLabel=document.createElement("b"); noteLabel.textContent="Previous comments:";
    note.append(noteLabel);
    if(!comments.length){
      const empty=document.createElement("span"); empty.textContent="No comments for this machine or host."; note.append(empty);
    }else{
      const commentList=document.createElement("div"); commentList.className="comment-list";
      for(const previous of comments){
        const item=document.createElement("section"); item.className="comment-entry";
        const scope=document.createElement("strong"); scope.className="comment-scope"; scope.textContent=previous.scope;
        const body=document.createElement("p"); body.className="comment-body"; body.textContent=previous.comment;
        item.append(scope,body);
        if(!(previous.kind==="offer"&&previous.reference?.source==="user-offer")){
          const edit=document.createElement("details"); edit.className="comment-editor";
          const editSummary=document.createElement("summary"); editSummary.textContent="Edit previous comment";
          const editInput=document.createElement("textarea"); editInput.maxLength=10000; editInput.value=previous.comment;
          editInput.placeholder="Edit this saved comment";
          const savePrevious=document.createElement("button"); savePrevious.type="button"; savePrevious.textContent="Save comment";
          savePrevious.onclick=async()=>{
            savePrevious.disabled=true;
            try{
              if(previous.kind==="history"){
                const result=await api("comment",{instance:previous.instance,comment:editInput.value});
                entries=result.history||entries;
              }else{
                const result=await api("edit-previous-comment",{id:o.id,revision,reference:previous.reference,comment:editInput.value});
                o.private_comments=result.private_comments||[];
              }
              render();
            }catch(error){
              $("error").textContent=error?.message||String(error);
            }finally{savePrevious.disabled=false;}
          };
          edit.append(editSummary,editInput,savePrevious); item.append(edit);
        }
        commentList.append(item);
      }
      note.append(commentList);
    }
    card.append(note);
    const savedOfferNote=(o.private_comments||[]).find(h=>String(h.offer_id)===String(o.id)&&h.source==="user-offer");
    const editor=document.createElement("details");
    const editorSummary=document.createElement("summary");
    editorSummary.textContent=savedOfferNote ? "Edit private offer comment" : "Add private offer comment";
    const editorLabel=document.createElement("label");
    editorLabel.textContent="Private note for this offer (saved on this computer)";
    const editorInput=document.createElement("textarea");
    editorInput.maxLength=10000; editorInput.value=savedOfferNote?.comment||"";
    editorInput.placeholder="For example: rental failed, unusual network behavior, or host notes";
    const saveButton=document.createElement("button");
    saveButton.type="button"; saveButton.textContent="Save offer comment";
    saveButton.onclick=async()=>{
      saveButton.disabled=true;
      try{
        const result=await api("offer-comment",{id:o.id,revision,comment:editorInput.value});
        o.private_comments=result.private_comments||[];
        render();
      }catch(error){
        $("error").textContent=error?.message||String(error);
      }finally{saveButton.disabled=false;}
    };
    editor.append(editorSummary,editorLabel,editorInput,saveButton); card.append(editor);
    container.append(card);
  }
}
$("previous").onclick = () => { currentPage=Math.max(0,currentPage-1); render(); };
$("next").onclick = () => { currentPage++; render(); };
window.addEventListener("resize", () => { if (!$("results").hidden) render(); });
$("back").onclick = () => { $("search").hidden=false; $("options").hidden=true; };
$("rent").onclick = async () => {
  const data = {id:selectedExisting??selected, revision, comment:$("comment").value};
  for(const id of ["share","user","password","path","confirmation"]) data[id] = $(id).value;
  for(const id of ["smb","vhdx","pair"]) data[id] = $(id).checked;
  $("rent").disabled = $("back").disabled = true;
  try {
    await defaults();
    await api(selectedExisting?"reuse-instance":"rent",data);
    $("password").value = "";
    await poll();
  } finally { $("rent").disabled = $("back").disabled = false; }
};
async function poll(){
  $("search").hidden = $("options").hidden = true;
  $("progress").hidden = false;
  let s;
  try{
    s = await api("status");
    lastStatusResponseAt=Date.now();
    updateStatusFreshness();
  }catch(error){
    $("error").textContent=error?.message||String(error);
    updateStatusFreshness();
    if(!$("progress").hidden)setTimeout(poll,5000);
    return;
  }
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
  $("restartSearch").hidden = !["error","destroyed","done"].includes(s.stage);
  const cleanup = $("cleanup");
  cleanup.hidden = s.stage !== "error" || !s.instance;
  if (!cleanup.hidden) {
    $("deletePhrase").textContent = "DELETE " + s.instance;
    $("deleteInstance").textContent = "Permanently delete instance " + s.instance;
  }
  if(s.stage === "working") setTimeout(poll, 2500);
}
$("restartSearch").onclick=()=>{$("progress").hidden=true;$("options").hidden=true;$("search").hidden=false;};
$("deleteInstance").onclick = async () => {
  const instance = $("deletePhrase").textContent.slice("DELETE ".length);
  if (!confirm(`Permanently delete Vast instance ${instance} and its disk? This cannot be undone.`)) return;
  $("deleteInstance").disabled = true;
  try {
    await api("delete-instance", {confirmation:$("deleteConfirm").value});
    $("deleteConfirm").value = "";
    historyList((await api("init")).history);
    await refreshInstances();
    await poll();
  } finally { $("deleteInstance").disabled = false; }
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
    const linux=h.linux_preflight;
    const tail=h.tailscale_preflight;
    const linuxSummary=linux ? `Linux preflight: ${linux.cpu_count} CPUs, ${linux.sockets} sockets × ${linux.cores_per_socket} cores × ${linux.threads_per_core} threads` : "";
    const tailSummary=tail ? `Tailscale preflight: ${tail.assessment}; UDP ${tail.udp_outbound}; Vast mapping ${tail.vast_udp_host_port||"none"}` : "";
    info.textContent = ["Instance "+h.instance, o.geolocation, o.cpu_name, o.cpu_cores_effective+" advertised vCPUs",
      o.gpu_ram+" MB VRAM", h.disk+" GB disk", o.disk_name, h.timezone, h.keyboard,
      linuxSummary, tailSummary,
      h.windows ? "Windows: "+h.windows.NumberOfLogicalProcessors+" logical CPUs, "+h.windows.NumberOfProcessors+" sockets, "+(h.windows.TotalPhysicalMemory/2**30).toFixed(1)+" GiB RAM" : ""].filter(Boolean).join(" · ");
    const runs=[...(h.runs||[]), ...(h.events?.length?[{run:h.run_number||1,started:h.run_started||h.started,finished:h.finished,status:h.status,events:h.events}]:[])];
    for(const run of runs){
      const runTitle=document.createElement("p");runTitle.className="step-since";
      runTitle.textContent=`Deployment run ${run.run??"?"} · ${run.status||"unknown"} · ${run.started?new Date(run.started).toLocaleString():"time unknown"}`;
      const steps=document.createElement("ol");steps.className="events";
      for(const event of run.events||[]){
        const item=document.createElement("li");
        const time=event.time ? (event.approximate ? "≈" : "") + new Date(event.time).toLocaleString() : "Time unknown";
        item.textContent=`${time} · ${event.message}`;
        steps.append(item);
      }
      box.append(runTitle,steps);
    }
    const note=document.createElement("textarea");
    note.value=h.comment; note.maxLength=10000; note.placeholder="Private comment";
    const button=document.createElement("button");
    button.textContent="Save comment";
    button.onclick=async()=>{
      const result=await api("comment",{instance:h.instance,comment:note.value});
      entries=result.history;
      button.textContent="Saved";
      render();
    };
    note.oninput=()=>button.textContent="Save comment";
    box.append(title,info,note,button);
    $("entries").append(box);
  }
}
init();
