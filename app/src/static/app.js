// Deploy Hub frontend — plain JS, no build step, no inline scripts (CSP-safe).
// All dynamic text goes through textContent/append, never innerHTML.
"use strict";

const TOKEN_KEY = "access_token";
const KIND = { static: "Website", python: "Python", node: "Node.js" };
const ACCEPT = ".zip,.tar.gz,.tgz,.tar,.html,.htm,.py,.js,.mjs,.cjs";
const state = { me: null, platform: null, apps: [], page: 1, totalPages: 1, timer: null };

const $ = (sel) => document.querySelector(sel);
const getToken = () => localStorage.getItem(TOKEN_KEY);
const setToken = (t) => localStorage.setItem(TOKEN_KEY, t);
const clearToken = () => localStorage.removeItem(TOKEN_KEY);
const fmtSize = (n) => (n >= 1048576 ? `${(n / 1048576).toFixed(1)} MiB` : `${Math.max(1, Math.round(n / 1024))} KiB`);

function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === false || value == null) continue;
    if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else el.setAttribute(key, value === true ? "" : value);
  }
  for (const kid of kids.flat()) {
    if (kid === false || kid == null) continue;
    el.append(kid instanceof Node ? kid : String(kid));
  }
  return el;
}

async function api(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  const token = getToken();
  if (token) headers.Authorization = `Bearer ${token}`;
  let res;
  try {
    res = await fetch(path, { ...options, headers });
  } catch (err) {
    if (err instanceof TypeError) {
      throw new Error("Could not reach the Deploy Hub API. Check your connection and that the deployed website is healthy, then try again.");
    }
    throw err;
  }
  if (res.status === 204) return null;
  let body = null;
  try { body = await res.json(); } catch { /* no body */ }
  if (!res.ok) {
    const d = body && body.detail;
    throw new Error(Array.isArray(d) ? d.map((x) => x.msg).join(", ") : d || `Request failed (${res.status})`);
  }
  return body;
}

function notify(message, isError = false) {
  const el = $("#notice");
  el.textContent = message;
  el.className = "notice" + (isError ? " error" : "");
  el.hidden = !message;
}

// ── shell ────────────────────────────────────────────────────────────────────
function buildShell() {
  document.body.replaceChildren(
    h("header", null,
      h("h1", null, "Deploy Hub"),
      h("p", { class: "muted" }, "Upload a website or app, deploy it on the cluster, open it from here. ",
        h("span", { id: "backend-pill", class: "pill" }))),
    h("main", null,
      h("div", { id: "notice", class: "notice", hidden: true }),
      h("div", { id: "banner" }),
      h("section", null, h("h2", null, "Deployed apps"), h("div", { id: "apps", class: "grid" }), h("div", { id: "pager", class: "pager" })),
      h("section", null, h("h2", null, "Deploy something new"), h("div", { id: "deploy" })),
      h("section", null, h("h2", null, "Account"), h("div", { id: "auth" }))),
    h("dialog", { id: "logs-dialog" },
      h("div", { class: "dialog-head" },
        h("strong", { id: "logs-title" }),
        h("div", null, h("button", { id: "logs-refresh" }, "Refresh"), " ", h("button", { id: "logs-close" }, "Close"))),
      h("pre", { id: "logs-body" })),
  );
}

function renderBanner() {
  const p = state.platform;
  const box = $("#banner");
  box.replaceChildren();
  $("#backend-pill").textContent = p ? `backend: ${p.backend}` : "";
  if (!p) return;
  if (!p.ready) box.append(h("div", { class: "banner warn" }, p.detail || "Deployments are unavailable right now."));
  else if (p.backend === "simulated") {
    box.append(h("div", { class: "banner info" }, "No cluster detected: only static websites can be deployed (served by the platform itself)."));
  }
}

// ── apps ─────────────────────────────────────────────────────────────────────
function pickFile(onPick) {
  const input = h("input", { type: "file", accept: ACCEPT });
  input.addEventListener("change", () => input.files[0] && onPick(input.files[0]));
  input.click();
}

async function act(label, fn) {
  notify(`${label}…`);
  try { await fn(); notify(`${label}: done.`); await loadApps(); }
  catch (err) { notify(err.message, true); }
}

function redeploy(app, file) {
  const fd = new FormData();
  if (file) fd.append("file", file);
  return api(`/api/v1/deployments/${app.slug}/redeploy`, { method: "POST", body: fd });
}
const control = (app, action) => api(`/api/v1/deployments/${app.slug}/${action}`, { method: "POST" });

