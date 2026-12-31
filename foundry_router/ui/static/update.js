/* Overview -> Update, and the line about a newer release on every page (v0.181.404,
   self_update.py, docs/ROUTER_UPDATE.md).
   - UpdateUI.notice(): asks the router and puts one line under the page's header when there is
     something to say. It runs by itself on every page that loads this file.
   - UpdateUI.mount(el, {api, toast}): the page itself. It stays open while the router restarts:
     it asks /health until the new version answers, then loads itself again. */
(function () {
  "use strict";
  const U = window.UpdateUI = window.UpdateUI || {};
  const esc = s => String(s == null ? "" : s).replace(/[&<>"']/g,
    c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  U.esc = esc;
  const css = `
  .fru-line { display:flex; flex-wrap:wrap; gap:4px 12px; align-items:center; padding:7px 16px; font-size:13px;
    background:var(--info-bg,#172a37); color:var(--fg,#e6e6e6); border-bottom:1px solid var(--line,#2a2e39); }
  body.nav-side > .fru-line { grid-area:note; } body > .fru-line { flex:none; }
  .fru-line.bad { background:var(--bad-bg,#3c1a17); }
  .fru-line a { color:var(--info,#7db4d8); font-weight:600; }
  .fru-steps { list-style:none; padding:0; margin:10px 0; max-width:640px; }
  .fru-steps li { display:grid; grid-template-columns:22px 1fr auto; gap:8px; padding:5px 0; border-bottom:1px solid var(--line); }
  .fru-steps .now { font-weight:600; }
  .fru-steps .todo { color:var(--dim); }
  .fru-steps .m-done { color:var(--ok); } .fru-steps .m-bad { color:var(--bad); } .fru-steps .m-now { color:var(--accent); }
  .fru-notes { max-width:80ch; max-height:46vh; overflow:auto; padding-right:8px; }
  .fru-notes h4 { margin:12px 0 4px; } .fru-notes ul { margin:4px 0; padding-left:20px; } .fru-notes p { margin:6px 0; }
  .fru-cmd { display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
  .fru-cmd code { background:var(--field); border:1px solid var(--line); border-radius:6px; padding:7px 10px; overflow-wrap:anywhere; }
  .fru-facts { display:grid; grid-template-columns:max-content 1fr; gap:4px 16px; margin:8px 0; }
  .fru-facts dt { color:var(--dim); } .fru-facts dd { margin:0; overflow-wrap:anywhere; }
  .fru-box { border:1px solid var(--line); border-left:4px solid var(--warn); border-radius:6px; padding:8px 12px; margin:10px 0; }
  .fru-box.bad { border-left-color:var(--bad); background:none; color:var(--fg); } .fru-box.good { border-left-color:var(--ok); }
  .fru-log { white-space:pre-wrap; overflow:auto; max-height:260px; font-size:12px; background:var(--field); padding:8px; border-radius:6px; }
  .fru-set label { display:block; margin:6px 0; } .fru-set input[type=number] { width:70px; }
  @media (max-width:600px) { .fru-facts { grid-template-columns:1fr; gap:0; } .fru-facts dd { margin-bottom:8px; } }`;
  const style = document.createElement("style"); style.textContent = css; document.head.append(style);

  const STEPS = [["check", "Check the release and its signature"], ["build", "Build it beside the running router"],
    ["try", "Try it without data and without network"], ["move", "Move the files on the machine"],
    ["stop", "Stop the router, copy its databases and settings"], ["switch", "Start the new version"],
    ["wait", "Wait until it answers and stays up"]];
  const gb = n => n < 1048576 * 100 ? Math.max(1, Math.round(n / 1048576)) + " MB" : (n / 1073741824).toFixed(n < 10737418240 ? 1 : 0) + " GB";
  const cap = s => String(s || "").replace(/^./, c => c.toUpperCase());
  const when = t => t ? new Date(t * 1000).toLocaleString([], {weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit"}) : "never";
  const ago = t => { const m = Math.max(0, Math.round((Date.now() / 1000 - t) / 60)); return m < 1 ? "less than a minute ago" : m < 90 ? `${m} minute${m === 1 ? "" : "s"} ago` : m < 2880 ? `${Math.round(m / 60)} hours ago` : when(t); };
  U.gb = gb;

  // ------------------------------------------------------------------ release notes
  // headings, lists, bold and code. Everything else, HTML too, is shown as the text it is.
  U.notes = function (text) {
    const inline = s => esc(s).replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>");
    const out = []; let list = [], para = [];
    const flush = () => {
      if (para.length) out.push(`<p>${inline(para.join(" "))}</p>`);
      if (list.length) out.push(`<ul>${list.map(x => `<li>${inline(x)}</li>`).join("")}</ul>`);
      para = []; list = [];
    };
    for (const raw of String(text || "").split(/\r?\n/)) {
      const l = raw.trim(), h = l.match(/^#{1,6}\s+(.*)$/), li = l.match(/^[-*]\s+(.*)$/);
      if (!l) flush();
      else if (h) { flush(); out.push(`<h4>${inline(h[1])}</h4>`); }
      else if (li) { if (para.length) flush(); list.push(li[1]); }
      else if (list.length && /^\s/.test(raw)) list[list.length - 1] += " " + l;
      else { if (list.length) flush(); para.push(l); }
    }
    flush();
    return out.join("");
  };

  // ------------------------------------------------------------------ the line on every page
  function heads() {
    const h = {accept: "application/json"};
    try { const k = localStorage.getItem("foundryAdminKey"); if (k) h.Authorization = "Bearer " + k; } catch (e) {}
    return h;
  }
  let noticeTimer = 0;
  U.notice = async function () {
    clearTimeout(noticeTimer);
    let v = null, wait = 600000;
    try {
      const r = await fetch("/admin/api/update/notice", {credentials: "same-origin", headers: heads()});
      if (r.ok) v = await r.json();
      else wait = 3600000;                       // no admin here: this page says nothing
    } catch (e) { wait = 15000; }
    let el = document.getElementById("fr-update");
    const there = /\/ui\/?$/.test(location.pathname) && location.hash === "#Update";
    const link = text => `<a href="/ui#Update">${text}</a>`;
    const html = !v || there ? "" : v.stuck ? `<b>An update of the router needs a person.</b> ${link("See what happened")}`
      : v.under_way ? `<b>The router is being updated.</b> ${link("See how it goes")}`
      : v.available ? `<b>Foundry Router v${esc(v.available)} is out.</b> <span>This one is v${esc(v.version)}${v.gap ? "; it is installed in the next gap" : ""}.</span> ${link("See what is new")}` : "";
    if (v && v.under_way) wait = 5000;
    if (!html) { if (el) el.remove(); }
    else {
      if (!el) {
        el = document.createElement("div"); el.id = "fr-update"; el.setAttribute("role", "status");
        const top = document.querySelector("body > header, body > nav");
        if (top) top.after(el); else document.body.prepend(el);
      }
      el.className = "fru-line" + (v.stuck ? " bad" : "");
      if (el.innerHTML !== html) el.innerHTML = html;
    }
    noticeTimer = setTimeout(U.notice, wait);
  };
  window.addEventListener("hashchange", () => U.notice());

  // ------------------------------------------------------------------ the page
  const cmdBox = c => `<div class="fru-cmd"><code>${esc(c)}</code><button class="act" data-copy="${esc(c)}">Copy</button></div>`;
  const where = (v, c) => (v.folder ? `cd ${/^[\w./-]+$/.test(v.folder) ? v.folder : "'" + v.folder.replace(/'/g, "'\\''") + "'"} && ` : "") + c;

  U.steps = function (last) {
    const at = STEPS.findIndex(s => s[0] === last.step), state = last.state;
    return `<ol class="fru-steps">${STEPS.map(([k, text], i) => {
      const done = state === "done" || i < at || (state === "back" && at < 0), here = i === at && state !== "done";
      const mark = done ? `<span class="m-done" aria-label="done">✓</span>` : here ? (state === "working"
        ? `<span class="m-now" aria-label="now">●</span>` : `<span class="m-bad" aria-label="failed">✗</span>`) : `<span aria-hidden="true">·</span>`;
      return `<li class="${here ? "now" : done ? "" : "todo"}">${mark}<span>${text}</span><span class="hint">${here && state === "working" ? esc(ago(last.at).replace(" ago", "")) : ""}</span></li>`;
    }).join("")}</ol>`;
  };
  function lastHtml(v) {
    const l = v.helper.last || {};
    if (!l.state || (!v.under_way && l.state === "working")) return "";
    // an old success, and what went wrong on the way to a version that is behind us, are history
    if (l.state === "done" && Date.now() / 1000 - l.at > 172800) return "";
    if ((l.state === "failed" || l.state === "back") && (l.version === v.version || (l.from && l.from !== v.version))) return "";
    const back = l.step === "back" && l.state === "working";
    const title = l.state === "working" ? (back ? `Going back to v${esc(l.from)}` : `Installing v${esc(l.version)}`)
      : l.state === "done" ? `v${esc(l.version)} was installed ${esc(when(l.at))}`
      : l.state === "back" ? `v${esc(l.version)} did not come back, so the router went back to v${esc(l.from)}`
      : l.state === "stuck" ? "The update needs a person" : `v${esc(l.version || "")} was not installed`;
    const copy = l.copy && l.copy.files ? `<p class="hint">The copy from before it holds ${esc(l.copy.files.map(f => f.name).join(", "))} and the settings. Not in it: ${esc((l.copy.left_out || []).join(", ") || "nothing")}.</p>` : "";
    const cls = l.state === "done" ? "good" : l.state === "working" ? "" : "bad";
    return `<div class="card"><div class="card-h">${title}</div>
      ${l.reason ? `<div class="fru-box ${cls}">${esc(l.reason)}</div>` : ""}
      ${back ? "" : l.state === "done" ? "" : U.steps(l)}
      ${l.log ? `<details><summary>The last lines of its log</summary><pre class="fru-log">${esc(l.log)}</pre></details>` : ""}${copy}
      ${l.state === "done" ? `<p>Its secret store is locked until you unlock it on <a href="#Secrets">Access, Secrets</a>. If the Foundry Client on your PC is older, update it next.</p>` : ""}</div>`;
  }
  function busyHtml(b) {
    const li = [];
    (b.sprints || []).forEach(s => li.push(`sprint <b>${esc(s.id)}</b> of ${esc(s.project)} (${esc(String(s.state).toLowerCase())})`));
    (b.calls || []).forEach(c => li.push(`${c.count} call${c.count === 1 ? "" : "s"} to ${esc(c.model)}, for ${Math.round(c.seconds)} seconds`));
    (b.other || []).forEach(o => li.push(esc(o)));
    return li.length ? `<ul>${li.map(x => `<li>${x}</li>`).join("")}</ul>` : "";
  }
  U.html = function (v) {
    const n = v.newest || {}, s = v.settings, r = v.room, off = v.may ? "" : "disabled", b = v.blocked || {}, setup = b.code === "no_helper";
    const working = v.under_way || v.waiting;
    const soon = n.version && !v.available && n.version !== v.version && !n.signed;
    const head = v.available ? `v${esc(n.version)} is out` : soon ? `v${esc(n.version)} is not ready yet` : n.version ? "This is the newest release" : "Not checked yet";
    const busy = busyHtml(v.busy);
    const why = !v.available ? "" : working ? "" : b.text ? `<div class="fru-box${setup ? "" : " bad"}">${esc(cap(b.text))}.${b.code === "no_room" ? ` <a href="#Storage">Open Storage</a>` : ""}</div>` : "";
    const who = v.available && !v.may ? `<div class="fru-box">To update from this page, ${esc(v.need)}.</div>` : "";
    const buttons = v.available && !working && v.may && !b.code ? (v.gap && v.gap.version
      ? `<p>v${esc(v.gap.version)} ${v.gap.held ? `waits: ${esc(v.gap.held)} was stopped after you asked for it. It is installed when that is over and nothing is running` : "is installed as soon as nothing is running"} (asked for ${esc(ago(v.gap.at))}).</p><p><button class="act primary" id="fru-now">Update now</button> <button class="act" id="fru-cancel">Do not wait</button></p>`
      : `<p><button class="act primary" id="fru-now">Update now</button> ${busy ? `<button class="act" id="fru-gap">Wait for a gap</button>` : ""}</p>`) : "";
    const noRoom = b.code === "no_room" && r.missing > 0;
    const byHand = v.available && !working && (!v.may || b.code) && !["stuck", "blocked", "under_way"].includes(b.code) && !(b.code === "no_room" && !noRoom)
      ? `<p>On the router's own machine, as root:</p>${setup ? cmdBox(where(v, v.setup_command)) + `<p class="hint">Run it once in the router's folder. From then on this page can update the router. To update just this once instead:</p>` : ""}${cmdBox(where(v, v.command + (noRoom ? " --no-copy" : "")))}${noRoom ? `<p class="hint">Without a copy: if the new version does not start, the one before comes back with the databases as they are then.</p>` : ""}` : "";
    const helper = !v.available && !v.helper.there ? `<p>${v.helper.beat ? "The update helper on the router's machine does not answer. Run this there again, as root:" : "To update from this page, run this once on the router's own machine, as root, in the router's folder:"}</p>${cmdBox(where(v, v.setup_command))}` : "";
    return `<h2 style="margin-top:0">Update</h2>
    ${v.waiting && !v.under_way ? `<div class="card"><div class="card-h">Asked for</div><p>The helper on the router's machine takes it within a few seconds.</p></div>` : ""}
    ${v.helper.stuck && (v.helper.last || {}).state !== "stuck" ? `<div class="fru-box bad">${esc(v.helper.stuck)}</div>` : ""}
    ${lastHtml(v)}
    <div class="card"><div class="card-h">${head}<span class="grow" style="flex:1"></span><button class="act" id="fru-check">Check now</button></div>
      <p>This router runs v${esc(v.version)}. <span class="hint">Checked ${esc(v.looked ? ago(v.looked) : "never")}${v.error ? `; the last check failed: ${esc(v.error)}` : ""}.</span></p>
      ${soon ? `<div class="fru-box">v${esc(n.version)} is on GitHub, but it cannot be installed yet: ${esc(n.why)}.</div>` : ""}
      ${v.available && !working ? `<dl class="fru-facts">
        <dt>The router stops</dt><dd>for some minutes near the end. ${busy ? "It would interrupt:" + busy : "Nothing is running right now."}</dd>
        <dt>A copy first</dt><dd>${esc(gb(r.copy))}: ${esc(r.holds.join(", "))}. ${esc(gb(r.free))} are free. Not in it, and not touched: ${esc(r.left_out.join(", ") || "nothing")}.</dd>
        <dt>If it does not start</dt><dd>the router goes back to v${esc(v.version)} by itself, with that copy.${(v.personal || []).length ? ` A connection that belongs to one person (${esc(v.personal.join(", "))}) is an ordinary one there when that copy, or the version, does not know it: it is then switched off, and nobody can use it until you switch it on.` : ""}</dd>
        <dt>Afterwards</dt><dd>unlock the secret store on Access, Secrets.${v.stops.length ? " A stop of Claude or ChatGPT stays." : ""}</dd></dl>` : ""}
      ${why}${who}${buttons}${byHand}${helper}
      ${v.available ? `<details ${working ? "" : "open"}><summary>What is new in v${esc(n.version)} (${esc(String(n.at || "").slice(0, 10))})</summary><div class="fru-notes">${U.notes(n.notes) || "<p>No notes.</p>"}</div></details>` : ""}</div>
    <div class="card fru-set"><div class="card-h">Settings</div>
      <label><input type="checkbox" data-upd="check" ${s.check ? "checked" : ""}> Look for a newer release every <input type="number" data-upd="check_hours" min="1" max="168" value="${esc(s.check_hours)}"> hours</label>
      <label><input type="checkbox" data-upd="auto" ${s.auto ? "checked" : ""} ${v.may || s.auto ? "" : "disabled"}> Install it by itself, in the two hours after <input type="time" data-upd="auto_at" value="${esc(s.auto_at)}" ${off}> by the router's clock (${esc(v.clock)} now)</label>
      <p class="hint">By itself only when nothing is running, there is room for the copy, and neither Claude nor ChatGPT is stopped. The secret store then stays locked until you unlock it, and a release that failed is not tried again. It looks for releases then, whatever the line above says.${v.may ? "" : " " + esc("To switch it on: " + v.need + ".")}</p>
      <p><button class="act primary" id="fru-save">Save update settings</button></p></div>`;
  };

  function ask(v) {                              // the question before it starts
    return new Promise(done => {
      const busy = busyHtml(v.busy), d = document.createElement("dialog");
      d.setAttribute("aria-labelledby", "fru-q");
      d.innerHTML = `<form method="dialog"><h3 id="fru-q">Update the router to v${esc(v.newest.version)}?</h3>
        <p>It goes on running while the new version is built. Then it stops for some minutes.</p>
        ${busy ? `<p>This would be interrupted:</p>${busy}` : ""}
        <p><button class="act primary" value="now">${busy ? "Update anyway" : "Update now"}</button>
        ${busy ? `<button class="act" value="gap">Wait for a gap</button>` : ""} <button class="act" value="">Cancel</button></p></form>`;
      d.onclose = () => { const x = d.returnValue; d.remove(); done(x); };
      document.body.append(d); d.showModal();
    });
  }

  let timer = 0, el = null, t = null, seen = "", version = "", edited = false;
  async function answers() {
    try { const r = await fetch("/health", {cache: "no-store"}); return r.ok ? (await r.json()).version || "" : ""; } catch (e) { return ""; }
  }
  function later(ms) { clearTimeout(timer); timer = setTimeout(turn, ms); }
  const here = () => !!(el && el.isConnected && el.querySelector("#fru-check"));   // (another tab uses the same place)
  async function turn() {
    if (!here()) return;
    let v = null;
    try { v = await t.api("update"); } catch (e) {
      if (e && e.stale) return;
      const now = await answers();
      if (now && now !== version) return location.reload();
      const w = document.getElementById("fru-away");
      if (!w && !now) el.insertAdjacentHTML("afterbegin", `<div class="fru-box" id="fru-away" role="status">The router does not answer just now. During an update that is normal for some minutes: this page waits for it.</div>`);
      return later(3000);
    }
    const w = document.getElementById("fru-away"); if (w) w.remove();
    if (v.version !== version) return location.reload();      // the new version's own page
    show(v);
  }
  function show(v) {
    const now = JSON.stringify([v.newest, v.helper.last, v.helper.stuck, v.helper.there, v.blocked, [v.busy.calls.map(c => [c.model, c.count]), v.busy.sprints, v.busy.other], v.gap, v.waiting, v.under_way, v.settings, v.may, v.looked]);
    const typing = el.contains(document.activeElement) && /INPUT/.test(document.activeElement.tagName);
    if (now !== seen && !(typing && seen)) { seen = now; paint(v); }
    later(v.under_way || v.waiting ? 3000 : 15000);
  }
  function paint(v) {
    const open = [...el.querySelectorAll("details")].map(x => x.open), y = (el.querySelector(".fru-notes") || {}).scrollTop;
    const fields = () => [...el.querySelectorAll("[data-upd]")], act = el.contains(document.activeElement) ? document.activeElement : null;
    const typed = edited ? fields().map(i => i.type === "checkbox" ? i.checked : i.value) : null;
    const spot = act && (act.id ? "#" + act.id : act.dataset.copy ? `[data-copy="${CSS.escape(act.dataset.copy)}"]` : "");
    const box = act && act.tagName === "SUMMARY" ? [...el.querySelectorAll("summary")].indexOf(act) : -1;
    version = v.version;
    el.innerHTML = U.html(v);
    if (typed) fields().forEach((i, n) => { if (i.type === "checkbox") i.checked = typed[n]; else i.value = typed[n]; });
    fields().forEach(i => { i.oninput = i.onchange = () => { edited = true; }; });
    const back = box >= 0 ? el.querySelectorAll("summary")[box] : spot && el.querySelector(spot); if (back) back.focus({preventScroll: true});
    const ds = [...el.querySelectorAll("details")];
    if (open.length === ds.length) ds.forEach((x, i) => { x.open = open[i]; });
    if (y) (el.querySelector(".fru-notes") || {}).scrollTop = y;
    const on = (id, fn) => { const b = el.querySelector(id); if (b) b.onclick = async () => {
      b.disabled = true;
      try { await fn(b); } catch (e) { if (!e.stale) t.toast(e.message, true); }
      b.disabled = false;
    }; };
    const send = (path, body, method) => t.api(path, {method: method || "POST", body}).then(x => { if (here()) { seen = ""; show(x); } return x; });
    on("#fru-check", async () => { const x = await send("update/check", {}); t.toast(x.error ? "The check failed: " + x.error : "Checked", !!x.error); U.notice(); });
    on("#fru-now", async () => {
      let fresh = await t.api("update"), a = "";
      for (;;) {
        a = await ask(fresh);
        if (!a) return;
        // only what the question named may be interrupted: what began since is asked about again
        try { await send("update/start", {version: fresh.newest.version, when: a, anyway: a === "now" && !!busyHtml(fresh.busy)}); break; }
        catch (e) { if (!e.body || e.body.code !== "busy") throw e; fresh = {...fresh, busy: e.body.busy}; }
      }
      t.toast(a === "now" ? "The update starts" : "It waits for a gap"); U.notice();
    });
    on("#fru-gap", async () => { await send("update/start", {version: v.newest.version, when: "gap"}); t.toast("It waits for a gap"); });
    on("#fru-cancel", async () => { await send("update/cancel", {}); t.toast("It does not wait any more"); U.notice(); });
    on("#fru-save", async () => {
      const body = {};
      el.querySelectorAll("[data-upd]").forEach(i => { if (!i.disabled) body[i.dataset.upd] = i.type === "checkbox" ? i.checked : i.type === "number" ? +i.value : i.value; });
      const x = await t.api("config/updates", {method: "PUT", body});
      edited = false;                    // (not before: the question for the admin key may be cancelled)
      if (here()) { seen = ""; show(x); }
      t.toast("Saved");
    });
    el.querySelectorAll("[data-copy]").forEach(b => { b.onclick = async () => {
      try { await navigator.clipboard.writeText(b.dataset.copy); t.toast("Copied"); }
      catch (e) { const r = document.createRange(); r.selectNodeContents(b.previousElementSibling); const s = getSelection(); s.removeAllRanges(); s.addRange(r); t.toast("Selected: press Ctrl+C"); }
    }; });
  }
  U.mount = async function (into, tools) {
    clearTimeout(timer); el = into; t = tools; seen = ""; edited = false;
    show(await t.api("update"));
  };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", () => U.notice()); else U.notice();
})();
