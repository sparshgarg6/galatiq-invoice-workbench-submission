"use strict";
const $ = id => document.getElementById(id);
const add = (parent, tag, value, className) => {
  const e = document.createElement(tag);
  if (value !== undefined) e.textContent = value;
  if (className) e.className = className;
  parent.append(e);
  return e;
};
const labels = {SIMULATED_PAID:"Simulated paid", REJECTED:"Rejected", REVIEW:"Needs review", DUPLICATE:"Duplicate"};
const names = {ingest:"Document intake", inventory:"Inventory and reconciliation", vp_review:"VP policy and critique", payment:"Mock payment ledger"};
const currency = (n, code) => n == null ? "—" : /^[A-Z]{3}$/.test(code)
  ? new Intl.NumberFormat("en-US",{style:"currency",currency:code}).format(n/100) : String(n/100);
const badge = (p,outcome) => { const e=add(p,"span",labels[outcome] || outcome,"chip"); e.dataset.kind=outcome; };
let history = [];
function select(index) {
  const row=history[index];
  const root=$("detail");
  root.replaceChildren();
  Array.from($("list").querySelectorAll("button")).forEach((b,i)=>b.setAttribute("aria-current", String(i===index)));
  if (!row) return void add(root,"p","Run an invoice to see the evidence and decision trail.");
  badge(root,row.outcome);
  const v=row.invoice;
  add(root,"h2",v?.number || row.source);
  add(root,"p",v ? (v.vendor || "Missing vendor") + " · " + currency(v.total,v.currency) + " · Due " + (v.due || "unknown"):row.source);
  if (row.receipt) add(root,"p","Mock receipt: "+row.receipt,"muted");
  if (row.findings.length) {
    add(root,"h3","What needs attention");
    const ul=add(root,"ul"); row.findings.forEach(f=>add(ul,"li",f.detail));
  }
  if (v?.lines.length) {
    const t=add(root,"table"), h=add(add(t,"thead"),"tr"), tbody=add(t,"tbody");
    ["Item","Quantity","Unit price"].forEach(x=>add(h,"th",x).scope="col");
    v.lines.forEach(l=>{const tr=add(tbody,"tr"); [l.item,l.quantity ?? "—",currency(l.price,v.currency)].forEach(s=>add(tr,"td",s));});
  }
  add(root,"h3","Decision trail");
  const ol=add(root,"ol");
  row.timeline.forEach(s=>{
    const li=add(ol,"li",names[s.stage] + (s.status ? " · " + (labels[s.status] || s.status) : ""));
    (s.corrections || []).forEach(c=>add(li,"small",c));
    if(s.critique) {
      const c=s.critique;
      const dispositions={reject:"reject",human_review:"human review",eligible_for_mock_payment:"eligible for mock payment"};
      const draft=dispositions[s.draft_disposition];
      if(draft) add(li,"small","Draft decision: " + draft);
      const status=c.status==="unavailable" ? "unavailable" : c.recommendation==="hold" ? "suggested hold" : "no change";
      const prefix=c.status==="validated_output" ? "Model advice (not verified against source) · " : "";
      add(li,"small",prefix + (c.model || c.source) + " · " + status + ": " + c.reason);
      (c.checks || []).forEach(x=>add(li,"small","Checked: " + x));
      const rounds=(s.critique_rounds || []).length;
      if(rounds > 1) add(li,"small","Critique loop: " + rounds + " rounds before the decision settled");
    }
  });
}
async function output(path, opts) {
  const r=await fetch(path, opts);
  const data=await r.json();
  if(!r.ok) throw new Error(data.error || "Request failed.");
  return data;
}
async function refresh() {
  history=await output("/api/history");
  $("count").textContent=history.length ? history.length + " recent runs" : "No runs yet";
  $("list").replaceChildren();
  history.forEach((row,index)=>{
    const b=add(add($("list"),"li"),"button",undefined,"invoice");
    badge(b,row.outcome); add(b,"div",row.invoice?.number || row.source);
    add(b,"small",row.invoice?.vendor || row.source);
    b.addEventListener("click",()=>select(index));
  });
  select(0);
}
async function run(url, body) {
  $("run").disabled=$("upload").disabled=true;
  $("status").textContent="Processing locally…";
  try {
    const result=await output(url,{method:"POST",...(body ? {body,headers:{"Content-Type":"application/octet-stream"}} : {})});
    await refresh();
    $("status").textContent=labels[result.outcome] + " · " + result.source;
  } catch(e) { $("status").textContent=e.message; }
  finally { $("run").disabled=!$("fixtures").value; $("upload").disabled=false; }
}
$("run").addEventListener("click",()=>run("/api/sample?name="+encodeURIComponent($("fixtures").value)));
$("upload").addEventListener("click",()=>{
  const file=$("file").files[0];
  if(!file) { $("status").textContent="Choose a file first."; return; }
  run("/api/run?name="+encodeURIComponent(file.name),file);
});
Promise.all([refresh(),output("/api/samples").then(items=>{
  items.forEach(n=>{const o=add($("fixtures"),"option",n);o.value=n;});
  if(!items.length) add($("fixtures"),"option","No fixtures installed").value="";
  $("run").disabled=!items.length;
})]).catch(e=>$("status").textContent=e.message);