async function showLogs(app) {
  const dlg = $("#logs-dialog");
  const body = $("#logs-body");
  $("#logs-title").textContent = `Logs — ${app.name}`;
  const load = async () => {
    body.textContent = "Loading…";
    try { body.textContent = (await api(`/api/v1/deployments/${app.slug}/logs?tail=300`)).logs; }
    catch (err) { body.textContent = err.message; }
  };
  $("#logs-refresh").onclick = load;
  $("#logs-close").onclick = () => dlg.close();
  if (!dlg.open) dlg.showModal();
  await load();
}

function appCard(a) {
  const mine = state.me && (state.me.is_admin || state.me.id === a.owner_id);
  const open = a.status === "running"
    ? h("a", { class: "btn primary", href: a.open_url, target: "_blank", rel: "noopener" }, "Open ↗")
    : h("span", { class: "btn primary disabled", title: a.status_detail || a.status }, "Open ↗");
  const actions = [open];
  if (mine) {
    actions.push(
      h("button", { onclick: () => showLogs(a) }, "Logs"),
      h("button", { onclick: () => pickFile((f) => act("Updating", () => redeploy(a, f))) }, "Update"),
      h("button", { onclick: () => act("Restarting", () => redeploy(a, null)) }, "Restart"),
      a.status === "stopped"
        ? h("button", { onclick: () => act("Starting", () => control(a, "start")) }, "Start")
        : h("button", { onclick: () => act("Stopping", () => control(a, "stop")) }, "Stop"),
      h("button", {
        class: "btn danger",
        onclick: () => confirm(`Delete “${a.name}”?`) &&
          act("Deleting", () => api(`/api/v1/deployments/${a.slug}`, { method: "DELETE" })),
      }, "Delete"),
    );
  }
  return h("article", { class: "card" },
    h("div", { class: "card-head" },
      h("strong", null, a.name),
      h("span", { class: `pill ${a.status}` }, a.status)),
    h("span", { class: "muted" }, `${KIND[a.kind] || a.kind} · rev ${a.revision} · ${fmtSize(a.size_bytes)} · by ${a.owner}`),
    a.description && h("p", { class: "muted" }, a.description),
    a.status_detail && a.status !== "running" && h("p", { class: "muted" }, a.status_detail),
    h("div", { class: "card-actions" }, ...actions));
}

function renderApps() {
  const box = $("#apps");
  box.replaceChildren(...(state.apps.length ? state.apps.map(appCard) : [h("p", { class: "muted" }, "Nothing deployed yet.")]));
  const pager = $("#pager");
  pager.replaceChildren();
  if (state.totalPages > 1) {
    pager.append(
      h("button", { disabled: state.page <= 1, onclick: () => { state.page--; loadApps(); } }, "← Prev"),
      h("span", { class: "muted" }, `Page ${state.page} of ${state.totalPages}`),
      h("button", { disabled: state.page >= state.totalPages, onclick: () => { state.page++; loadApps(); } }, "Next →"));
  }
}

async function loadApps() {
  clearTimeout(state.timer);
  try {
    const data = await api(`/api/v1/deployments?page=${state.page}&page_size=12`);
    state.apps = data.items;
    state.totalPages = data.total_pages;
    renderApps();
  } catch (err) {
    console.error(err);
  }
  const busy = state.apps.some((a) => a.status === "deploying");
  clearTimeout(state.timer);
  state.timer = setTimeout(loadApps, busy ? 4000 : 20000);
}

