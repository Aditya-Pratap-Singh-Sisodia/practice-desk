/* Practice Desk Frontend — vanilla JS SPA using httpOnly cookie JWT + CSRF header. */
"use strict";

const state = {
  user: null,
  firm: null,
  clients: [],
  activeClientId: null,
  activeTab: "docs",
  docs: [],
  pollTimer: null,
  inspectorDoc: null,
  inspectorPage: 1,
  inspectorSub: "structured",
  activeHighlight: null, // { page_number, bbox, label }
  sessions: [],
  activeSessionId: null,
  messages: [],
};

// ----------------------------------------------------------------------------- helpers
function getCookie(name) {
  const m = document.cookie.match(new RegExp("(?:^|; )" + name + "=([^;]*)"));
  return m ? decodeURIComponent(m[1]) : "";
}

function esc(s) {
  if (s === null || s === undefined) return "";
  return String(s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtNum(v) {
  if (v === null || v === undefined) return '<span class="null-val">— (null)</span>';
  const n = Number(v);
  if (Number.isNaN(n)) return esc(v);
  return n.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function showBanner(msg, type = "info") {
  const el = document.getElementById("global-banner");
  el.className = "alert alert-" + type;
  el.textContent = msg;
  el.classList.remove("hidden");
}
function hideBanner() {
  document.getElementById("global-banner").classList.add("hidden");
}

async function api(path, opts = {}) {
  const method = (opts.method || "GET").toUpperCase();
  const headers = Object.assign({}, opts.headers || {});
  if (["POST", "PUT", "PATCH", "DELETE"].includes(method)) {
    const csrf = getCookie("pd_csrf");
    if (csrf) headers["X-CSRF-Token"] = csrf;
  }
  if (opts.json !== undefined) {
    headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(opts.json);
    delete opts.json;
  }
  const resp = await fetch(path, Object.assign({ credentials: "include" }, opts, { headers }));
  let data = null;
  const ct = resp.headers.get("content-type") || "";
  if (ct.includes("application/json")) {
    data = await resp.json().catch(() => null);
  }
  if (!resp.ok) {
    const detail = (data && data.detail) || `HTTP ${resp.status}`;
    const err = new Error(detail);
    err.status = resp.status;
    err.data = data;
    throw err;
  }
  return data;
}

// ----------------------------------------------------------------------------- boot & auth
async function init() {
  setupDragDrop();
  try {
    const me = await api("/api/auth/me");
    enterApp(me);
  } catch {
    showAuthView();
  }
}

async function showAuthView() {
  stopPolling();
  document.getElementById("app-view").classList.add("hidden");
  document.getElementById("auth-view").classList.remove("hidden");
  try {
    const d = await api("/api/auth/demo-accounts");
    const box = document.getElementById("demo-accounts-list");
    if (!d.enabled || !d.accounts.length) {
      box.innerHTML = '<div class="muted small">Demo accounts disabled. Use Sign Up to create a practice.</div>';
      return;
    }
    box.innerHTML = d.accounts
      .map(
        (a) => `
      <div class="demo-card">
        <div>
          <div><strong>${esc(a.full_name)}</strong> <span class="badge badge-blue">${esc(a.role)}</span></div>
          <div class="small muted">${esc(a.firm)} · <span class="mono">${esc(a.email)}</span></div>
          <div class="small muted">Workspaces: ${esc(a.assigned_clients.join(", "))}</div>
        </div>
        <button class="btn-sm btn-primary" onclick="demoLogin('${esc(a.email)}','${esc(d.demo_password)}')">Sign In</button>
      </div>`
      )
      .join("");
  } catch {
    document.getElementById("demo-accounts-list").textContent = "Could not load demo list.";
  }
}

function switchAuthTab(tab) {
  const isLogin = tab === "login";
  document.getElementById("login-form").classList.toggle("hidden", !isLogin);
  document.getElementById("signup-form").classList.toggle("hidden", isLogin);
  document.getElementById("tab-btn-login").classList.toggle("btn-primary", isLogin);
  document.getElementById("tab-btn-signup").classList.toggle("btn-primary", !isLogin);
  document.getElementById("auth-error").classList.add("hidden");
}

function showAuthErr(msg) {
  const el = document.getElementById("auth-error");
  el.textContent = msg;
  el.classList.remove("hidden");
}

async function demoLogin(email, password) {
  document.getElementById("login-email").value = email;
  document.getElementById("login-password").value = password;
  try {
    const res = await api("/api/auth/login", { method: "POST", json: { email, password } });
    enterApp(res);
  } catch (e) {
    showAuthErr(e.message);
  }
}

async function handleLogin(ev) {
  ev.preventDefault();
  document.getElementById("auth-error").classList.add("hidden");
  try {
    const res = await api("/api/auth/login", {
      method: "POST",
      json: {
        email: document.getElementById("login-email").value.trim(),
        password: document.getElementById("login-password").value,
      },
    });
    enterApp(res);
  } catch (e) {
    showAuthErr(e.message);
  }
}

async function handleSignup(ev) {
  ev.preventDefault();
  document.getElementById("auth-error").classList.add("hidden");
  try {
    const res = await api("/api/auth/signup", {
      method: "POST",
      json: {
        firm_name: document.getElementById("su-firm").value.trim(),
        full_name: document.getElementById("su-name").value.trim(),
        email: document.getElementById("su-email").value.trim(),
        password: document.getElementById("su-pass").value,
        initial_client_name: document.getElementById("su-client").value.trim() || null,
      },
    });
    enterApp(res);
  } catch (e) {
    showAuthErr(e.message);
  }
}

async function handleLogout() {
  try {
    await api("/api/auth/logout", { method: "POST" });
  } catch {}
  state.user = null;
  state.firm = null;
  state.clients = [];
  state.activeClientId = null;
  state.inspectorDoc = null;
  state.activeSessionId = null;
  state.messages = [];
  showAuthView();
}

function enterApp(payload) {
  state.user = payload.user;
  state.firm = payload.firm;
  state.clients = payload.clients || [];

  document.getElementById("auth-view").classList.add("hidden");
  document.getElementById("app-view").classList.remove("hidden");
  document.getElementById("top-firm-name").textContent = state.firm.name;
  document.getElementById("top-user-info").textContent = state.user.full_name;
  document.getElementById("top-role-badge").textContent = state.user.role;

  const isAdmin = ["owner", "admin"].includes(state.user.role);
  document.querySelectorAll(".admin-only").forEach((el) => el.classList.toggle("hidden", !isAdmin));

  renderClientSwitcher();

  // Handle deep-link URL like #/c/{client_id}/d/{doc_id}?page=13
  const dl = parseHashDeepLink();
  if (dl && dl.clientId) {
    state.activeClientId = dl.clientId;
    document.getElementById("client-switcher").value = dl.clientId;
    openDeepLink(dl);
    return;
  }

  if (state.clients.length > 0) {
    onClientChange(state.clients[0].id);
  } else {
    state.activeClientId = null;
    showBanner("No client workspaces yet. Create your first client workspace in Firm & Access.", "info");
    if (isAdmin) switchTab("firm");
  }
}

function renderClientSwitcher() {
  const sel = document.getElementById("client-switcher");
  if (!state.clients.length) {
    sel.innerHTML = '<option value="">(No assigned workspaces)</option>';
    return;
  }
  sel.innerHTML = state.clients
    .map((c) => `<option value="${esc(c.id)}">${esc(c.name)} (${c.counts.ready}/${c.counts.total} ready)</option>`)
    .join("");
  if (state.activeClientId) sel.value = state.activeClientId;
}

function getActiveClient() {
  return state.clients.find((c) => c.id === state.activeClientId) || null;
}

function onClientChange(clientId) {
  hideBanner();
  state.activeClientId = clientId || null;
  // CRITICAL ISOLATION: Switching clients immediately discards the previous client's chat context & doc inspector.
  state.inspectorDoc = null;
  state.activeHighlight = null;
  state.sessions = [];
  state.activeSessionId = null;
  state.messages = [];
  document.getElementById("inspector-content").classList.add("hidden");
  document.getElementById("inspector-empty").classList.remove("hidden");
  document.getElementById("upload-feedback").innerHTML = "";

  const c = getActiveClient();
  document.getElementById("docs-client-title").textContent = c ? c.name : "—";
  document.getElementById("chat-client-label").textContent = c ? c.name : "—";
  updateTopClientBadges(c);
  renderSampleQuestions(c ? c.name : "");

  if (state.activeClientId) {
    refreshDocuments();
    loadChatSessions();
  }
}

function updateTopClientBadges(c) {
  document.getElementById("top-index-badge").textContent = c ? `v${c.index_version}` : "v0";
  document.getElementById("top-quota-badge").textContent = c ? `${c.counts.total} / ${c.max_documents} docs` : "0 / 50 docs";
}

function switchTab(tab) {
  state.activeTab = tab;
  document.querySelectorAll(".nav-tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  ["docs", "inspector", "chat", "firm", "ops"].forEach((t) => {
    document.getElementById("panel-" + t).classList.toggle("hidden", t !== tab);
  });
  if (tab === "firm") loadFirmAdmin();
  if (tab === "ops") loadOps();
  if (tab === "chat") renderChatScopeSelect();
}

// ----------------------------------------------------------------------------- deep links
function parseHashDeepLink() {
  const h = window.location.hash || "";
  const m = h.match(/^#\/c\/([^/?]+)\/d\/([^/?]+)(?:\?page=(\d+))?/);
  if (!m) return null;
  return { clientId: m[1], docId: m[2], page: m[3] ? parseInt(m[3], 10) : 1 };
}

async function openDeepLink(dl) {
  try {
    await openInspector(dl.docId, dl.page, null, dl.clientId);
    switchTab("inspector");
  } catch (e) {
    showBanner(`Access denied (${e.status || 403}): ${e.message} — Server-side firm and client boundaries blocked this citation link.`, "err");
  }
}

window.addEventListener("hashchange", () => {
  if (!state.user) return;
  const dl = parseHashDeepLink();
  if (dl) openDeepLink(dl);
});

// ----------------------------------------------------------------------------- upload & queue
function setupDragDrop() {
  const dz = document.getElementById("dropzone");
  if (!dz) return;
  ["dragenter", "dragover"].forEach((ev) =>
    dz.addEventListener(ev, (e) => {
      e.preventDefault();
      dz.classList.add("dragover");
    })
  );
  ["dragleave", "drop"].forEach((ev) =>
    dz.addEventListener(ev, (e) => {
      e.preventDefault();
      dz.classList.remove("dragover");
    })
  );
  dz.addEventListener("drop", (e) => {
    if (e.dataTransfer && e.dataTransfer.files.length) uploadFiles(e.dataTransfer.files);
  });
}

async function uploadFiles(fileList) {
  if (!state.activeClientId || !fileList || !fileList.length) return;
  const fd = new FormData();
  for (const f of fileList) fd.append("files", f);
  const fault = document.getElementById("fault-inject-select").value;
  const qs = fault ? `?simulate_transient_failure=${encodeURIComponent(fault)}` : "";

  const fb = document.getElementById("upload-feedback");
  fb.innerHTML = '<div class="alert alert-info">Uploading batch…</div>';
  try {
    const res = await api(`/api/clients/${state.activeClientId}/documents${qs}`, { method: "POST", body: fd });
    const rows = res.results
      .map((r) => {
        const tag = r.deduplicated
          ? r.requeued_from_failed
            ? '<span class="badge badge-amber">Deduplicated · Requeued from Failed</span>'
            : '<span class="badge badge-purple">Deduplicated (Exact Bytes Already Indexed)</span>'
          : '<span class="badge badge-blue">202 Accepted · Queued</span>';
        return `<div class="small" style="margin-top:4px;"><strong>${esc(r.filename)}</strong> ${tag} <span class="mono muted">doc=${esc((r.document_id || "").slice(0, 8))}</span></div>`;
      })
      .join("");
    fb.innerHTML = `<div class="alert alert-ok">Accepted ${res.accepted} file(s). Previously indexed documents remain searchable while processing runs.${rows}</div>`;
    document.getElementById("file-input").value = "";
    await refreshDocuments();
  } catch (e) {
    fb.innerHTML = `<div class="alert alert-err">Upload rejected: ${esc(e.message)}</div>`;
  }
}

function stopPolling() {
  if (state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
  const ind = document.getElementById("poll-indicator");
  if (ind) ind.textContent = "";
}

async function refreshDocuments() {
  if (!state.activeClientId) return;
  try {
    const data = await api(`/api/clients/${state.activeClientId}/documents`);
    state.docs = data.documents || [];
    const c = getActiveClient();
    if (c) {
      c.index_version = data.index_version;
      c.counts = {
        total: state.docs.length,
        ready: state.docs.filter((d) => d.status === "ready").length,
        processing: state.docs.filter((d) => d.status === "processing").length,
        queued: state.docs.filter((d) => d.status === "queued").length,
        failed: state.docs.filter((d) => d.status === "failed").length,
      };
      updateTopClientBadges(c);
      renderClientSwitcher();
    }
    renderDocsTable();
    renderChatScopeSelect();

    const activeJobs = state.docs.some((d) => d.status === "queued" || d.status === "processing");
    if (activeJobs && !state.pollTimer) {
      document.getElementById("poll-indicator").textContent = "Live polling…";
      state.pollTimer = setInterval(refreshDocuments, 2500);
    } else if (!activeJobs && state.pollTimer) {
      stopPolling();
    }
  } catch (e) {
    showBanner(`Could not load documents (${e.status || ""}): ${e.message}`, "err");
  }
}

function statusBadge(d) {
  if (d.status === "ready") return '<span class="badge badge-green">Ready</span>';
  if (d.status === "queued") {
    const retryNote = d.error_message ? ` · ${esc(d.error_message.slice(0, 48))}` : "";
    return `<span class="badge badge-amber">Queued${retryNote}</span>`;
  }
  if (d.status === "processing") {
    return `<span class="badge badge-blue">Processing · ${esc(d.stage || "running")}</span>`;
  }
  return `<span class="badge badge-red">Failed · ${esc(d.failed_stage || "unknown")}</span>`;
}

function renderDocsTable() {
  const tbody = document.getElementById("docs-tbody");
  if (!state.docs.length) {
    tbody.innerHTML = '<tr><td colspan="6" class="muted">No documents uploaded in this client workspace yet.</td></tr>';
    return;
  }
  const canDelete = state.user && state.user.role !== "client_user";
  tbody.innerHTML = state.docs
    .map((d) => {
      const routes = ((d.processing_meta && d.processing_meta.routes_used) || []).join(", ") || "—";
      const warnBadge =
        d.warnings_count > 0
          ? `<span class="badge badge-amber">${d.warnings_count} warning${d.warnings_count > 1 ? "s" : ""}</span>`
          : d.status === "ready"
          ? '<span class="badge badge-green">Clean</span>'
          : "";
      const errLine =
        d.status === "failed" && d.error_message
          ? `<div class="small" style="color:var(--err);margin-top:3px;">${esc(d.error_code || "")}: ${esc(d.error_message)}</div>`
          : "";
      const jobAtt = d.job ? `<div class="small muted">Attempts: ${d.job.attempts}/${d.job.max_attempts}</div>` : "";
      return `
      <tr>
        <td>
          <strong>${esc(d.filename)}</strong>
          <div class="mono muted">${esc(d.id.slice(0, 8))} · ${(d.byte_size / 1024).toFixed(1)} KB</div>
          ${errLine}
        </td>
        <td><span class="badge badge-slate">${esc(d.doc_type || "—")}</span></td>
        <td>${d.page_count || "—"}</td>
        <td>${statusBadge(d)}${jobAtt}</td>
        <td><div class="small">${esc(routes)}</div>${warnBadge}</td>
        <td>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            ${d.status === "ready" ? `<button class="btn-sm btn-primary" onclick="openInspector('${esc(d.id)}', 1)">Inspect</button>` : ""}
            ${d.status === "ready" ? `<a class="btn btn-sm" href="/api/clients/${esc(state.activeClientId)}/documents/${esc(d.id)}/export?download=1" target="_blank">JSON</a>` : ""}
            ${d.status === "failed" || d.status === "ready" ? `<button class="btn-sm" onclick="retryDoc('${esc(d.id)}')">Retry</button>` : ""}
            ${canDelete ? `<button class="btn-sm btn-danger" onclick="deleteDoc('${esc(d.id)}')">Delete</button>` : ""}
          </div>
        </td>
      </tr>`;
    })
    .join("");
}

async function retryDoc(docId) {
  try {
    await api(`/api/clients/${state.activeClientId}/documents/${docId}/retry`, { method: "POST" });
    showBanner("Document queued for safe idempotent retry.", "info");
    await refreshDocuments();
  } catch (e) {
    showBanner(`Retry failed: ${e.message}`, "err");
  }
}

async function deleteDoc(docId) {
  if (!confirm("Delete this document and bump workspace index_version?")) return;
  try {
    await api(`/api/clients/${state.activeClientId}/documents/${docId}`, { method: "DELETE" });
    if (state.inspectorDoc && state.inspectorDoc.id === docId) {
      state.inspectorDoc = null;
      document.getElementById("inspector-content").classList.add("hidden");
      document.getElementById("inspector-empty").classList.remove("hidden");
    }
    await refreshDocuments();
  } catch (e) {
    showBanner(`Delete failed: ${e.message}`, "err");
  }
}

// ----------------------------------------------------------------------------- extraction inspector
async function openInspector(docId, pageNum = 1, highlight = null, explicitClientId = null) {
  const cid = explicitClientId || state.activeClientId;
  const doc = await api(`/api/clients/${cid}/documents/${docId}`);
  state.inspectorDoc = doc;
  state.inspectorPage = Math.max(1, Math.min(pageNum || 1, (doc.pages || []).length || 1));
  state.activeHighlight = highlight;

  document.getElementById("inspector-empty").classList.add("hidden");
  document.getElementById("inspector-content").classList.remove("hidden");
  document.getElementById("insp-filename").textContent = doc.filename;
  document.getElementById("insp-badges").innerHTML =
    `<span class="badge badge-slate">${esc(doc.doc_type || "document")}</span> ` + statusBadge(doc);
  document.getElementById("insp-meta").textContent =
    `doc_id=${doc.id} · sha256=${doc.sha256.slice(0, 12)} · ${doc.page_count || 0} pages`;
  document.getElementById("insp-export-link").href =
    `/api/clients/${cid}/documents/${doc.id}/export?download=1`;

  renderInspectorPage();
  renderInspectorSub();
  switchTab("inspector");
}

function retryCurrentDoc() {
  if (state.inspectorDoc) retryDoc(state.inspectorDoc.id);
}

function copyCitationLink() {
  if (!state.inspectorDoc) return;
  const url = `${window.location.origin}/#/c/${state.inspectorDoc.client_id}/d/${state.inspectorDoc.id}?page=${state.inspectorPage}`;
  navigator.clipboard?.writeText(url).catch(() => {});
  showBanner(`Copied verifiable deep link: ${url} (server enforces firm & client access!)`, "ok");
}

function changeInspPage(delta) {
  if (!state.inspectorDoc || !state.inspectorDoc.pages.length) return;
  const next = state.inspectorPage + delta;
  if (next < 1 || next > state.inspectorDoc.pages.length) return;
  state.inspectorPage = next;
  renderInspectorPage();
  if (state.inspectorSub === "text" || state.inspectorSub === "tables") renderInspectorSub();
}

function jumpToBbox(pageNum, bbox, label) {
  if (!state.inspectorDoc) return;
  state.inspectorPage = pageNum || 1;
  state.activeHighlight = bbox ? { page_number: state.inspectorPage, bbox, label } : null;
  renderInspectorPage();
}

function renderInspectorPage() {
  const doc = state.inspectorDoc;
  if (!doc || !doc.pages.length) return;
  const pg = doc.pages[state.inspectorPage - 1] || doc.pages[0];
  const rotTag = pg.rotation_applied ? ` · rotated ${pg.rotation_applied}° CW` : "";
  document.getElementById("insp-page-label").textContent =
    `Page ${pg.page_number} of ${doc.pages.length} (${pg.route}${rotTag})`;
  document.getElementById("insp-page-img").src = pg.image_url;
  renderPageOverlay();
}

function renderPageOverlay() {
  const svg = document.getElementById("insp-page-svg");
  const doc = state.inspectorDoc;
  if (!doc || !doc.pages.length) {
    svg.innerHTML = "";
    return;
  }
  const pg = doc.pages[state.inspectorPage - 1] || doc.pages[0];
  const showFields = document.getElementById("ov-fields").checked;
  const showFlags = document.getElementById("ov-flags").checked;
  const rects = [];

  const pushBox = (b, cls, title) => {
    if (!Array.isArray(b) || b.length !== 4) return;
    const [x0, y0, x1, y1] = b;
    const w = Math.max(2, x1 - x0);
    const h = Math.max(2, y1 - y0);
    rects.push(`<rect class="bbox-rect ${cls}" x="${x0}" y="${y0}" width="${w}" height="${h}"><title>${esc(title || "")}</title></rect>`);
  };

  if (showFields) {
    for (const t of pg.tables || []) {
      for (const r of (t.rows || []).slice(0, 60)) {
        pushBox(r.bbox, r.source === "vlm" ? "bbox-vlm" : "bbox-pdf", (r.cells || []).join(" | "));
      }
    }
    const ext = doc.extraction || {};
    for (const k of ["vendor", "vendor_gstin", "buyer", "manufacturer", "invoice_number", "printed_total"]) {
      const f = ext[k];
      if (f && f.page_number === pg.page_number && f.bbox) {
        pushBox(f.bbox, f.bbox_source === "vlm" ? "bbox-vlm" : "bbox-pdf", `${k}: ${f.value}`);
      }
    }
  }

  if (showFlags) {
    for (const ln of pg.lines || []) {
      if (ln.kind === "handwritten" && ln.bbox) pushBox(ln.bbox, "bbox-hand", ln.text);
    }
    for (const fr of pg.flagged_regions || []) {
      if (fr.bbox) pushBox(fr.bbox, "bbox-flag", fr.reason);
    }
  }

  if (state.activeHighlight && state.activeHighlight.page_number === pg.page_number && state.activeHighlight.bbox) {
    pushBox(state.activeHighlight.bbox, "bbox-active", state.activeHighlight.label || "Selected evidence");
  }
  svg.innerHTML = rects.join("");
}

function switchInspSub(sub) {
  state.inspectorSub = sub;
  document.querySelectorAll(".subtab").forEach((b) => b.classList.toggle("active", b.dataset.sub === sub));
  renderInspectorSub();
}

function renderInspectorSub() {
  const doc = state.inspectorDoc;
  const body = document.getElementById("insp-sub-body");
  if (!doc) return;
  const ext = doc.extraction || {};
  const pg = doc.pages[state.inspectorPage - 1] || doc.pages[0];

  if (state.inspectorSub === "structured") {
    let html = "";
    // Reconciliation banner
    if (ext.reconciliation) {
      const r = ext.reconciliation;
      if (r.reconciled === true) {
        html += `<div class="alert alert-ok"><strong>Arithmetic Reconciled ✓</strong> — ${r.rows_counted} row(s) sum (${fmtNum(r.computed_row_sum)}) + taxes (${fmtNum(r.tax_total)}) + charges (${fmtNum(r.other_charges_total)}) = <strong>${fmtNum(r.printed_total)}</strong>.</div>`;
      } else if (r.reconciled === false) {
        html += `<div class="alert alert-warn"><strong>Reconciliation Discrepancy Flagged!</strong> Computed ${fmtNum(r.computed_total)} vs Printed <strong>${fmtNum(r.printed_total)}</strong> (delta <strong>${r.delta >= 0 ? "+" : ""}${fmtNum(r.delta)}</strong>). Printed total preserved verbatim.</div>`;
      } else {
        html += `<div class="alert alert-info"><strong>Final Total Absent</strong> — Printed total is <span class="null-val">null</span> (intermediate page subtotals are kept separate).</div>`;
      }
    }

    if (ext.register_summary) {
      const rs = ext.register_summary;
      const vbadge = rs.row_count_verified ? '<span class="badge badge-green">Footer Count Verified ✓</span>' : "";
      html += `<div class="alert alert-ok"><strong>Register Summary:</strong> Extracted <strong>${rs.extracted_rows}</strong> rows (footer expected: ${rs.expected_rows_from_footer ?? "—"}) ${vbadge}<div class="small" style="margin-top:4px;">Sections: ${esc(JSON.stringify(rs.section_counts))}</div></div>`;
    }

    // Scalar invoice fields
    if (doc.doc_type === "invoice" || doc.doc_type === "credit_note") {
      const scalars = [
        ["Vendor / Supplier", ext.vendor],
        ["Vendor GSTIN", ext.vendor_gstin],
        ["Invoice / Doc #", ext.invoice_number],
        ["Date", ext.date],
        ["Buyer / Bill-To", ext.buyer],
        ["Manufacturer", ext.manufacturer],
        ["Currency", { value: ext.currency }],
        ["Printed Total", ext.printed_total, true],
      ];
      html += '<div class="kv-grid">';
      for (const [label, obj, isNum] of scalars) {
        const val = obj && obj.value !== undefined ? obj.value : null;
        const click = obj && obj.bbox ? `onclick='jumpToBbox(${obj.page_number || 1}, ${JSON.stringify(obj.bbox)}, ${JSON.stringify(label)})'` : "";
        const pgTag = obj && obj.page_number ? `<span class="small muted">p.${obj.page_number}</span>` : "";
        html += `<div class="kv-box" ${click}><div class="kv-label">${esc(label)} ${pgTag}</div><div class="kv-val">${isNum ? fmtNum(val) : val !== null ? esc(val) : '<span class="null-val">— (null)</span>'}</div></div>`;
      }
      html += "</div>";

      // Taxes / Charges / Page Subtotals
      const extras = [
        ...(ext.tax_lines || []).map((x) => `Tax (${x.label}): ${fmtNum(x.amount)}`),
        ...(ext.other_charges || []).map((x) => `Charge (${x.label}): ${fmtNum(x.amount)}`),
        ...(ext.page_subtotals || []).map((x) => `Page ${x.page_number} subtotal (ignored as total): ${fmtNum(x.amount)}`),
      ];
      if (extras.length) {
        html += `<div class="small" style="margin-bottom:10px;padding:8px;background:#f8fafc;border-radius:6px;border:1px solid var(--border);">${extras.join(" &nbsp;·&nbsp; ")}</div>`;
      }

      // Line items
      const items = ext.line_items || [];
      html += `<h4 style="margin:8px 0;">Extracted Line Items (${items.length})</h4>`;
      if (items.length) {
        html += `<div class="tbl-wrap" style="max-height:360px;overflow:auto;"><table><thead><tr><th>#</th><th>p.</th><th>Description</th><th class="num">Qty</th><th class="num">Unit Price</th><th class="num">Amount</th></tr></thead><tbody>`;
        items.forEach((it, idx) => {
          const click = it.bbox ? `style="cursor:pointer" onclick='jumpToBbox(${it.page_number || 1}, ${JSON.stringify(it.bbox)}, ${JSON.stringify(it.description || "row")})'` : "";
          html += `<tr ${click}><td>${idx + 1}</td><td>${it.page_number || 1}</td><td>${it.sku ? `<span class="mono muted">${esc(it.sku)}</span> ` : ""}${esc(it.description || "")}</td><td class="num">${it.quantity === null || it.quantity === undefined ? '<span class="null-val">null</span>' : esc(it.quantity) + (it.unit ? " " + esc(it.unit) : "")}</td><td class="num">${fmtNum(it.unit_price)}</td><td class="num">${fmtNum(it.amount)}</td></tr>`;
        });
        html += "</tbody></table></div>";
      }
    }

    // Party graph rows
    if (doc.parties && doc.parties.length) {
      html += `<h4 style="margin:12px 0 6px;">Extracted Entity Roles (Party Graph)</h4><div class="tbl-wrap"><table><thead><tr><th>Role</th><th>Legal Name</th><th>GSTIN (Block-Scoped)</th><th>p.</th></tr></thead><tbody>`;
      for (const p of doc.parties) {
        const gBadge = p.gstin
          ? p.gstin_valid_format === false
            ? `<span class="mono">${esc(p.gstin)}</span> <span class="badge badge-amber">non-std</span>`
            : `<span class="mono">${esc(p.gstin)}</span>`
          : '<span class="null-val">Not stated</span>';
        html += `<tr><td><span class="badge badge-blue">${esc(p.role)}</span></td><td>${esc(p.legal_name || "—")}</td><td>${gBadge}</td><td>${p.page_number || 1}</td></tr>`;
      }
      html += "</tbody></table></div>";
    }
    body.innerHTML = html || '<div class="muted">No structured fields extracted.</div>';
    return;
  }

  if (state.inspectorSub === "tables") {
    const tbls = (pg && pg.tables) || [];
    if (!tbls.length) {
      body.innerHTML = `<div class="muted">No tables detected on Page ${pg ? pg.page_number : 1}. Navigate pages to view tables on other pages.</div>`;
      return;
    }
    body.innerHTML = tbls
      .map(
        (t) => `
      <div style="margin-bottom:14px;">
        <div class="small" style="font-weight:600;margin-bottom:6px;">Table ${esc(t.id)} · ${(t.rows || []).length} rows <span class="badge badge-slate">${esc(t.source || "table")}</span></div>
        <div class="tbl-wrap" style="max-height:420px;overflow:auto;">
          <table>
            <thead><tr>${(t.headers || []).map((h) => `<th>${esc(h)}</th>`).join("")}</tr></thead>
            <tbody>${(t.rows || [])
              .map(
                (r) =>
                  `<tr style="cursor:pointer" onclick='jumpToBbox(${pg.page_number}, ${JSON.stringify(r.bbox)}, "Table row")'>${(r.cells || []).map((c) => `<td>${esc(c)}</td>`).join("")}</tr>`
              )
              .join("")}</tbody>
          </table>
        </div>
      </div>`
      )
      .join("");
    return;
  }

  if (state.inspectorSub === "text") {
    const hand = ((pg && pg.lines) || []).filter((l) => l.kind === "handwritten");
    const handHtml = hand.length
      ? `<div class="alert alert-warn"><strong>Readable Handwritten Notes on Page ${pg.page_number}:</strong><ul style="margin:6px 0 0 18px;">${hand.map((h) => `<li>${esc(h.text)}</li>`).join("")}</ul></div>`
      : "";
    body.innerHTML = `${handHtml}<div class="pre-box">${esc((pg && pg.text) || "(Empty transcription)")}</div>`;
    return;
  }

  if (state.inspectorSub === "warnings") {
    const warns = doc.warnings || [];
    const wHtml = warns.length
      ? warns
          .map(
            (w) => `
        <div class="alert alert-${w.severity === "info" ? "info" : "warn"}" style="cursor:pointer;" onclick='jumpToBbox(${w.page_number || 1}, ${JSON.stringify(w.bbox)}, ${JSON.stringify(w.type)})'>
          <strong>${esc(w.type)}</strong> (p.${w.page_number || 1})<br/>${esc(w.message)}
        </div>`
          )
          .join("")
      : '<div class="alert alert-ok">No warnings or flagged illegible regions on this document.</div>';

    const hist = (doc.job && doc.job.history) || [];
    const hHtml = hist.length
      ? `<h4 style="margin:12px 0 6px;">Job Transition Audit Trail</h4><div class="tbl-wrap"><table><thead><tr><th>Time</th><th>Event</th><th>Attempt</th><th>Stage</th><th>Detail</th></tr></thead><tbody>${hist
          .map((h) => `<tr><td class="mono">${esc((h.at || "").slice(11, 19))}</td><td><strong>${esc(h.event)}</strong></td><td>${h.attempt}</td><td>${esc(h.stage)}</td><td class="small">${esc(h.detail || "")}</td></tr>`)
          .join("")}</tbody></table></div>`
      : "";
    body.innerHTML = wHtml + hHtml;
  }
}

// ----------------------------------------------------------------------------- chat
const SAMPLE_QUESTIONS = {
  "Juniper Transit": [
    "Who supplied our steel stock, timber and safety shoes? What GSTIN is listed for the timber supplier?",
    "What is the manufacturer GSTIN for the safety shoes?",
    "Is there any reconciliation discrepancy or handwritten note on the timber invoice?",
  ],
  "Meridian Venue Works": [
    "Who supplied our steel, who manufactured it, and what GSTIN belongs to the manufacturer? Cite the supplier's bill and the manufacturer's registration separately.",
    "Which credit note references invoice RM-071 and what is its total?",
    "How many records are in the GST invoice register?",
  ],
  "Cedar Fulfilment": [
    "What is the claim deadline for a delayed temperature-controlled shipment? Does the service notice state a different deadline, or does the agreement supply it?",
    "What late-payment interest rate applies under the vendor agreement?",
    "What handwritten remarks or illegible marks appear on the receiving log?",
  ],
  "Pine Studio": [
    "Does Quartz Paper Co. invoice QP-2026-031 have a total mismatch or handwritten note?",
    "What is the supplier GSTIN for Quartz Paper Co.?",
  ],
};

function renderSampleQuestions(clientName) {
  const qs = SAMPLE_QUESTIONS[clientName] || [];
  document.getElementById("sample-questions").innerHTML = qs
    .map((q) => `<button type="button" class="chip" onclick="useSampleQuestion(${JSON.stringify(q).replace(/'/g, "&apos;")})">${esc(q.length > 74 ? q.slice(0, 74) + "…" : q)}</button>`)
    .join("");
}

function useSampleQuestion(q) {
  document.getElementById("chat-input").value = q;
  document.getElementById("chat-input").focus();
}

function renderChatScopeSelect() {
  const sel = document.getElementById("chat-doc-scope");
  const cur = sel.value;
  const ready = state.docs.filter((d) => d.status === "ready");
  const procCount = state.docs.filter((d) => d.status === "queued" || d.status === "processing").length;

  sel.innerHTML =
    `<option value="">All Ready Documents (${ready.length})</option>` +
    ready.map((d) => `<option value="${esc(d.id)}">${esc(d.filename)}</option>`).join("");
  if (ready.some((d) => d.id === cur)) sel.value = cur;

  const cov = document.getElementById("chat-coverage-pill");
  cov.innerHTML = procCount
    ? `<span class="badge badge-amber">${procCount} doc(s) still processing — excluded until Ready</span>`
    : `<span class="badge badge-green">${ready.length} Ready doc(s) searchable</span>`;
}

async function loadChatSessions() {
  if (!state.activeClientId) return;
  try {
    const res = await api(`/api/clients/${state.activeClientId}/chat/sessions`);
    state.sessions = res.sessions || [];
    renderSessionsList();
    renderChatFeed();
  } catch {}
}

function renderSessionsList() {
  const box = document.getElementById("chat-sessions-list");
  if (!state.sessions.length) {
    box.innerHTML = '<div class="muted small">No sessions yet.</div>';
    return;
  }
  box.innerHTML = state.sessions
    .map(
      (s) =>
        `<div class="session-item ${s.id === state.activeSessionId ? "active" : ""}" onclick="openChatSession('${esc(s.id)}')">${esc(s.title)}</div>`
    )
    .join("");
}

function startNewChat() {
  state.activeSessionId = null;
  state.messages = [];
  renderSessionsList();
  renderChatFeed();
}

async function openChatSession(sid) {
  try {
    const res = await api(`/api/clients/${state.activeClientId}/chat/sessions/${sid}/messages`);
    state.activeSessionId = sid;
    state.messages = res.messages || [];
    renderSessionsList();
    renderChatFeed();
  } catch (e) {
    showBanner(`Could not open session: ${e.message}`, "err");
  }
}

async function sendQuestion(ev) {
  ev.preventDefault();
  const inp = document.getElementById("chat-input");
  const q = inp.value.trim();
  if (!q || !state.activeClientId) return;

  const btn = document.getElementById("chat-send-btn");
  btn.disabled = true;
  btn.textContent = "Searching…";
  inp.value = "";

  state.messages.push({ role: "user", content: q });
  renderChatFeed();

  try {
    const res = await api(`/api/clients/${state.activeClientId}/chat/ask`, {
      method: "POST",
      json: {
        question: q,
        session_id: state.activeSessionId,
        document_id: document.getElementById("chat-doc-scope").value || null,
        nocache: document.getElementById("chat-nocache").checked,
      },
    });
    state.activeSessionId = res.session_id;
    state.messages.push({ role: "assistant", content: res.answer, payload: res });
    renderChatFeed();
    await loadChatSessions();
  } catch (e) {
    state.messages.push({ role: "assistant", content: `Error: ${e.message}`, payload: null });
    renderChatFeed();
  } finally {
    btn.disabled = false;
    btn.textContent = "Ask Evidence";
  }
}

function renderChatFeed() {
  const feed = document.getElementById("chat-feed");
  if (!state.messages.length) {
    feed.innerHTML =
      '<div class="muted small">Ask a plain-language question about the Ready documents in this workspace. Answers are grounded strictly in verified citations.</div>';
    return;
  }
  feed.innerHTML = state.messages
    .map((m) => {
      if (m.role === "user") {
        return `<div class="msg msg-user"><div class="msg-text">${esc(m.content)}</div></div>`;
      }
      const p = m.payload || {};
      const stBadge =
        p.status === "not_found"
          ? '<span class="badge badge-slate">Not Found</span>'
          : p.status === "conflict"
          ? '<span class="badge badge-amber">Conflict / Override Highlighted</span>'
          : '<span class="badge badge-green">Evidence-Backed</span>';

      const cov = p.coverage || {};
      const covWarn =
        (cov.excluded_queued_docs || 0) + (cov.excluded_processing_docs || 0) > 0
          ? `<div class="small" style="color:var(--warn);margin-top:6px;">Note: ${(cov.excluded_queued_docs || 0) + (cov.excluded_processing_docs || 0)} document(s) still processing were excluded until Ready.</div>`
          : "";

      const cits = p.citations || [];
      const citHtml = cits.length
        ? `<div class="cit-list">${cits
            .map(
              (c, idx) =>
                `<button type="button" class="cit-chip" onclick='openCitation(${JSON.stringify(c.document_id)}, ${c.page_number}, ${JSON.stringify(c.bbox)}, ${JSON.stringify(c.section_title || c.filename)})'>[${idx + 1}] ${esc(c.filename)} · p.${c.page_number}${c.section_title ? " · " + esc(c.section_title.slice(0, 34)) : ""}</button>`
            )
            .join("")}</div>` +
          cits
            .slice(0, 4)
            .map(
              (c, idx) =>
                `<div class="cit-detail"><strong>[${idx + 1}] ${esc(c.filename)} (p.${c.page_number})</strong> — <em>“${esc(c.quote)}”</em>${c.parent_context && c.parent_context !== c.quote ? `<details style="margin-top:4px;"><summary class="muted">Parent section context</summary><div class="small" style="margin-top:4px;white-space:pre-wrap;">${esc(c.parent_context)}</div></details>` : ""}</div>`
            )
            .join("")
        : "";

      const cache = p.cache || {};
      const tel = p.telemetry || {};
      const cacheBadgeClass = cache.status === "HIT" ? "badge-green" : cache.status === "BYPASS" ? "badge-purple" : "badge-slate";
      const metaHtml = cache.status
        ? `<div style="margin-top:10px;display:flex;gap:6px;flex-wrap:wrap;align-items:center;" class="small muted">
            <span class="badge ${cacheBadgeClass}">Cache: ${esc(cache.status)}</span>
            <span class="mono">v${cache.index_version ?? 0} · key=${esc(cache.key_prefix || "")} · retrieval=${cache.retrieval_ms ?? 0}ms · total=${tel.total_ms ?? 0}ms</span>
            ${tel.prompt_tokens ? `<span class="mono">· ${tel.passages_sent || 0} passages · ${tel.prompt_tokens} prompt tokens</span>` : ""}
            ${tel.degraded_mode ? `<span class="badge badge-amber">${esc(tel.degraded_mode)}</span>` : ""}
          </div>`
        : "";

      return `<div class="msg msg-asst"><div style="margin-bottom:6px;">${stBadge}</div><div class="msg-text">${esc(m.content)}</div>${covWarn}${citHtml}${metaHtml}</div>`;
    })
    .join("");
  feed.scrollTop = feed.scrollHeight;
}

async function openCitation(docId, pageNum, bbox, label) {
  try {
    await openInspector(docId, pageNum, bbox ? { page_number: pageNum, bbox, label } : null);
  } catch (e) {
    showBanner(`Could not open cited evidence: ${e.message}`, "err");
  }
}

// ----------------------------------------------------------------------------- firm admin
async function loadFirmAdmin() {
  try {
    const [cRes, mRes] = await Promise.all([api("/api/clients"), api("/api/firm/members")]);
    state.clients = cRes.clients || [];
    renderClientSwitcher();

    document.getElementById("admin-clients-list").innerHTML = state.clients
      .map(
        (c) =>
          `<div class="demo-card"><div><strong>${esc(c.name)}</strong><div class="small muted mono">${esc(c.id)} · v${c.index_version} · ${c.counts.ready}/${c.counts.total} ready</div></div><button class="btn-sm" onclick="onClientChange('${esc(c.id)}');switchTab('docs');">Open</button></div>`
      )
      .join("");

    document.getElementById("m-clients-checks").innerHTML = state.clients
      .map((c) => `<label class="small"><input type="checkbox" name="new-m-client" value="${esc(c.id)}" /> ${esc(c.name)}</label>`)
      .join("");

    document.getElementById("admin-members-tbody").innerHTML = (mRes.members || [])
      .map((u) => {
        const isAdm = u.role === "owner" || u.role === "admin";
        const boxes = isAdm
          ? '<span class="muted small">All firm workspaces (automatic)</span>'
          : state.clients
              .map(
                (c) =>
                  `<label class="small" style="margin-right:10px;"><input type="checkbox" ${u.client_ids.includes(c.id) ? "checked" : ""} onchange="toggleMemberClient('${esc(u.id)}', '${esc(c.id)}', this.checked, ${JSON.stringify(u.client_ids)})" /> ${esc(c.name)}</label>`
              )
              .join("");
        return `<tr><td><strong>${esc(u.full_name)}</strong></td><td class="mono">${esc(u.email)}</td><td><span class="badge badge-blue">${esc(u.role)}</span></td><td>${boxes}</td></tr>`;
      })
      .join("");
  } catch (e) {
    showBanner(`Admin load failed: ${e.message}`, "err");
  }
}

async function handleCreateClient(ev) {
  ev.preventDefault();
  const inp = document.getElementById("new-client-name");
  try {
    await api("/api/clients", { method: "POST", json: { name: inp.value.trim() } });
    inp.value = "";
    showBanner("Client workspace created.", "ok");
    await loadFirmAdmin();
  } catch (e) {
    showBanner(`Create client failed: ${e.message}`, "err");
  }
}

async function handleCreateMember(ev) {
  ev.preventDefault();
  const checked = Array.from(document.querySelectorAll('input[name="new-m-client"]:checked')).map((x) => x.value);
  try {
    await api("/api/firm/members", {
      method: "POST",
      json: {
        full_name: document.getElementById("m-name").value.trim(),
        email: document.getElementById("m-email").value.trim(),
        password: document.getElementById("m-pass").value,
        role: document.getElementById("m-role").value,
        client_ids: checked,
      },
    });
    document.getElementById("m-name").value = "";
    document.getElementById("m-email").value = "";
    document.getElementById("m-pass").value = "";
    showBanner("Member added to firm.", "ok");
    await loadFirmAdmin();
  } catch (e) {
    showBanner(`Add member failed: ${e.message}`, "err");
  }
}

async function toggleMemberClient(userId, clientId, isChecked, currentIds) {
  const next = new Set(currentIds);
  if (isChecked) next.add(clientId);
  else next.delete(clientId);
  try {
    await api(`/api/firm/members/${userId}/clients`, { method: "PUT", json: { client_ids: Array.from(next) } });
    await loadFirmAdmin();
  } catch (e) {
    showBanner(`Membership update failed: ${e.message}`, "err");
    await loadFirmAdmin();
  }
}

// ----------------------------------------------------------------------------- ops
async function loadOps() {
  const box = document.getElementById("ops-body");
  try {
    const o = await api("/api/ops");
    const br = o.llm.breaker || {};
    const brBadge =
      br.state === "closed"
        ? '<span class="badge badge-green">CLOSED (Healthy)</span>'
        : br.state === "half_open"
        ? '<span class="badge badge-amber">HALF-OPEN</span>'
        : '<span class="badge badge-red">OPEN (Cooling Down)</span>';
    box.innerHTML = `
      <div class="kpi-grid">
        <div class="kpi"><div class="small muted">Queued / Running</div><div class="kpi-num">${o.queue.queued} / ${o.queue.running}</div><div class="small muted">Cap: ${o.queue.per_firm_concurrency_cap}/firm · ${o.queue.global_worker_slots} global</div></div>
        <div class="kpi"><div class="small muted">Oldest Queued Age</div><div class="kpi-num">${o.queue.oldest_queued_age_s}s</div><div class="small muted">Alert SLO: &gt; 300s</div></div>
        <div class="kpi"><div class="small muted">Query Latency (24h)</div><div class="kpi-num">${o.queries_24h.p50_ms} / ${o.queries_24h.p95_ms} ms</div><div class="small muted">p50 / p95 (${o.queries_24h.count} queries)</div></div>
        <div class="kpi"><div class="small muted">Retrieval Cache Hit Rate</div><div class="kpi-num">${Math.round((o.cache.hit_rate || 0) * 100)}%</div><div class="small muted">${o.cache.entries}/${o.cache.max_entries} entries · TTL ${o.cache.ttl_s}s</div></div>
        <div class="kpi"><div class="small muted">Gemini Circuit Breaker</div><div style="margin-top:8px;">${brBadge}</div><div class="small muted" style="margin-top:6px;">Calls: ${br.total_calls || 0} · Errors: ${br.total_errors || 0}</div></div>
      </div>
      <div class="card">
        <h4 style="margin-top:0;">Runtime Configuration &amp; Failure Breakdown</h4>
        <div class="pre-box">${esc(JSON.stringify(o, null, 2))}</div>
      </div>`;
  } catch (e) {
    box.innerHTML = `<div class="alert alert-err">Ops telemetry failed: ${esc(e.message)}</div>`;
  }
}

init();
