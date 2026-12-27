const $ = id => document.getElementById(id);
const token = location.hash.slice(1) || sessionStorage.wizard;
sessionStorage.wizard = token;
history.replaceState(null, "", "/");
let revision, offers = [], selected, fingerprint;
async function api(action, data = {}) {
  $("error").textContent = "";
  const reply = await fetch("/api/" + action, {method:"POST",
    headers:{"Content-Type":"application/json","X-Wizard":token}, body:JSON.stringify(data)});
  if (reply.status === 403) throw Error("Open the private link printed by wizard.py.");
  const result = await reply.json();
  if (result.error) throw Error(result.error);
  return result;
}
window.addEventListener("unhandledrejection", e => $("error").textContent = e.reason.message);
const titles = {disk:"SSD size · GB",ram:"Min RAM · GB",vram:"Min VRAM · GB",cores:"Min vCPU",
  download:"Min down · Mbps",upload:"Min up · Mbps"};
async function init(){
  const data = await api("init");
  if(data.stage) return poll();
  if(data.last) $("notice").textContent = "Last instance: " + data.last + ". Check Vast before renting another.";
  $("key").placeholder = data.key ? "Saved locally · enter a replacement only if needed" : "Required for search and rental";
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
const usd = value => "$" + value.toFixed(5);
$("filters").onsubmit = async e => {
  e.preventDefault();
  $("results").hidden = true;
  const data = {key:$("key").value};
  for(const id in titles) data[id] = +$(id).value;
  const button = e.target.querySelector("button");
  button.disabled = true;
  try {
    const result = await api("search",data);
    offers = result.rows;
    revision = result.revision;
    $("key").value = "";
    $("key").required = false;
    $("key").placeholder = "Saved locally";
    $("results").hidden = false;
    render();
  } finally { button.disabled = false; }
};
$("filters").oninput = () => $("results").hidden = true;
$("filter").oninput = render;
function render(){
  const rows = $("rows");
  rows.replaceChildren();
  for(const o of offers){
    const fields = [o.geolocation,o.gpu_name+" / "+(o.gpu_ram/1000).toFixed(1),
      o.cpu_name+" / "+o.cpu_cores_effective,(o.cpu_ram/1000).toFixed(1),Math.floor(o.disk_space),
      Math.floor(o.inet_down)+" / "+Math.floor(o.inet_up),(o.reliability*100).toFixed(1)+"%",
      usd(o.dph_base),usd(o.storage_total_cost),usd(o.dph_total),usd(o.inet_down_cost)+" / "+usd(o.inet_up_cost)];
    if(![o.id,...fields].join(" ").toLowerCase().includes($("filter").value.trim().toLowerCase())) continue;
    const row = rows.insertRow();
    const button = document.createElement("button");
    button.textContent = o.id;
    button.onclick = () => {
      selected = o.id;
      $("confirmation").value = "";
      $("confirmLabel").textContent = "Type RENT "+selected+" to confirm";
      $("search").hidden = true; $("options").hidden = false;
      $("summary").textContent = [selected,...fields.slice(0,3),$("disk").value+" GB SSD",
        usd(o.dph_total)+"/h including storage","Traffic in/out "+fields.at(-1)+" per GB"].join(" · ");
      scrollTo(0,0);
    };
    row.insertCell().append(button);
    for(const text of fields) row.insertCell().textContent = text;
  }
  $("count").textContent = rows.rows.length+" offers · USD · Lowest total hourly price first";
}
$("back").onclick = () => { $("search").hidden=false; $("options").hidden=true; };
$("rent").onclick = async () => {
  const data = {id:selected, revision};
  for(const id of ["share","user","password","path","confirmation"]) data[id] = $(id).value;
  for(const id of ["smb","vhdx","pair"]) data[id] = $(id).checked;
  $("rent").disabled = $("back").disabled = true;
  try {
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
init();
