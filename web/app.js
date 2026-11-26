// TAC Copilot UI - vanilla JS. Talks to FastAPI; runs stream back as SSE over fetch().
const $ = (s) => document.querySelector(s);
const state = { cfg: null, key: null, thread: null, issue: null, tab: "triage", busy: false, pending: null };

const PRIO_SEV = { Highest: "P1", High: "P2", Medium: "P3", Low: "P4", Lowest: "P4" };

// ── helpers ────────────────────────────────────────────────────────────────
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
// tiny, safe markdown: escape first, then format
function md(text) {
  const lines = esc(text).split(/\r?\n/);
  let html = "", inList = false;
  for (let line of lines) {
    line = line.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>").replace(/`([^`]+)`/g, "<code>$1</code>");
    const li = line.match(/^\s*(?:[-*]|\d+\.)\s+(.*)$/);
    if (li) { if (!inList) { html += "<ul>"; inList = true; } html += `<li>${li[1]}</li>`; continue; }
    if (inList) { html += "</ul>"; inList = false; }
    const h = line.match(/^#{1,4}\s+(.*)$/);
    if (h) html += `<p><strong>${h[1]}</strong></p>`;
    else if (line.trim()) html += `<p>${line}</p>`;
  }
  return `<div class="md">${html}${inList ? "</ul>" : ""}</div>`;
}
function kv(obj) {
  return `<dl class="kv">${Object.entries(obj).filter(([, v]) => v !== undefined && v !== null && v !== "")
    .map(([k, v]) => `<dt>${esc(k)}</dt><dd>${Array.isArray(v) ? esc(v.join(", ")) : esc(typeof v === "object" ? JSON.stringify(v) : v)}</dd>`).join("")}</dl>`;
}
async function api(path, opts = {}) {
  const r = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  if (!r.ok) throw new Error((await r.text()) || r.statusText);
  return r.json();
}
async function sse(path, body, onEvent) {
  const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  if (!r.ok || !r.body) throw new Error(await r.text());
  const reader = r.body.getReader(), dec = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const chunk = buf.slice(0, i); buf = buf.slice(i + 2);
      const data = chunk.split("\n").filter((l) => l.startsWith("data:")).map((l) => l.slice(5).trim()).join("");
      if (data) onEvent(JSON.parse(data));
    }
  }
}

// ── queue ──────────────────────────────────────────────────────────────────
async function loadConfig() {
  state.cfg = await api("/api/config");
  const c = state.cfg;
  $("#meta").innerHTML = [`Jira: ${c.jira_mode === "real" ? "Atlassian " + c.project : "mock " + c.project}`,
    `agents: ${c.agent_model}`, `writer: ${c.generation_model}`].map((t) => `<span>${esc(t)}</span>`).join("");
  const prod = $("#ntProduct"), ver = $("#ntVersion");
  prod.innerHTML = Object.keys(c.products).map((p) => `<option>${esc(p)}</option>`).join("");
  const fill = () => { ver.innerHTML = c.products[prod.value].map((v) => `<option>${esc(v)}</option>`).join(""); };
  prod.onchange = fill; fill();
}
async function loadTickets() {
  const list = $("#tickets");
  list.innerHTML = `<li class="muted">Loading…</li>`;
  try {
    const items = await api(`/api/tickets?include_done=${$("#showDone").checked}`);
    list.innerHTML = items.length ? "" : `<li class="muted">No tickets. Seed with scripts/seed_tickets.py or click ＋.</li>`;
    for (const t of items) {
      const li = document.createElement("li");
      li.dataset.key = t.key;
      if (t.key === state.key) li.classList.add("active");
      li.innerHTML = `<div class="t-top"><span class="key">${esc(t.key)}</span><span class="pill ${esc(t.severity)}">${esc(t.severity)}</span>
        <span class="pill">${esc(t.status)}</span>${t.pending_approval ? '<span class="pill wait">approval</span>' : ""}</div>
        <div class="t-sum">${esc(t.summary)}</div><div class="t-cust">${esc(t.customer || "")} · ${esc(t.product || "")} ${esc(t.version || "")}</div>`;
      li.onclick = () => selectTicket(t.key);
      list.appendChild(li);
    }
  } catch (e) { list.innerHTML = `<li class="bad">${esc(e.message)}</li>`; }
}

