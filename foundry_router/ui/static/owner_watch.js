/* The Owner that watches one project (v0.181.418, owner_watch.py, docs/OWNER_WATCH.md): its card on
   Automation -> Status, its drawer with the log and the settings, and (v0.181.428, owner_chat.py) the
   chat with it. It only shows what the server says. What the Owner may do after a yes is owner_acts.py's; its
   part of the page is owner_acts.js. */
(function () {
  "use strict";
  const W = window.OwnerWatch = {};
  const esc = s => String(s == null ? "" : s).replace(/[&<>"']/g,
    c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const css = `
  .ow { margin:12px 0; padding:10px 14px; border:1px solid var(--line); border-radius:6px; background:var(--panel); overflow-wrap:anywhere; }
  .ow h2 { margin:0; } .ow p { margin:6px 0; } .ow .ow-say { font-size:15px; }
  .ow-small { display:grid; grid-template-columns:repeat(auto-fit, minmax(min(100%, 320px), 1fr)); gap:12px; margin:0 0 18px; }
  .ow-small .ow { margin:0; min-width:0; } .ow-small .ov-more { margin-left:auto; } .ow-small .ov-more + .ov-more { margin-left:0; } .ow-one { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; } .ow-line .act { margin-left:8px; }
  .ow-sr { position:absolute; width:1px; height:1px; overflow:hidden; clip-path:inset(50%); }
  .ow-list { margin:6px 0; padding:0; list-style:none; } .ow-list > li { padding:8px 0; border-top:1px solid var(--line); }
  .ow-list ul { margin:4px 0; padding-left:18px; } #drawer .ow-list { overflow-wrap:anywhere; }
  #drawer label.ow-f { display:grid; gap:3px; margin:8px 0; } #drawer label.ow-f input, #drawer label.ow-f select { width:100%; box-sizing:border-box; min-height:32px; }
  #ow-form label.sw { display:flex; margin:7px 0; } #drawer .ow-pick { display:flex; gap:6px; align-items:center; margin:4px 0; } #drawer .ow-pick span { flex:1; overflow-wrap:anywhere; }
  #ow-msgs { max-height:55vh; overflow-y:auto; overscroll-behavior:contain; } #ow-msgs p { margin:4px 0; } #ow-msgs .ow-text { white-space:pre-wrap; } #ow-msgs li.ow-me { padding-left:10px; border-left:3px solid var(--line-2); }
  .ow-pics { display:flex; flex-wrap:wrap; gap:6px; margin:6px 0; } .ow-pics img { display:block; max-width:min(100%, 220px); max-height:160px; border:1px solid var(--line); border-radius:4px; } #ow-new img { max-height:72px; } #ow-new span { display:flex; align-items:start; gap:2px; } #ow-write.ow-over { outline:2px dashed var(--line-2); outline-offset:4px; }
  #ow-write textarea, #ow-mem textarea { width:100%; box-sizing:border-box; min-height:72px; resize:vertical; font:inherit; }
  @media (max-width:600px) { #ow-write textarea, #ow-mem textarea { font-size:16px; } #ow-chat .act { min-height:44px; } .ow .row .act { min-height:44px; } #drawer label.ow-f input, #drawer label.ow-f select { min-height:44px; font-size:16px; } }`;
  if (typeof document !== "undefined" && document.head) { const s = document.createElement("style"); s.textContent = css; document.head.append(s); }

  const num = n => Number(n || 0).toLocaleString("en-US");
  const upper = s => String(s || "").replace(/^./, c => c.toUpperCase());
  const many = (n, one, more) => `${num(n)} ${n === 1 ? one : more}`;
  let when = t => new Date(t * 1000).toLocaleString();

  // ---- one line about how it stands
  W.standing = c => {
    if (!c.on) return "Off. Nothing is watched and nothing is asked.";
    if (c.running) return "It is looking now.";
    const n = c.now || {};
    if (n.code === "away") return `The coordinator does not answer${n.since ? ` since ${when(n.since)}` : ""}. It looks again when it is back.`;
    const wait = c.waiting ? ` ${many(c.waiting, "event waits", "events wait")}.` : "";
    if (n.code) return `${upper(n.text)}.${wait}`;
    return c.waiting ? `${many(c.waiting, "event waits", "events wait")} for its next look.` : "It watches. Nothing new has happened.";
  };
  const STATE = {done: "", running: "looking now", failed: "no answer", gave_way: "gave way", cut_off: "cut off"};
  const VERDICT = {
    same: h => h.who ? `<span class="pill ok">the same was done</span> ${h.before ? "already before it looked, " : ""}by ${esc(h.who)}, ${esc(when(h.ts))}` : `<span class="pill ok">nobody did anything either</span>`,
    other: h => `<span class="pill warn">something else was done</span> ${esc(h.text)}, by ${esc(h.who)}, ${esc(when(h.ts))}`,
    by_itself: h => `<span class="pill info">it went on by itself</span> ${esc(h.text)}, ${esc(when(h.ts))}`,
    nothing: () => `<span class="pill">nothing was done</span>`};
  W.happened = (h, final) => !h ? "" : !final && (h.verdict === "nothing" || (h.verdict === "same" && !h.who)) ? `<span class="hint" style="margin:0">nothing has happened so far; it is compared for an hour</span>`
    : (VERDICT[h.verdict] || VERDICT.nothing)(h);
  W.would = r => (r.would || []).length ? `<ul>${r.would.map(w => `<li><b>${esc(upper(w.says))}</b>${w.target ? `: <span class="mono">${esc(w.target)}</span>` : ""}${w.detail ? `. ${esc(w.detail)}` : ""}${w.why ? ` <span class="hint" style="margin:0">Why: ${esc(w.why)}</span>` : ""}<br>What really happened: ${W.happened(w.happened, r.final)}</li>`).join("")}</ul>` : "";

  // ---- the log
  W.rowHtml = r => {
    const at = `<span class="mono hint" style="margin:0">${esc(when(r.ts))}</span>`;
    if (r.kind === "act") return `<li>${at} <b>Done by ${esc(r.by)}</b>: ${esc(r.says)}${r.target ? ` <span class="mono">${esc(r.target)}</span>` : ""}. ${esc(r.note)}
      <br>${r.suggested ? `<span class="pill ok">the watching Owner said the same${r.looked_later ? ", later" : ""}</span>` : `<span class="pill warn">not suggested by the watching Owner</span>`}</li>`;
    if (r.kind === "limit") return `<li>${at} <span class="pill warn">waits</span> ${esc(upper(r.note))}.</li>`;
    return `<li>${at} <b>${r.by ? `Looked for ${esc(r.by)}` : "Woke"}</b>${STATE[r.state] ? ` <span class="pill ${r.state === "failed" ? "bad" : "info"}">${esc(STATE[r.state])}</span>` : ""}
      <span class="hint" style="margin:0">${[r.model, r.tokens ? num(r.tokens) + " tokens" : "", r.paid ? "paid" : ""].filter(Boolean).map(esc).join(" · ")}</span>
      <ul>${(r.events || []).map(e => `<li>${esc(e.text)}</li>`).join("")}</ul>${r.note ? `<p class="hint">${esc(r.note)}</p>` : ""}
      ${r.say ? `<p>${esc(r.say)}</p>` : ""}${W.would(r)}${(r.read || []).length ? `<p class="hint">Read before it answered: ${esc(r.read.join(", "))}</p>` : ""}</li>`;
  };

  // ---- the card
  W.cardHtml = v => {
    const c = v.card, last = (v.log || []).find(r => r.kind === "wake" && r.state === "done"), s = c.spent, l = c.limits;
    const facts = c.on && s ? [`${num(s.wakes)} of ${num(l.wakes)} wakes in the last hour`, `${num(s.tokens)} of ${num(l.tokens)} tokens in 24 hours`,
      l.paid ? `paid models by themselves: ${num(s.paid)} of ${num(l.paid)} tokens` : "paid models never wake by themselves"] : [];
    const off = c.running || !c.on ? "disabled" : "";
    return `<section class="ow" aria-labelledby="ow-h"><div class="row"><h2 id="ow-h">Watching Owner</h2> <span class="pill ${c.on ? "ok" : ""}">${c.on ? "on" : "off"}</span><span class="grow"></span>
        ${v.admin ? `<button class="act" type="button" data-ow="look" ${off} title="One look now, with the picked model">Look now</button>` : ""}
        ${c.on ? `<button class="act" type="button" data-ow="chat" title="Write to it, and read what it said">Chat</button>` : ""}
        ${window.OwnerJobs && v.jobs ? `<button class="act" type="button" data-ow="jobs" title="Let helpers read every sprint and name the outdated ones">Big jobs</button>` : ""}
        <button class="act" type="button" data-ow="open">${v.admin ? "Log and settings" : "Log"}</button></div>
      <p role="status">${esc(W.standing(c))}</p>${facts.length ? `<p class="hint">${esc(facts.join(" · "))}</p>` : ""}
      ${(c.missing || []).length && c.on ? `<p class="hint">Not reported by this coordinator: ${esc(c.missing.map(k => ({seat: "free seats", merge: "merges"})[k]).join(", "))}.</p>` : ""}
      ${c.on && !c.running && c.last && c.last.state === "failed" ? `<p><span class="pill bad">no answer</span> Its look at ${esc(when(c.last.ts))} got no answer; the log says why.</p>` : ""}
      ${v.compare && window.OwnerCompare ? window.OwnerCompare.html(v.compare, when) : ""}
      ${last ? `<p class="ow-say"><b>${esc(when(last.ts))}</b>${last.say ? ` ${esc(last.say)}` : ""}</p>${W.would(last)}` : ""}
      ${v.acts && window.OwnerActs ? window.OwnerActs.html(v.acts, when, v.cannot) : `<p class="hint">It only says what it would do. It changes nothing.</p>`}
      ${v.orders && window.OwnerActs ? window.OwnerActs.ordersHtml(v.orders, when, v.cannot) : ""}</section>`;
  };

  // ---- the Overview's small cards; `hidden`: the one line for "nothing is watched" was hidden here
  W.smallHtml = (v, hidden) => {
    const chatAt = p => `/ui/automation?project=${encodeURIComponent(p)}&owner=chat#status`;
    const to = p => `/ui/automation${p ? "?project=" + encodeURIComponent(p) : ""}#status`;
    if (!v) return "";
    if (!v.projects.length) return hidden ? "" : v.signed_in
      ? `<p class="hint ow-line">Watching Owner: off for every project. <a href="${to()}">Switch it on under Automation, Status</a> <button class="act" type="button" data-ow-hide>Hide</button></p>`
      : `<p class="hint ow-line">Watching Owner: <a href="${to()}">sign in on Automation</a> to see it here. <button class="act" type="button" data-ow-hide>Hide</button></p>`;
    return `<div class="ow-small">${v.projects.map(c => { const n = c.newest, a = c.asks || [];
      return `<section class="ow" aria-label="Watching Owner: ${esc(c.project)}"><div class="row"><h2>${esc(c.project)}</h2> <span class="hint" style="margin:0">Watching Owner</span><a class="ov-more" href="${esc(to(c.project))}">Open<span class="ow-sr"> the watching Owner of ${esc(c.project)}</span></a> <a class="ov-more" href="${esc(chatAt(c.project))}">Chat<span class="ow-sr"> with the watching Owner of ${esc(c.project)}</span></a></div>
        <p>${esc(W.standing(c))}</p>
        <p class="ow-one" title="${esc(n ? n.text : "")}">${n ? `<b>${esc(when(n.ts))}</b> It would: ${esc(n.text || "do nothing")}` : "It has said nothing yet."}</p>
        ${c.asks === null ? `<p class="hint">What waits for you could not be read.</p>` : a.length ? `<p class="ow-one" title="${esc(a[0].text)}"><span class="pill warn">${a.length >= 20 ? "20 or more" : a.length} for you</span> ${esc([a[0].task, a[0].text].filter(Boolean).join(": "))}</p>` : `<p class="hint">Nothing waits for you.</p>`}</section>`; }).join("")}</div>`;
  };
  W.overview = (el, v) => {
    if (!el || !v) return;                   // not read this time: what is shown stays
    let hidden = false; try { hidden = localStorage.getItem("fr.ovOwner") === "0"; } catch (e) { /* private mode */ }
    const html = W.smallHtml(v, hidden);
    if (el.dataset.html === html) return;
    el.innerHTML = el.dataset.html = html;
    const b = el.querySelector("[data-ow-hide]");
    if (b) b.onclick = () => { try { localStorage.setItem("fr.ovOwner", "0"); } catch (e) { /* private mode */ } el.innerHTML = el.dataset.html = ""; };
  };

  // ---- the drawer
  const field = (id, label, value, min, max, hint, step) => `<label class="ow-f"><span>${esc(label)}</span><input type="number" id="ow-${id}" min="${min}" max="${max}" step="${step || 1}" value="${esc(value)}" required></label><p class="hint">${esc(hint)}</p>`;
  W.pickHtml = routes => routes.map((r, i) => `<div class="ow-pick"><span>${i + 1}. ${esc(r.model)} <span class="hint" style="margin:0">at ${esc(r.backend)}</span></span><button class="ic" type="button" data-ow-up="${i}" aria-label="Move ${esc(r.model)} up" ${i ? "" : "disabled"}>↑</button><button class="ic" type="button" data-ow-rm="${i}" aria-label="Remove ${esc(r.model)}">✕</button></div>`).join("") || `<p class="hint">No model picked. It then only writes down what happens.</p>`;
  // v0.181.434: its chat as a model of the router (owner_model.py), and what Kilo and OpenCode need for it
  W.outsideHtml = (on, o) => `<fieldset><legend>Other programs</legend><label class="sw"><input type="checkbox" id="ow-outside" ${on ? "checked" : ""}><span>Other programs may join its chat</span></label>
        <p class="hint">It is then a model for programs with a key of its own kind: Access, Clients &amp; Keys, Keys for the chat with the Owner. Such a key opens this chat and nothing else, and has a limit of its own for paid models.</p>
        <p class="hint">What Kilo, OpenCode, Cline and Open WebUI ask for themselves (a title, tags, a summary) stays out of the chat. Another program may put such a request into the chat in your name: switch its titles off there, or give them to another model.</p>${!o ? "" : `
        <p class="hint">Model <code>${esc(o.model)}</code>, address <code>${esc(o.address)}</code> (OpenAI-compatible).</p>
        ${o.paste ? `<details><summary>For Kilo and OpenCode</summary><p class="hint">Put this into your own <code>kilo.jsonc</code> or <code>opencode.jsonc</code> (the one in your user folder, under .config), beside what stands there. Foundry writes it nowhere. Set the variable <code>${esc(o.key_env)}</code> of your Windows or Linux account to the key, start the program again and pick the agent.</p><pre class="mono" style="white-space:pre-wrap;overflow-wrap:anywhere">${esc(o.paste)}</pre></details>` : ""}`}</fieldset>`;
  W.settingsHtml = v => {
    const s = v.settings, ch = v.choices;
    return `<form id="ow-form"><fieldset><legend>Switch</legend><label class="sw"><input type="checkbox" id="ow-enabled" ${s.enabled ? "checked" : ""}><span>Watch this project</span></label>
        <p class="hint">Watching costs no tokens. A model is asked only when something happened.</p>
        <label class="sw"><input type="checkbox" id="ow-compare" ${s.compare ? "checked" : ""}><span>Compare what it says with what is really done</span></label>
        <p class="hint">Counts, for each action, how often the same was done afterwards. It only records: no extra look, no other question to the model, and nothing is carried out.</p></fieldset>
      <fieldset><legend>Who answers</legend>
        <label class="ow-f"><span>A persona with a fixed list of models</span><select id="ow-persona"><option value="">(none: use the list below)</option>${(ch.personas || []).map(p => `<option value="${esc(p.name)}" ${p.name === s.persona ? "selected" : ""}>${esc(p.name)} (${esc(p.models.join(", "))})</option>`).join("")}${s.persona && !(ch.personas || []).some(p => p.name === s.persona) ? `<option value="${esc(s.persona)}" selected>${esc(s.persona)} (cannot be used now)</option>` : ""}</select></label>
        <div id="ow-list-box"><p>Or models, asked in this order:</p><div id="ow-picks">${W.pickHtml(s.routes)}</div>
        <div class="row"><select id="ow-add" aria-label="Model to add" class="grow">${(ch.backends || []).filter(b => b.models.length).map(b => `<optgroup label="${esc(b.name)}${b.paid ? " (paid)" : " (local)"}${b.enabled ? "" : ", off"}">${b.models.map(m => `<option value="${esc(JSON.stringify([b.name, m]))}">${esc(m)}</option>`).join("")}</optgroup>`).join("")}</select><button class="act" type="button" data-ow-add>Add</button></div></div>
        <p class="hint">It never answers from a model that is not picked here. When none of them can answer, it waits.</p>${v.jobs ? `<p class="hint">Big jobs are on for this project: these models write their new plans, and read and check where nothing else is picked. ${v.cannot ? `So you cannot change them with this sign-in: ${esc(v.cannot)}.` : "So only a person can change them."}</p>` : ""}</fieldset>
      <fieldset><legend>What wakes it</legend>${Object.entries(v.events).map(([k, t]) => `<label class="sw"><input type="checkbox" data-ow-event="${esc(k)}" ${s.events[k] === false ? "" : "checked"}><span>${esc(upper(t))}</span></label>`).join("")}
        ${field("stopped_minutes", "Minutes a sprint must be stopped first", s.stopped_minutes, 0, 240, "A stop that ends by itself before that wakes nobody.")}
        ${field("idle_minutes", "Minutes a seat must be free first", s.idle_minutes, 0, 240, "Only while something could run on it.")}
        ${field("usage_points", "Percent of a week that counts as a jump", s.usage_points, 0.5, 50, "Counted from its last wake.", 0.5)}</fieldset>
      ${window.OwnerActs ? window.OwnerActs.settingsHtml(v) : ""}
      <fieldset><legend>Limits</legend>
        ${field("wakes_per_hour", "Wakes an hour", s.wakes_per_hour, 1, 30, "\"Look now\" does not count here.")}
        ${field("tokens_per_day", "Tokens in 24 hours", s.tokens_per_day, 5000, 5000000, "All its wakes together, \"Look now\" too.")}
        ${field("paid_tokens_per_day", "Tokens in 24 hours for paid models that wake by themselves", s.paid_tokens_per_day, 0, 5000000, "0 = a paid model never wakes by itself. Claude and ChatGPT count as paid. \"Look now\" may use them.")}
        ${field("beside_local_hours", "Hours between looks of a local model during a local sprint", s.beside_local_hours, 0, 168, "0 = never: a local model looks only while no sprint has a session open on a local model. One such look costs that sprint 4 to 6 minutes, because the server has to read its whole conversation again.")}
        <p class="hint">When a limit is reached it says so once and waits; the events are kept. A usage stop stands above all of this.</p></fieldset>
      <fieldset><legend>Pictures in its chat</legend>
        ${field("pictures", "Pictures in one message", s.pictures, 0, 8, "0 = none. Only a model of its own list that can see gets them. They cost tokens: about 1,000 to 5,000 each.")}
        ${field("picture_mb", "Megabytes of one picture", s.picture_mb, 1, 10, "The page makes large pictures smaller by itself; this is for other programs too. Claude takes none above about 3.7 MB.")}
        ${field("pictures_sent", "Pictures sent at once", s.pictures_sent, 0, 20, "You can ask about a picture again: it goes along with the next questions, and most of it then comes from the model's cache. When there would be more than this, the older half goes in one step. 0 = a picture goes only with its own message.")}
        ${field("pictures_keep_mb", "Megabytes of pictures kept for this project", s.pictures_keep_mb, 0, 100000, "Above it the oldest pictures go; their messages stay and say so. When one picture is larger than all of this, it goes right after its answer. 0 = no cap.")}</fieldset>
      ${W.outsideHtml(s.outside, v.outside)}
      <fieldset><legend>Log</legend>${field("keep_days", "Days the log is kept", s.keep_days, 7, 730, "Older rows are deleted.")}</fieldset>
      <div class="row"><span class="grow"></span><button class="act primary" type="submit">Save</button></div></form>`;
  };
  W.drawerHtml = (v, project) => `<button class="ic x" type="button" data-ow="close" aria-label="Close">✕</button><h3 id="drawer-h">Watching Owner: ${esc(project)}</h3>
    <p class="hint">${v.acts ? "It looks at this project and says what it would do. What is switched on below it asks you first, and does after your yes. What you set to \"By itself\" it does without asking." : "It looks at this project and says what it would do. It changes nothing: no start, no pause, no note, no approval."}</p>
    ${v.acts && window.OwnerActs ? window.OwnerActs.logHtml(v.acts, when, v.admin, v.cannot) : ""}
    ${v.orders && window.OwnerActs ? `${window.OwnerActs.ordersHtml(v.orders, when, v.cannot, true)}${v.orders.on ? `<details id="ow-order"><summary><b>Give a standing order</b></summary><div class="oa" data-ow-order></div></details>` : ""}` : ""}
    ${v.settings ? `<details ${v.card.on ? "" : "open"}><summary><b>Settings</b></summary>${W.settingsHtml(v)}</details>` : ""}
    ${v.settings && window.OwnerJobs && !v.jobs ? `<p class="hint">Big jobs are off: helpers read every sprint and name the outdated ones. <button class="act" type="button" data-ow="jobs">Big jobs</button></p>` : ""}
    ${v.compare && window.OwnerCompare ? window.OwnerCompare.casesHtml(v.compare, when) : ""}
    <h4 style="margin:14px 0 4px">Log</h4>
    <p class="hint">What it said, and what was really done within an hour before and after. "Done by" is a person or a session that acted from the page, the chat or the command line. What somebody did on the command line without moving a sprint is not visible to the router.</p>
    <ul class="ow-list" id="ow-log">${(v.log || []).map(W.rowHtml).join("") || `<li class="hint">Nothing yet.</li>`}</ul>
    ${(v.log || []).length >= 40 ? `<button class="act" type="button" data-ow="older">Older</button>` : ""}`;
  // ---- the chat: one conversation for each project, the same on every screen
  const FAILED = {failed: "no answer", cut_off: "cut off", gave_way: "gave way"};
  const NOT_SHOWN = `<p class="hint">Not shown here: it can name figures of the subscriptions.</p>`;
  W.advice = r => (r.would || []).length ? `<ul>${r.would.map(w => `<li>${r.role === "wake" ? "It would: " : ""}<b>${esc(w.says)}</b>${w.target ? `: <span class="mono">${esc(w.target)}</span>` : ""}${w.detail ? `. ${esc(w.detail)}` : ""}${w.why ? ` <span class="hint" style="margin:0">Why: ${esc(w.why)}</span>` : ""}</li>`).join("")}</ul>` : "";
  W.picsHtml = (r, project) => !r.pics ? "" : (r.pics.length ? `<div class="ow-pics">${r.pics.map((p, i) => { const u = esc(`/control/api/owner-watch/chat/picture?project=${encodeURIComponent(project)}&id=${Number(p.id)}`); return `<a href="${u}" target="_blank" rel="noopener"><img src="${u}" width="${Number(p.w)}" height="${Number(p.h)}" style="width:auto;height:auto" loading="lazy" alt="Picture ${i + 1} of this message"></a>`; }).join("")}</div>` : "")
    + (r.pics_gone > 0 ? `<p class="hint">${r.pics_gone === 1 ? "A picture of this message is" : num(r.pics_gone) + " pictures of this message are"} not kept any more.</p>` : "");
  W.msgHtml = (r, again, project) => {
    const at = `<span class="mono hint" style="margin:0">${esc(when(r.ts))}</span>`;
    const meta = [r.model, r.tokens ? num(r.tokens) + " tokens" : "", r.paid ? "paid" : ""].filter(Boolean).map(esc).join(" · ");
    if (r.role === "person") return `<li class="ow-me">${at} <b>${esc(String(r.by || "Somebody").replace(/^user:/, ""))}</b>${r.text || !r.pics ? `<p class="ow-text">${esc(r.text)}</p>` : ""}${W.picsHtml(r, project)}
      ${r.text || !r.pics ? `<button class="act" type="button" data-ow-keep="${esc(r.id)}" title="Put this text in the memory field below">Remember</button>` : ""}${again === r.id ? ` <button class="act" type="button" data-ow-again="${esc(r.id)}">Ask again</button>` : ""}</li>`;
    if (r.state === "running") return `<li>${at} <b>The Owner</b> <span class="pill info">it is answering</span>${r.note ? `<p class="hint">${esc(r.note)}</p>` : ""}</li>`;
    const who = r.role === "owner" ? "The Owner" : "The Owner looked";
    return `<li>${at} <b>${who}</b>${FAILED[r.state] ? ` <span class="pill ${r.state === "failed" ? "bad" : "info"}">${esc(FAILED[r.state])}</span>` : ""}
      ${r.hidden ? NOT_SHOWN : r.text ? `<p class="ow-text">${esc(r.text)}</p>` : ""}${W.advice(r)}${r.note ? `<p class="hint">${esc(upper(r.note))}.</p>` : ""}${meta ? `<p class="hint">${meta}</p>` : ""}</li>`;
  };
  W.memoryHtml = v => (v.memory || []).map(m => `<li>${m.on ? "" : `<span class="pill">off</span> `}${esc(m.text)}
      <div class="row">${m.on ? `<button class="act" type="button" data-ow-edit="${esc(m.id)}">Change</button>` : ""}<button class="act" type="button" data-ow-turn="${esc(m.id)}">${m.on ? "Switch off" : "Switch on"}</button></div></li>`).join("") || `<li class="hint">Nothing is remembered yet.</li>`;
  W.chatHtml = (v, project) => `<button class="ic x" type="button" data-ow="close" aria-label="Close">✕</button><h3 id="drawer-h">Chat with the Owner: ${esc(project)}</h3><div id="ow-chat">
    <p class="hint">It reads this project and answers. It changes nothing, also when you ask for it. Everybody who may see this project sees what you write.</p>
    <button class="act" type="button" data-ow-older hidden>Older</button>
    <ul class="ow-list" id="ow-msgs" role="log" aria-label="Messages" tabindex="0"></ul>
    <form id="ow-write"><label class="ow-f"><span>Your message</span><textarea id="ow-text" maxlength="${esc(v.limits.text)}" required></textarea></label>
      <div class="ow-pics" id="ow-new"></div><input type="file" id="ow-file" accept="image/*" multiple hidden>
      <div class="row"><span class="hint" style="margin:0" id="ow-used"></span><span class="grow"></span><button class="act" type="button" data-ow-add-pic ${v.limits.pictures ? "" : "hidden"} title="You can also paste a picture, or drop it here">Add a picture</button><button class="act primary" type="submit">Send</button></div></form>
    <details id="ow-mem"><summary><b>Memory</b></summary><p class="hint">What it should always know about this project. Only people write here. It goes along with every answer and every wake. At most ${esc(v.limits.entries)} entries of ${esc(v.limits.entry)} characters.</p>
      <ul class="ow-list" id="ow-entries" tabindex="-1"></ul>
      <form id="ow-keep"><label class="ow-f"><span id="ow-keep-h">Remember</span><textarea id="ow-entry" maxlength="${esc(v.limits.entry)}" required></textarea></label>
        <div class="row"><span class="grow"></span><button class="act" type="button" data-ow-stop hidden>Cancel</button><button class="act primary" type="submit">Save</button></div></form></details></div>`;

  // what was typed and not sent yet, for each project: it is there again when the chat is opened again
  const drafts = {};
  // new content in a list while somebody is in it with the keyboard: the same button has the focus again
  const keepFocus = (box, change) => {
    const a = document.activeElement, at = a && a !== box && box.contains(a) && [...a.attributes].find(x => x.name.startsWith("data-ow-"));
    change();
    if (at && !box.contains(a)) (box.querySelector(`[${at.name}="${at.value}"]`) || box.querySelector(`[data-ow-turn="${at.value}"]`) || box).focus({preventScroll: true});
  };
  // A picture as it is sent: drawn anew, so nothing else of the file goes along (no place, no camera, no name), and
  // no larger than a model looks at
  const redraw = async (file, most) => {
    const b = await createImageBitmap(file), k = Math.min(1, 1568 / Math.max(b.width, b.height)), c = document.createElement("canvas");
    c.width = Math.max(1, Math.round(b.width * k)); c.height = Math.max(1, Math.round(b.height * k));
    const g = c.getContext("2d"); g.fillStyle = "#fff"; g.fillRect(0, 0, c.width, c.height); g.drawImage(b, 0, 0, c.width, c.height);
    const png = file.type === "image/png" ? c.toDataURL("image/png") : "", fits = u => u.length * 3 / 4 < Math.min(most, 1.5) * 1048576;
    return png && fits(png) ? png : [.9, .7, .5].map(q => c.toDataURL("image/jpeg", q)).find((u, i) => fits(u) || i === 2);
  };
  W.chat = async (project, ctx) => {
    const fail = e => ctx.toast(e.message, true), q = "?project=" + encodeURIComponent(project);
    let v; try { v = await ctx.api(CHAT + q); } catch (e) { return fail(e); }
    if (!v.on) return ctx.toast("The watching Owner is switched off for this project.", true);
    const d = ctx.drawer; ctx.opened();
    d.innerHTML = W.chatHtml(v, project); d.hidden = false;
    const root = d.querySelector("#ow-chat"), $ = s => d.querySelector(s), live = () => document.contains(root) && !d.hidden;
    const mine = drafts[project] = drafts[project] || {text: "", entry: null, keep: "", pics: []};
    let older = [], drawn = [], listed = "", tick = 0, entry = null, more = v.more, newest = v.msgs, lost = false;
    $('[data-ow="close"]').onclick = ctx.close;
    const text = m => [...older, ...newest].find(r => String(r.id) === m);
    const send = async (path, method, body) => { const next = await ctx.api(CHAT + path, {method, body: {project, ...body}}); if (live()) draw(next); };
    const field = (id, value) => {                       // the memory field: a new entry, or one that is changed
      entry = mine.entry = id; $("#ow-entry").value = mine.keep = value; $("#ow-keep-h").textContent = id === null ? "Remember" : "Change this entry";
      $("[data-ow-stop]").hidden = id === null; if (value) { $("#ow-mem").open = true; $("#ow-entry").focus(); }
    };
    const take = (id, value) => {                        // only when nothing that was typed there is lost
      const now = $("#ow-entry").value, was = entry === null ? "" : ((v.memory || []).find(m => m.id === entry) || {}).text;
      if (now.trim() && now !== was) { $("#ow-mem").open = true; $("#ow-entry").focus(); return ctx.toast("Save or cancel what stands in the memory field first.", true); }
      field(id, value);
    };
    const draw = next => {
      v = next; clearTimeout(tick); if (!live()) return;
      if (!v.on) { ctx.toast("The watching Owner was switched off.", true); return ctx.close(); }
      // rows that left the newest page stay on the screen, in their place
      if (newest.length && v.msgs.length) older.push(...newest.filter(r => r.id < v.msgs[0].id));
      newest = v.msgs;
      const box = $("#ow-msgs"), rows = [...older, ...newest].map(r => W.msgHtml(r, v.again, project));
      if (!rows.length) rows.push(`<li class="hint">Nothing was said yet.</li>`);
      if (rows.join("") !== drawn.join("")) {
        const end = !drawn.length || box.scrollHeight - box.scrollTop - box.clientHeight < 60;
        keepFocus(box, () => {                           // only the rows that changed: a screen reader says what is new
          if (!drawn.length) box.innerHTML = rows.join("");
          else {
            rows.forEach((h, i) => { if (i >= drawn.length) box.insertAdjacentHTML("beforeend", h); else if (h !== drawn[i]) box.children[i].outerHTML = h; });
            for (let i = drawn.length; i > rows.length; i--) box.children[i - 1].remove();
          }
        });
        drawn = rows; if (end) box.scrollTop = box.scrollHeight;
      }
      const entries = W.memoryHtml(v);
      if (entries !== listed) keepFocus($("#ow-entries"), () => { $("#ow-entries").innerHTML = listed = entries; });
      $('#ow-write button[type="submit"]').disabled = v.running;
      $("#ow-used").textContent = v.tokens_day === undefined ? "" : `${num(v.tokens_day)} tokens for answers in 24 hours`;
      $("[data-ow-older]").hidden = !more;
      tick = setTimeout(again, v.running ? 2000 : 20000);
    };
    const again = async () => {
      if (!live()) return;
      if (!document.hidden) { try { const next = await ctx.api(CHAT + q); lost = false; return draw(next); } catch (e) { if (!lost) fail(e); lost = true; } }
      clearTimeout(tick); tick = setTimeout(again, 20000);
    };
    $("#ow-msgs").onclick = async ev => {
      const keep = ev.target.closest("[data-ow-keep]"), ask = ev.target.closest("[data-ow-again]");
      if (keep) take(null, text(keep.getAttribute("data-ow-keep")).text.slice(0, v.limits.entry));
      if (ask) { ask.disabled = true; try { await send("/again", "POST", {id: Number(ask.getAttribute("data-ow-again"))}); } catch (e) { fail(e); ask.disabled = false; } }
    };
    $("#ow-entries").onclick = async ev => {
      const b = ev.target.closest("[data-ow-edit], [data-ow-turn]"); if (!b) return;
      const turn = b.getAttribute("data-ow-turn"), m = v.memory.find(x => String(x.id) === (turn || b.getAttribute("data-ow-edit")));
      if (!turn) return take(m.id, m.text);
      try { await send("/memory", "PUT", {id: m.id, on: !m.on}); } catch (e) { fail(e); }
    };
    $("#ow-text").oninput = () => { mine.text = $("#ow-text").value; };
    $("#ow-entry").oninput = () => { mine.keep = $("#ow-entry").value; };
    $("[data-ow-older]").onclick = async () => {
      const first = older[0] || newest[0]; if (!first) return;
      try { const p = await ctx.api(CHAT + q + "&before=" + first.id); if (!live()) return; older = [...(p.msgs || []), ...older]; more = !!p.more; draw(v); $("#ow-msgs").scrollTop = 0; } catch (e) { fail(e); }
    };
    const showPics = () => {
      $("#ow-text").required = !mine.pics.length;
      $("#ow-new").innerHTML = mine.pics.map((u, i) => `<span><img src="${esc(u)}" alt="Picture ${i + 1} to send"><button class="ic" type="button" data-ow-drop="${i}" aria-label="Remove picture ${i + 1}">✕</button></span>`).join("");
    };
    const add = async files => {
      for (const f of [...files].filter(x => x.type.startsWith("image/"))) {
        if (mine.pics.length >= v.limits.pictures) { ctx.toast(v.limits.pictures ? `A message takes at most ${many(v.limits.pictures, "picture", "pictures")}.` : "This chat takes no pictures.", true); break; }
        try { const u = await redraw(f, v.limits.picture_mb); if (mine.pics.length < v.limits.pictures) mine.pics.push(u); } catch (e) { ctx.toast("This browser cannot read that picture.", true); }
      }
      if (live()) showPics();
    };
    const files = t => [...((t && t.files) || [])].filter(f => f.type.startsWith("image/"));
    $("[data-ow-add-pic]").onclick = () => $("#ow-file").click();
    $("#ow-file").onchange = () => { const f = [...$("#ow-file").files]; $("#ow-file").value = ""; add(f); };
    $("#ow-new").onclick = ev => { const b = ev.target.closest("[data-ow-drop]"); if (b) { mine.pics.splice(Number(b.getAttribute("data-ow-drop")), 1); showPics(); $("#ow-text").focus(); } };
    $("#ow-text").onpaste = ev => { const f = files(ev.clipboardData); if (f.length) { ev.preventDefault(); add(f); } };
    const form = $("#ow-write"), over = on => form.classList.toggle("ow-over", on);
    form.ondragover = ev => { if ([...ev.dataTransfer.types].includes("Files")) { ev.preventDefault(); over(true); } };
    form.ondragleave = () => over(false);
    form.ondrop = ev => { over(false); if ([...ev.dataTransfer.types].includes("Files")) { ev.preventDefault(); add(files(ev.dataTransfer)); } };
    $("#ow-write").onsubmit = async ev => {
      ev.preventDefault(); const b = $('#ow-write button[type="submit"]'), t = $("#ow-text"), sent = t.value, pics = [...mine.pics]; b.disabled = true;
      // (what was typed or added while it was sent stays)
      try { await send("", "POST", {text: sent, ...(pics.length ? {pictures: pics} : {})}); if (mine.text === sent) mine.text = ""; if (t.value === sent) t.value = ""; mine.pics = mine.pics.filter(p => !pics.includes(p)); if (live()) showPics(); } catch (e) { fail(e); b.disabled = false; }
    };
    $("[data-ow-stop]").onclick = () => field(null, "");
    $("#ow-keep").onsubmit = async ev => {
      ev.preventDefault(); const b = $('#ow-keep button[type="submit"]'), t = $("#ow-entry").value; b.disabled = true;
      try { await send("/memory", entry === null ? "POST" : "PUT", entry === null ? {text: t} : {id: entry, text: t}); if (mine.keep === t) mine.keep = "", mine.entry = null; if ($("#ow-entry").value === t) field(null, ""); ctx.toast("It will remember that."); } catch (e) { fail(e); }
      b.disabled = false;
    };
    $("#ow-text").value = mine.text; showPics();
    if (mine.keep) field(mine.entry, mine.keep);
    draw(v); $("#ow-text").focus();
  };

  // what the form says, as the server takes it
  W.body = (form, routes) => {
    const g = id => form.querySelector("#ow-" + id), out = {enabled: g("enabled").checked, outside: g("outside").checked, persona: g("persona").value};
    out.routes = out.persona ? [] : routes;
    out.events = Object.fromEntries([...form.querySelectorAll("[data-ow-event]")].map(b => [b.getAttribute("data-ow-event"), b.checked]));
    for (const k of ["stopped_minutes", "idle_minutes", "usage_points", "wakes_per_hour", "tokens_per_day", "paid_tokens_per_day", "beside_local_hours", "keep_days", "pictures", "picture_mb", "pictures_sent", "pictures_keep_mb"]) out[k] = Number(g(k).value);
    out.compare = g("compare").checked; if (g("orders")) out.orders = g("orders").checked;      // (drawn by owner_acts.js: without it the switch stays as it is)
    const acts = [...form.querySelectorAll("[data-ow-act]")];
    if (acts.length) out.acts = Object.fromEntries(acts.map(b => [b.getAttribute("data-ow-act"), b.value]));
    return out;
  };

  let seq = 0, timer = 0, linked = false;
  const last_ = {};                          // project -> what was shown last: the board draws itself anew all the time
  const URL_ = "owner-watch", CHAT = URL_ + "/chat";
  W.mount = async (el, project, ctx) => {
    clearTimeout(timer);
    if (!el || !project) return;
    const mine = ++seq, live = () => mine === seq && document.contains(el);
    if (ctx.when) when = ctx.when;
    const fail = e => ctx.toast(e.message, true);
    const q = "?project=" + encodeURIComponent(project);
    let v, drawn = "";
    const draw = next => {
      v = last_[project] = next; if (!live()) return;
      const html = W.cardHtml(v);
      if (html !== drawn) {
        const at = document.activeElement && el.contains(document.activeElement) ? document.activeElement.getAttribute("data-ow") : "";
        el.innerHTML = drawn = html;
        if (window.OwnerActs) window.OwnerActs.wire(el, decided);
        for (const b of el.querySelectorAll("[data-ow]")) b.onclick = {look, chat: () => W.chat(project, ctx), jobs: () => window.OwnerJobs.open(project, ctx)}[b.getAttribute("data-ow")] || open;
        if (ctx.back && ctx.drawer && !ctx.drawer.hidden && ctx.drawer.querySelector("#ow-log, #ow-chat")) ctx.back(el.querySelector(ctx.drawer.querySelector("#ow-log") ? '[data-ow="open"]' : '[data-ow="chat"]') || el.querySelector('[data-ow="open"]'));
        if (ctx.back && ctx.drawer && !ctx.drawer.hidden && ctx.drawer.querySelector("#oj")) ctx.back(el.querySelector('[data-ow="jobs"]') || el.querySelector('[data-ow="open"]'));
        const back = at && el.querySelector(`[data-ow="${at}"]`); if (back) back.focus();
      }
      clearTimeout(timer); timer = setTimeout(again, v.card.running ? 5000 : 60000);
    };
    const again = async () => {
      if (!live()) return;
      if (document.hidden) { timer = setTimeout(again, 60000); return; }
      try { draw(await ctx.api(URL_ + q)); } catch (e) { timer = setTimeout(again, 60000); }
    };
    const look = async ev => {
      ev.target.disabled = true;
      try { draw(await ctx.api(URL_ + "/look", {method: "POST", body: {project}})); ctx.toast("It is looking now."); }
      catch (e) { fail(e); ev.target.disabled = false; }
    };
    // yes, no, Undo and Stop acting, on the card and in the drawer
    const decided = async (path, body, said) => {
      try { draw(await ctx.api(URL_ + (path.startsWith("/order") ? "" : "/act") + path, {method: "POST", body: {project, ...body}})); ctx.toast(said); }
      catch (e) { fail(e); again(); }
      if (ctx.drawer && !ctx.drawer.hidden && ctx.drawer.querySelector("#ow-log")) open();
    };
    const open = async () => {
      try { draw(await ctx.api(URL_ + q)); } catch (e) { return fail(e); }
      const d = ctx.drawer; ctx.opened();
      d.innerHTML = W.drawerHtml(v, project); d.hidden = false;
      d.querySelector('[data-ow="close"]').onclick = ctx.close; d.querySelector('[data-ow="close"]').focus();
      if (window.OwnerActs) {
        window.OwnerActs.wire(d, decided);
        window.OwnerActs.wireOrder(d.querySelector("[data-ow-order]"), project, v.orders, v.admin, v.cannot,
          (path, body) => ctx.api(URL_ + path, {method: "POST", body: {project, ...body}}), next => { draw(next); ctx.toast("The order stands."); if (!d.hidden) open(); }, fail);
      }
      let last = (v.log || []).length ? v.log[v.log.length - 1].ts : 0;
      const older = d.querySelector('[data-ow="older"]');
      if (older) older.onclick = async () => {
        try {
          const more = (await ctx.api(URL_ + "/log" + q + "&before=" + last)).log;
          d.querySelector("#ow-log").insertAdjacentHTML("beforeend", more.map(W.rowHtml).join(""));
          if (more.length) last = more[more.length - 1].ts;
          older.hidden = more.length < 40;
        } catch (e) { fail(e); }
      };
      const jobs = d.querySelector('[data-ow="jobs"]'); if (jobs) jobs.onclick = () => window.OwnerJobs.open(project, ctx);
      const form = d.querySelector("#ow-form"); if (!form) return;
      const routes = v.settings.routes.map(r => ({backend: r.backend, model: r.model}));
      const picks = () => {
        const box = form.querySelector("#ow-picks"); box.innerHTML = W.pickHtml(routes);
        for (const b of box.querySelectorAll("[data-ow-rm]")) b.onclick = () => { routes.splice(+b.getAttribute("data-ow-rm"), 1); picks(); };
        for (const b of box.querySelectorAll("[data-ow-up]")) b.onclick = () => { const i = +b.getAttribute("data-ow-up"); routes.splice(i - 1, 0, routes.splice(i, 1)[0]); picks(); };
        form.querySelector("#ow-list-box").hidden = !!form.querySelector("#ow-persona").value;
      };
      form.querySelector("#ow-persona").onchange = picks; picks();
      form.querySelector("[data-ow-add]").onclick = () => {
        const x = form.querySelector("#ow-add").value; if (!x) return;
        const [backend, model] = JSON.parse(x);
        if (routes.some(r => r.backend === backend && r.model === model)) return ctx.toast("That model is on the list already.");
        if (routes.length >= 6) return ctx.toast("At most six models.", true);
        routes.push({backend, model}); picks();
      };
      form.onsubmit = async ev => {
        ev.preventDefault();
        const b = form.querySelector('button[type="submit"]'); b.disabled = true;
        try { draw(await ctx.api(URL_ + "/settings", {method: "PUT", body: {project, ...W.body(form, routes)}})); ctx.toast("Watching Owner saved"); if (!d.hidden) open(); }
        catch (e) { fail(e); b.disabled = false; }
      };
    };
    if (last_[project]) draw(last_[project]);
    try {
      draw(await ctx.api(URL_ + q));
      if (!linked && live() && v.card.on && new URLSearchParams(location.search).get("owner") === "chat") { linked = true; W.chat(project, ctx); }   // the Overview's link
    } catch (e) { delete last_[project]; clearTimeout(timer); if (live()) el.innerHTML = e.status === 404 ? "" : `<p class="hint">The watching Owner cannot be read: ${esc(e.message)}</p>`; }
  };
})();
