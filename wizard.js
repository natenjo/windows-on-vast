const $ = id => document.getElementById(id);
const token = location.hash.slice(1) || sessionStorage.wizard;
sessionStorage.wizard = token;
history.replaceState(null, "", "/");
let entries = [], revision, offers = [], selected, selectedExisting, currentPage = 0, keyPreview = "";
let wireguardAvailable = false;
const osNames = {"windows11":"Windows 11","windows-server-2025":"Windows Server 2025","ubuntu-26.10":"Ubuntu 26.10"};
function selectedOs(){return $("osTarget").value||"windows11";}
function selectedNetwork(){return selectedOs()==="ubuntu-26.10"?($("networkMode").value||"tailscale"):"tailscale";}
function updateOsUi(){
  const ubuntu=selectedOs()==="ubuntu-26.10";
  const server2025=selectedOs()==="windows-server-2025";
  const osName=osNames[selectedOs()];
  if(!wireguardAvailable&&selectedNetwork()==="fritz-wireguard")$("networkMode").value="tailscale";
  const wireguard=ubuntu&&selectedNetwork()==="fritz-wireguard";
  $("osSummary").textContent=ubuntu
    ?"Fresh Ubuntu 26.10 with an Xfce/X11 desktop. The entire Linux system disk is erased; CPU socket layout is recorded but does not block Ubuntu. Optional storage mounts at /mnt/hetzner-storage-box and /mnt/hetzner-vhdx."
    :server2025
      ?"Fresh Windows Server 2025 Datacenter Desktop Experience. The entire Linux system disk is erased; CPU topology is recorded but never blocks this Windows Server install."
      :"Fresh Windows 11 install. The entire Linux system disk is erased; Windows checks guest CPU topology before installation.";
  $("networkModeLabel").hidden=!ubuntu;
  $("networkModeNote").hidden=!ubuntu;
  $("networkModeNote").textContent=wireguard
    ?"Uses the saved FRITZ!Box profile as a split tunnel. This profile represents one FRITZ!Box peer; use it for one active Vast VM at a time. Moonlight pairing can run automatically when the tunnel is ready."
    :"Tailscale requires you to approve the VM in your browser. The Wizard can then pair Moonlight from this computer.";
  $("pairLabel").hidden=false;
  $("pairLabel").lastChild.textContent=wireguard
    ?" Pair Moonlight on this computer when the FRITZ!Box tunnel is ready"
    :ubuntu?" Pair Moonlight after you sign in to Tailscale"
    :" Pair Moonlight on this computer after Tailscale sign-in";
  $("smbText").textContent=ubuntu?"Mount the SMB share at /mnt/hetzner-storage-box":"Install an SMB desktop shortcut (H:)";
  $("vhdxText").textContent=ubuntu?"Also mount the NTFS VHDX read/write at /mnt/hetzner-vhdx":"Also mount one NTFS VHDX read/write as S:";
  $("rent").textContent=selectedExisting?`Install ${osName} on existing instance`:`Rent and install ${osName}`;
  if(selectedExisting){
    $("confirmLabel").textContent=`Type DEPLOY ${selectedExisting} to erase this VM's system disk and install ${osName}`;
    $("actionHeading").textContent="03 · Review existing rental";
    $("actionDescription").textContent=`No new Vast rental will be created. The selected ${osName} setup erases the system disk on instance ${selectedExisting}. Existing data on that disk will be lost. The Wizard checks that the endpoint is a KVM guest and tests UDP before any disk change.${server2025?" It records CPU topology but does not reject the layout.":ubuntu?" It records CPU topology without blocking Ubuntu.":" It blocks unsupported Windows 11 CPU layouts before erasing the disk."}`;
  }else if(selected){
    $("confirmLabel").textContent=`Type RENT ${selected} to confirm`;
    $("actionHeading").textContent="03 · Review and rent";
    $("actionDescription").textContent=`Starts a paid rental. Before changing the disk, the Wizard verifies KVM/systemd${ubuntu&&wireguard?" and validates the saved FRITZ!Box WireGuard profile":" and tests Tailscale UDP"}${server2025?"; CPU topology is recorded but does not block Windows Server 2025":ubuntu?"; CPU topology is recorded but does not block Ubuntu":"; Windows 11 CPU topology is checked before disk changes"}. The selected ${osName} installer erases the guest's Linux system disk. Keep this program running. Stop or destroy the instance in Vast to manage charges. Storage can still accrue while stopped.`;
  }
}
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
  $("osTarget").value=data.os_target||"windows11";
  wireguardAvailable=!!data.wireguard_available;
  $("networkMode").value=data.network_mode||"tailscale";
  $("networkMode").querySelector('option[value="fritz-wireguard"]').disabled=!wireguardAvailable;
  if(!wireguardAvailable&&selectedNetwork()==="fritz-wireguard")$("networkMode").value="tailscale";
  updateOsUi();
  $("osTarget").onchange=updateOsUi;
  $("networkMode").onchange=updateOsUi;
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
function confirmCommentDeletion(shared){
  return confirm(shared
    ? "Delete this comment everywhere it appears in the Wizard?"
    : "Delete this comment?");
}
function rentalComments(rental){
  const panel=document.createElement("section");
  panel.className="comment-list";
  const heading=document.createElement("h3");
  heading.textContent="Private comments";
  panel.append(heading);

  function editor(label, value, save, shared=false){
    const wrapper=document.createElement("section");
    wrapper.className="comment-entry";
    const header=document.createElement("div");
    header.className="rental-comment-header";
    const title=document.createElement("strong");
    title.textContent=label;
    const edit=document.createElement("button");
    edit.type="button";
    const remove=document.createElement("button");
    remove.type="button";
    remove.textContent="Delete";
    header.append(title,edit,remove);
    const body=document.createElement("p");
    body.className="comment-body";

    const form=document.createElement("div");
    form.className="comment-editor";
    form.hidden=true;
    const input=document.createElement("textarea");
    input.setAttribute("aria-label",label);
    input.maxLength=10000;
    const submit=document.createElement("button");
    submit.type="button";
    submit.textContent="Save comment";
    const cancel=document.createElement("button");
    cancel.type="button";
    cancel.className="alt";
    cancel.textContent="Cancel";
    form.append(input,submit,cancel);

    const status=document.createElement("small");
    status.setAttribute("role","status");
    function showComment(){
      const exists=Boolean(value.trim());
      body.textContent=exists ? value : "No rental comment yet.";
      edit.textContent=exists ? "Edit" : "Add comment";
      remove.hidden=!exists;
      header.hidden=false;
      body.hidden=false;
      form.hidden=true;
    }
    edit.onclick=()=>{
      input.value=value;
      status.textContent="";
      header.hidden=true;
      body.hidden=true;
      form.hidden=false;
      input.focus();
    };
    cancel.onclick=()=>{showComment();edit.focus();};

    async function persist(comment, deleted=false){
      edit.disabled=remove.disabled=submit.disabled=cancel.disabled=true;
      status.textContent="";
      try{
        await save(comment,deleted);
        value=comment;
        showComment();
        status.textContent=deleted ? "Deleted" : "Saved";
      }catch(error){
        status.textContent=error.message||String(error);
      }finally{
        edit.disabled=remove.disabled=submit.disabled=cancel.disabled=false;
      }
    }
    submit.onclick=()=>persist(input.value);
    remove.onclick=()=>{
      if(confirmCommentDeletion(shared)) persist("",true);
    };
    showComment();
    wrapper.append(header,body,form,status);
    return wrapper;
  }

  panel.append(editor("Rental comment",rental.comment||"",async comment=>{
    const result=await api("rental-comment",{id:rental.id,comment});
    entries=result.history||entries;
    historyList(entries);
  }));
  const related=document.createElement("div");
  related.className="comment-list";
  function showRelated(comments){
    related.replaceChildren();
    for(const note of comments){
      const ids=[["Machine",note.machine_id],["Host",note.host_id],["Offer",note.offer_id]]
        .filter(([,id])=>id!=null).map(([name,id])=>name+" "+id);
      const label=[(note.source||"Comment").replaceAll("-"," "),...ids].join(" · ");
      const reference={source:note.source};
      for(const field of ["offer_id","machine_id","host_id","instance_id","run","observed_at","updated_at"]){
        if(note[field]!=null) reference[field]=note[field];
      }
      related.append(editor(label,note.manual_comment??note.comment??"",async (comment,deleted)=>{
        const result=await api("edit-rental-related-comment",{id:rental.id,reference,comment,delete:deleted});
        showRelated(result.private_comments||[]);
      },true));
    }
  }
  showRelated(rental.private_comments||[]);
  panel.append(related);
  return panel;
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
    if(item.ssh_command){
      const sshRow=document.createElement("div");sshRow.className="ssh-command";
      const command=document.createElement("input");
      command.readOnly=true;command.value=item.ssh_command;command.spellcheck=false;
      command.setAttribute("aria-label",`Direct SSH command for instance ${item.id}`);
      const copy=document.createElement("button");copy.type="button";copy.className="alt";copy.textContent="Copy SSH command";
      copy.onclick=async()=>{
        try{
          await navigator.clipboard.writeText(command.value);
          copy.textContent="Copied";
        }catch{
          command.focus();
          command.select();
          copy.textContent="Selected for copying";
        }
      };
      sshRow.append(command,copy);
      card.append(sshRow);
    }
    card.append(rentalComments(item));
    const actions=document.createElement("div");actions.className="instance-actions";
    const image=String(item.image_uuid||item.image_name||"").toLowerCase();
    const isKvm=image.includes("vastai/kvm")||/(^|\/)kvm(?:[:/@]|$)/.test(image);
    const ssh=(item.ports||{})["22/tcp"]||[];
    const canDeploy=item.actual_status==="running"&&isKvm&&ssh.length>0&&!!item.public_ipaddr;
    if(canDeploy){
      const deploy=document.createElement("button");deploy.textContent=`Install ${osNames[selectedOs()]} on this instance`;
      deploy.onclick=()=>{
        selectedExisting=item.id;selected=null;$("confirmation").value=`DEPLOY ${item.id}`;
        updateOsUi();
        deploy.textContent=`Install ${osNames[selectedOs()]} on this instance`;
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
      for(const field of ["offer_id","machine_id","host_id","instance_id","run","observed_at","updated_at"]){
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
      updateOsUi();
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
        const remove=document.createElement("button");
        remove.type="button";
        remove.className="alt comment-delete";
        remove.textContent="Delete this comment";
        remove.onclick=async()=>{
          if(!confirmCommentDeletion(true)) return;
          remove.disabled=true;
          try{
            if(previous.kind==="history"){
              const result=await api("comment",{instance:previous.instance,comment:""});
              if(!result.history) throw new Error("The Wizard is busy. Try again after deployment.");
              entries=result.history;
              historyList(entries);
            }else{
              const result=await api("edit-previous-comment",{id:o.id,revision,reference:previous.reference,delete:true});
              for(const offer of offers){
                offer.private_comments=(offer.private_comments||[]).filter(comment=>
                  !Object.entries(previous.reference).every(([key,value])=>String(comment[key])===String(value)));
              }
              o.private_comments=result.private_comments||[];
            }
            render();
            await refreshInstances();
          }catch(error){
            $("error").textContent=error?.message||String(error);
          }finally{remove.disabled=false;}
        };
        item.append(remove);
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
  const data = {id:selectedExisting??selected, revision, comment:$("comment").value, os_target:selectedOs()};
  data.network_mode=selectedNetwork();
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
function tailscaleLoginUrl(value){
  return /^https:\/\/login\.tailscale\.com\/a\/[A-Za-z0-9_-]+$/.test(value) ? value : null;
}

function renderDeploymentEvent(event){
  const item=document.createElement("li");
  const time=event.time ? (event.approximate ? "≈" : "") + new Date(event.time).toLocaleString() : "Time unknown";
  item.textContent=`${time} · ${event.message}`;
  const url=tailscaleLoginUrl(event.link);
  if(url){
    const link=document.createElement("a");
    link.href=url;link.target="_blank";link.rel="noopener noreferrer";link.textContent="Sign in to Tailscale";
    item.append(" · ",link);
  }
  return item;
}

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
  steps.replaceChildren(...(s.events||[]).map(renderDeploymentEvent));
  const url=tailscaleLoginUrl(s.link);
  $("login").hidden = !url;
  if(url) $("login").href = url; else $("login").removeAttribute("href");
  const checkTailscale=$("checkTailscale");
  checkTailscale.hidden=!(s.stage==="done"&&s.ubuntu_tailscale&&s.instance);
  checkTailscale.dataset.instance=s.instance??"";
  const pairMoonlight=$("pairMoonlight");
  pairMoonlight.hidden=!(s.stage==="done"&&s.ubuntu_setup&&s.instance);
  pairMoonlight.dataset.instance=s.instance??"";
  const rebootWindows=$("rebootWindows");
  rebootWindows.hidden=!(s.windows_reboot&&s.instance&&["error","done"].includes(s.stage));
  rebootWindows.dataset.instance=s.instance??"";
  $("restartSearch").hidden = !["error","destroyed","done"].includes(s.stage);
  const cleanup = $("cleanup");
  cleanup.hidden = s.stage !== "error" || !s.instance;
  if (!cleanup.hidden) {
    $("deletePhrase").textContent = "DELETE " + s.instance;
    $("deleteInstance").textContent = "Permanently delete instance " + s.instance;
  }
  $("cpuReview").hidden = s.stage !== "cpu-review";
  if (s.stage === "cpu-review") {
    $("cpuReview").dataset.instance = s.instance;
    $("cpuDeadline").textContent = "Without a decision, the Wizard will delete this rental at " +
      new Date(s.cpu_deadline).toLocaleString() + ".";
  }
  if (["working", "cpu-review"].includes(s.stage)) setTimeout(poll, 2500);
}
async function submitCpuDecision(decision) {
  $("cpuContinue").disabled = $("cpuDelete").disabled = true;
  $("cpuReviewError").textContent = "";
  try {
    await api("cpu-decision", {id: $("cpuReview").dataset.instance, decision});
  } catch (error) {
    $("cpuReviewError").textContent = error.message || String(error);
  } finally {
    $("cpuContinue").disabled = $("cpuDelete").disabled = false;
  }
}
$("cpuContinue").onclick = () => submitCpuDecision("continue");
$("cpuDelete").onclick = () => submitCpuDecision("delete");

const rebootWindowsButton=$("rebootWindows");
rebootWindowsButton.onclick=async()=>{
  const instance=rebootWindowsButton.dataset.instance;
  if(!instance||!confirm(`Restart Vast instance ${instance}? Active connections will close.`))return;
  rebootWindowsButton.disabled=true;
  try{
    await api("windows-reboot",{id:instance,confirmation:`REBOOT ${instance}`});
    await poll();
  }finally{rebootWindowsButton.disabled=false;}
};
$("checkTailscale").onclick=async()=>{
  const button=$("checkTailscale");
  button.disabled=true;
  try{
    await api("ubuntu-tailscale",{id:button.dataset.instance});
    historyList((await api("init")).history);
    await poll();
  }finally{button.disabled=false;}
};
$("pairMoonlight").onclick=async()=>{
  const button=$("pairMoonlight");
  button.disabled=true;
  try{
    await api("ubuntu-pair",{id:button.dataset.instance});
    historyList((await api("init")).history);
    await poll();
  }finally{button.disabled=false;}
};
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
  await api("preferences", {timezone:$("timezone").value, keyboard:$("keyboard").value,
    os_target:selectedOs(),network_mode:selectedNetwork()});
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
      steps.append(...(run.events||[]).map(renderDeploymentEvent));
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