// ── workspace ──────────────────────────────────────────────────────────────
async function selectTicket(key) {
  state.key = key;
  document.querySelectorAll("#tickets li").forEach((li) => li.classList.toggle("active", li.dataset.key === key));
  $("#empty").hidden = true; $("#workspace").hidden = false;
  $("#log").innerHTML = ""; $("#live").textContent = ""; $("#liveAgent").textContent = "";
  resetPipeline();
  await refreshDetail();
}
async function refreshDetail() {
  const d = await api(`/api/tickets/${encodeURIComponent(state.key)}`);
  state.issue = d.issue; state.thread = d.thread;
  const t = d.issue, sev = t.severity || PRIO_SEV[t.priority] || "";
  $("#tKey").textContent = t.key;
  $("#tPrio").textContent = `${sev} · ${t.priority || "-"}`; $("#tPrio").className = `pill ${sev}`;
  $("#tStatus").textContent = t.status || "";
  $("#tSummary").textContent = t.summary;
  $("#tMeta").textContent = `${t.customer || "Unknown customer"} · ${t.product || "?"} ${t.version || ""} · labels: ${(t.labels || []).join(", ") || "none"}`;
  $("#tDesc").textContent = t.description || "";
  const link = $("#tLink");
  if (state.cfg?.jira_url) { link.href = `${state.cfg.jira_url}/browse/${t.key}`; link.hidden = false; } else link.hidden = true;
  for (const a of d.thread.run_steps || []) mark(a, "done");
  showApproval(d.thread.interrupts?.[0] || null);
  renderTab();
}

function resetPipeline() { document.querySelectorAll("#pipeline li").forEach((li) => (li.className = "")); }
function mark(agent, cls) {
  const li = document.querySelector(`#pipeline li[data-agent="${agent}"]`);
  if (!li) return;
  if (cls === "running") document.querySelectorAll("#pipeline li.running").forEach((x) => x !== li && x.classList.remove("running"));
  li.classList.remove("running", "done", "waiting");
  li.classList.add(cls);
}
function log(agent, text, detail = "") {
  const li = document.createElement("li");
  li.innerHTML = `<span class="ag">${esc(agent)}</span>${esc(text)} <span class="detail">${esc(detail)}</span>`;
  $("#log").appendChild(li);
  li.scrollIntoView({ block: "end" });
}

function onEvent(ev) {
  switch (ev.type) {
    case "run_started": case "resumed":
      log("copilot", ev.type === "run_started" ? `run: ${ev.request}` : `resumed: ${ev.decision.approved ? "approved" : "rejected"}`);
      break;
    case "progress": {
      const { type, agent, stage, ...rest } = ev;
      if (agent === "supervisor" && stage === "route") {
        mark("supervisor", "done");
        if (rest.next !== "FINISH") mark(rest.next, "running");
        log("supervisor", `→ ${rest.next}`, rest.reason);
      } else {
        mark(agent, stage === "awaiting_approval" ? "waiting" : "running");
        log(agent, stage, Object.keys(rest).length ? JSON.stringify(rest).slice(0, 220) : "");
      }
      break;
    }
    case "token":
      if (state.liveAgent !== ev.agent) { state.liveAgent = ev.agent; $("#live").textContent = ""; $("#liveAgent").textContent = `· ${ev.agent}`; }
      $("#live").textContent += ev.text;
      $("#live").parentElement.scrollTop = $("#live").parentElement.scrollHeight;
      break;
    case "agent_done": mark(ev.agent, "done"); break;
    case "interrupt": showApproval(ev); log(ev.value.agent, "⏸ waiting for approval", ev.value.title); break;
    case "paused": break;
    case "done": log("copilot", "■ done"); document.querySelectorAll("#pipeline li.running").forEach((li) => li.classList.remove("running")); break;
    case "error": log("error", ev.message); break;
  }
}

async function runStream(path, body) {
  if (state.busy) return;
  setBusy(true); state.liveAgent = null;
  try { await sse(path, body, onEvent); }
  catch (e) { log("error", e.message); }
  finally { setBusy(false); await refreshDetail(); loadTickets(); }
}
function setBusy(b) { state.busy = b; ["#workBtn", "#askBtn", "#apApprove", "#apReject"].forEach((s) => ($(s).disabled = b)); }