// ── deploy form ──────────────────────────────────────────────────────────────
function renderDeploy() {
  const box = $("#deploy");
  box.replaceChildren();
  if (!state.me) return box.append(h("p", { class: "muted" }, "Log in to deploy."));
  if (!state.me.can_deploy) {
    return box.append(h("p", { class: "muted" }, "Your account can browse and open apps but is not allowed to deploy. Ask the platform admin to add you to DEPLOYER_ALLOWED_EMAILS."));
  }
  if (state.platform && !state.platform.ready) {
    return box.append(h("p", { class: "error" }, state.platform.detail || "Deployments are temporarily unavailable. Try again when the backend is ready."));
  }
  const supported = new Set((state.platform && state.platform.kinds) || ["static", "python", "node"]);
  const status = h("p", { class: "muted" });
  const submit = h("button", { type: "submit", class: "primary" }, "Deploy");
  const guide = h("aside", { class: "deploy-guide" },
    h("strong", null, "What can I deploy?"),
    h("p", null, "Upload one source file or a ZIP, TAR.GZ, TGZ, or TAR archive. Archives may contain your whole project; .git, node_modules, virtual environments, and .env files are skipped."),
    h("ul", null,
      h("li", null, "Static website: include index.html at the archive root. A single .html file also works."),
      h("li", null, "Python: include main.py, app.py, server.py, or run.py; or a requirements.txt plus a Python entry point."),
      h("li", null, 'Node.js: include package.json (ideally with a "start" script), or server.js, index.js, app.js, or main.js.'),
    ),
    h("p", null, "Choose Auto-detect or select a type. Python and Node.js apps need a Kubernetes backend; without a cluster, only static sites can run."),
    h("p", null, "For Python or Node.js, your server must listen on 0.0.0.0 and the provided $PORT. Add dependencies in requirements.txt or package.json."),
    h("div", { class: "sample-downloads" },
      h("span", { class: "field-help" }, "Download starter examples:"),
      h("a", { href: "/static/samples/index.html", download: "index.html" }, "HTML website"),
      h("a", { href: "/static/samples/server.py", download: "server.py" }, "Python app"),
      h("a", { href: "/static/samples/server.js", download: "server.js" }, "Node.js app")));
  const form = h("form", null,
    h("label", null, "Name", h("input", { name: "name", required: true, maxlength: 100, placeholder: "My site" })),
    h("label", null, "Description (optional)", h("textarea", { name: "description", rows: 2, maxlength: 1000 })),
    h("label", null, "Type",
      h("select", { name: "kind" },
        h("option", { value: "auto" }, "Auto-detect"),
        h("option", { value: "static", disabled: !supported.has("static") }, "Static website"),
        h("option", { value: "python", disabled: !supported.has("python") }, "Python app (Kubernetes required)"),
        h("option", { value: "node", disabled: !supported.has("node") }, "Node.js app (Kubernetes required)"))),
    h("label", null, "Start command (optional, Python/Node — listen on $PORT)",
      h("input", { name: "start_command", maxlength: 300, placeholder: "python -m uvicorn app:app --host 0.0.0.0 --port $PORT" })),
    h("label", null, "Code file or archive", h("input", { name: "file", type: "file", required: true, accept: ACCEPT }), h("span", { class: "field-help" }, "Accepted: .zip, .tar.gz, .tgz, .tar, .html, .htm, .py, .js, .mjs, .cjs. Upload and unpacked size limits apply.")),
    submit, status);

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    submit.disabled = true;
    status.className = "muted";
    status.textContent = "Uploading and deploying…";
    try {
      const app = await api("/api/v1/deployments", { method: "POST", body: new FormData(form) });
      status.textContent = `Deployed “${app.name}”. It shows Running once the pod is ready.`;
      form.reset();
      await loadApps();
    } catch (err) {
      status.className = "error";
      status.textContent = err.message;
    } finally {
      submit.disabled = false;
    }
  });
  box.append(guide, form);
}

// ── account ──────────────────────────────────────────────────────────────────
function renderAuth() {
  const box = $("#auth");
  box.replaceChildren();
  if (state.me) {
    box.append(h("p", null, "Signed in as ", h("strong", null, state.me.email), " ",
      h("button", {
        onclick: async () => {
          try { await api("/api/v1/auth/logout", { method: "POST" }); } catch { /* log out locally anyway */ }
          clearToken();
          await refreshSession();
        },
      }, "Log out")));
    return;
  }
  let mode = "login";
  const draw = () => {
    const err = h("p", { class: "error" });
    const form = h("form", null,
      h("input", { name: "email", type: "email", placeholder: "Email", required: true }),
      h("input", { name: "password", type: "password", placeholder: "Password (8+ chars, letter + number)", required: true, minlength: 8 }),
      h("button", { type: "submit", class: "primary" }, mode === "login" ? "Log in" : "Sign up"), err);
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      err.textContent = "";
      try {
        const body = await api(`/api/v1/auth/${mode}`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(Object.fromEntries(new FormData(form))),
        });
        setToken(body.access_token);
        await refreshSession();
      } catch (ex) { err.textContent = ex.message; }
    });
    const tab = (m, label) => h("button", { class: mode === m ? "active" : "", onclick: () => { mode = m; draw(); } }, label);
    box.replaceChildren(h("div", { class: "auth-toggle" }, tab("login", "Log in"), tab("signup", "Sign up")), form);
  };
  draw();
}

// ── boot ─────────────────────────────────────────────────────────────────────
async function refreshSession() {
  state.me = null;
  if (getToken()) {
    try { state.me = await api("/api/v1/auth/me"); } catch { clearToken(); }
  }
  try { state.platform = await api("/api/v1/platform"); } catch { state.platform = null; }
  renderBanner();
  renderAuth();
  renderDeploy();
  renderApps();
}

document.addEventListener("DOMContentLoaded", async () => {
  buildShell();
  await refreshSession();
  await loadApps();
});