// ── approvals (HITL) ───────────────────────────────────────────────────────
function showApproval(intr) {
  const box = $("#approval");
  state.pending = intr;
  if (!intr) { box.hidden = true; return; }
  const v = intr.value, pa = v.proposed_action || {};
  $("#apTitle").textContent = v.title; $("#apSummary").textContent = v.summary || "";
  let editable = null, details = "";
  if (v.type === "reply_approval") {
    editable = pa.reply;
    if (v.qa) details = kv({ "QA verdict": v.qa.verdict, grounded: String(v.qa.grounded), accuracy: v.qa.technical_accuracy, tone: v.qa.tone, issues: v.qa.issues });
  } else if (v.type === "escalation_approval") {
    editable = pa.handoff;
    details = kv({ tier: pa.tier, label: pa.label, SLA: pa.sla ? `${pa.sla.state} (${pa.sla.pct_used ?? "?"}% used)` : "" });
  } else {
    details = `<pre>${esc(JSON.stringify(pa, null, 2))}</pre>`;
  }
  $("#apDetails").innerHTML = details;
  $("#apText").hidden = $("#apEditLabel").hidden = editable == null;
  $("#apText").value = editable ?? "";
  $("#apComment").value = "";
  box.hidden = false;
  mark(v.agent, "waiting");
}
function decide(approved) {
  const v = state.pending?.value; if (!v) return;
  const text = $("#apText").value;
  const original = v.proposed_action?.reply ?? v.proposed_action?.handoff;
  const body = { approved, comment: $("#apComment").value, edited_text: approved && original != null && text !== original ? text : null };
  $("#approval").hidden = true;
  runStream(`/api/tickets/${encodeURIComponent(state.key)}/resume`, body);
}

// ── case file tabs ─────────────────────────────────────────────────────────
function renderTab() {
  const th = state.thread || {}, body = $("#tabBody");
  document.querySelectorAll(".tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === state.tab));
  const none = (what) => `<p class="muted">No ${what} yet. Run the copilot on this ticket.</p>`;
  switch (state.tab) {
    case "triage": {
      const t = th.triage; if (!t) { body.innerHTML = none("triage"); break; }
      body.innerHTML = kv({ product: t.product, version: t.version, severity: `${t.severity}${t.reported_severity && t.reported_severity !== t.severity ? ` (reported ${t.reported_severity})` : ""}`,
        category: t.category, sentiment: t.sentiment, "error code": t.error_code, summary: t.summary }) +
        `<h3>Symptoms</h3><ul>${(t.symptoms || []).map((s) => `<li>${esc(s)}</li>`).join("")}</ul>` +
        `<h3>Severity rationale</h3><p>${esc(t.severity_rationale)}</p>` +
        (t.missing_info?.length ? `<h3>Ask the customer</h3><ul>${t.missing_info.map((s) => `<li>${esc(s)}</li>`).join("")}</ul>` : "") +
        `<h3>Similar resolved tickets</h3>${(t.similar_tickets || []).map((s) => `<div class="card"><strong>${esc(s.ticket_id)}</strong> · ${esc(s.product)} ${esc(s.version)} · ${esc((s.kb_refs || []).join(", "))}<br>${esc(s.subject)}</div>`).join("")}`;
      break;
    }
    case "kb": {
      const k = th.kb; if (!k) { body.innerHTML = none("KB research"); break; }
      body.innerHTML = kv({ sufficient: k.sufficient ? "yes" : "NO", path: (k.path || []).join(" → "), query: k.query, citations: k.citations }) +
        md(k.answer) + `<h3>Evidence</h3>${(k.docs || []).map((d) => `<div class="card"><strong>${esc(d.doc_id)}</strong> <span class="muted">${esc(d.doc_type)}</span><br>${esc(d.snippet)}…</div>`).join("")}`;
      break;
    }
    case "resolution": {
      const r = th.resolution; if (!r) { body.innerHTML = none("resolution plan"); break; }
      body.innerHTML = kv({ confidence: r.confidence, "customer affected": String(r.customer_affected), "fix available": String(r.fix_available), "fixed in": r.fixed_in, "recommended": r.recommended_version, references: r.references }) +
        `<h3>Root cause</h3><p>${esc(r.root_cause)}</p><h3>Diagnosis</h3><ol>${(r.diagnosis_steps || []).map((s) => `<li>${esc(s)}</li>`).join("")}</ol>` +
        `<h3>Workaround</h3><p>${esc(r.workaround)}</p>${(r.workaround_commands || []).length ? `<pre>${esc(r.workaround_commands.join("\n"))}</pre>` : ""}` +
        ((r.data_to_collect || []).length ? `<h3>Data to collect</h3><ul>${r.data_to_collect.map((s) => `<li>${esc(s)}</li>`).join("")}</ul>` : "");
      break;
    }
    case "escalation": {
      const e = th.escalation; if (!e) { body.innerHTML = none("escalation evaluation"); break; }
      body.innerHTML = kv({ status: e.status, escalate: String(e.escalate), tier: e.tier_name, triggers: e.reasons, severity: e.severity,
        SLA: e.sla ? `${e.sla.state} · ${e.sla.elapsed_min ?? "?"} of ${e.sla.resolve_target_min ?? "?"} min (${e.sla.pct_used ?? "?"}%)` : "", "engineer comment": e.engineer_comment }) +
        (e.handoff ? `<h3>Hand-off</h3>${md(e.handoff)}` : "");
      break;
    }
    case "reply": {
      const r = th.reply; if (!r) { body.innerHTML = none("reply"); break; }
      const qa = (r.qa || []).map((q) => `<div class="card">Iteration ${q.iteration}: <strong class="${q.verdict === "pass" ? "ok" : "warnc"}">${esc(q.verdict)}</strong> · accuracy ${q.technical_accuracy}/5 · tone ${q.tone}/5${q.issues?.length ? `<br><span class="muted">${esc(q.issues.join("; "))}</span>` : ""}</div>`).join("");
      body.innerHTML = kv({ status: r.status, "approved by": r.approved_by, posted: r.posted ? "yes" : "no", iterations: r.iterations, "engineer comment": r.engineer_comment }) +
        `<h3>QA (evaluator-optimizer)</h3>${qa}<h3>${r.final ? "Final reply" : "Draft"}</h3><pre>${esc(r.final || r.draft)}</pre>`;
      break;
    }
    case "jira": {
      const i = state.issue || {};
      body.innerHTML = kv({ status: i.status, priority: i.priority, labels: i.labels, updated: i.updated }) +
        `<h3>Actions by copilot</h3>${(th.ticket_actions || []).map((a) => `<div class="card">${esc(a.action)} <span class="muted">${esc(JSON.stringify(a.args || a.labels || a.kind || ""))}</span></div>`).join("") || "<p class='muted'>none</p>"}` +
        `<h3>Comments</h3>${(i.comments || []).map((c) => `<div class="card"><span class="muted">${esc(c.author)} · ${esc(c.created)}</span>${md(c.body)}</div>`).join("") || "<p class='muted'>none</p>"}`;
      break;
    }
    case "audit": {
      const a = th.audit || [];
      body.innerHTML = a.length ? a.slice().reverse().map((e) => `<div class="card"><strong>${esc(e.agent)}</strong> · ${esc(e.action)} <span class="muted">${esc(e.ts)}</span>${e.detail ? `<br><span class="muted">${esc(JSON.stringify(e.detail)).slice(0, 400)}</span>` : ""}</div>`).join("") : none("audit trail");
      break;
    }
  }
}

// ── wiring ─────────────────────────────────────────────────────────────────
document.querySelectorAll(".tabs button").forEach((b) => (b.onclick = () => { state.tab = b.dataset.tab; renderTab(); }));
$("#refresh").onclick = loadTickets;
$("#showDone").onchange = loadTickets;
$("#workBtn").onclick = () => { resetPipeline(); $("#log").innerHTML = ""; runStream(`/api/tickets/${encodeURIComponent(state.key)}/runs`, { request: null }); };
$("#askForm").onsubmit = (e) => {
  e.preventDefault();
  const q = $("#askInput").value.trim(); if (!q) return;
  $("#askInput").value = ""; resetPipeline();
  runStream(`/api/tickets/${encodeURIComponent(state.key)}/runs`, { request: q });
};
$("#apApprove").onclick = () => decide(true);
$("#apReject").onclick = () => decide(false);
$("#newTicketBtn").onclick = () => $("#newTicket").showModal();
$("#newTicketForm").addEventListener("submit", async (e) => {
  if (e.submitter?.value !== "create") return;
  e.preventDefault();
  const data = Object.fromEntries(new FormData(e.target).entries());
  try {
    const { key } = await api("/api/tickets", { method: "POST", body: JSON.stringify(data) });
    $("#newTicket").close(); e.target.reset(); await loadTickets(); selectTicket(key);
  } catch (err) { alert(err.message); }
});

loadConfig().then(loadTickets).catch((e) => ($("#tickets").innerHTML = `<li class="bad">${esc(e.message)}</li>`));
