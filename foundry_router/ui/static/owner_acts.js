/* What the watching Owner may do (owner_acts.py, owner_orders.py, docs/OWNER_WATCH.md): its questions, the standing
   orders and "Stop acting" on its card, what it did with Undo in its drawer, and the switches. Used by owner_watch.js;
   the server decides everything and says every sentence about a sprint. */
(function () {
  "use strict";
  const A = window.OwnerActs = {};
  const esc = s => String(s == null ? "" : s).replace(/[&<>"']/g,
    c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const css = `
  .oa { margin:12px 0; overflow-wrap:anywhere; } .oa h3, .oa h4 { margin:0 0 4px; } .oa p { margin:4px 0; }
  .oa ul { margin:4px 0; padding:0; list-style:none; } .oa li { padding:8px 0; border-top:1px solid var(--line); }
  .oa .row { flex-wrap:wrap; } .oa .oa-note { white-space:pre-wrap; padding-left:10px; border-left:3px solid var(--line-2); }
  .oa ol { margin:4px 0; padding-left:20px; } .oa .oa-step { padding:8px 0; border-top:1px solid var(--line); } .oa textarea { width:100%; box-sizing:border-box; min-height:64px; }
  @media (max-width:600px) { .oa .act { min-height:44px; } }`;
  if (typeof document !== "undefined" && document.head) { const s = document.createElement("style"); s.textContent = css; document.head.append(s); }

  const WORDS = {
    resume: ["Let a sprint go on", "Only one that the Owner itself had paused. Never one that you paused or held."],
    unblock: ["Try a stopped sprint again", "Only when it is blocked or failed. Not when it waits for more time, a review or an answer."],
    reorder: ["Move a sprint in the queue", "Only sprints that wait and have not begun, and never before one they need."],
    note: ["Give a sprint a note", "The sprint's next session reads it, marked as the Owner's. You see the words before you say yes."],
    pause: ["Pause a sprint", "For 4 hours, then it goes on by itself. Never in the middle of a check or a review."],
    start: ["Start a sprint on a free slot", "Only one that is ready and never ran, by the rules the coordinator fills its slots with."],
    move: ["Move a track to another slot", "Only to a free slot, and only while no session works on the track."]};
  const WAY = {off: "Off", ask: "Ask me", alone: "By itself"};
  const STATE = {left: ["", "not asked"], gone: ["", "no longer asked"], no: ["", "you said no"], sent: ["info", "on its way"], done: ["ok", "done"], refused: ["warn", "not done"], lost: ["warn", "not done"], undone: ["", "taken back"], kept: ["", "stays paused"]};
  const ORDER = {waits: ["info", "waits"], runs: ["ok", "runs"], stuck: ["warn", "stopped, it asks you"], over: ["", "over"]};
  const who = s => String(s || "").replace(/^user:/, "") || "somebody";

  const about = x => `${x.why ? `<p class="hint">The Owner says: ${esc(x.why)}</p>` : ""}${x.text ? `<p class="hint">The note, in the Owner's words:</p><p class="oa-note">${esc(x.text)}</p>` : ""}${(x.passes || []).length ? `<p class="hint">It passes ${esc(x.passes.join(", "))}.</p>` : ""}`;
  // one question, with Yes and No
  A.askHtml = (x, when, cannot) => `<li><b>${esc(x.says)}</b> <span class="hint" style="margin:0">${esc(when(x.ts))}${x.model ? ` · ${esc(x.model)}` : ""}</span>${about(x)}
    ${cannot ? "" : `<div class="row">${x.yes ? `<button class="act primary" type="button" data-oa-yes="${esc(x.id)}" aria-label="Yes: ${esc(x.says)}">Yes</button>` : `<span class="hint" style="margin:0">Only an admin can say yes to a note.</span>`}<button class="act" type="button" data-oa-no="${esc(x.id)}" aria-label="No: ${esc(x.says)}">No</button></div>`}</li>`;
  const cannotHtml = why => why ? `<p class="hint">You cannot answer with this sign-in: ${esc(why)}.</p>` : "";
  const stopBtn = v => v.stopped.ts || !v.on.length ? "" : `<button class="act" type="button" data-oa-stop="1">Stop acting</button>`;
  const stoppedHtml = (v, when) => v.stopped.ts ? `<p><span class="pill warn">stopped</span> ${esc(who(v.stopped.by))} pressed Stop acting${v.stopped.all ? " for every project" : ""}, ${esc(when(v.stopped.ts))}. It asks nothing and does nothing until an admin lets it act again.</p>` : "";

  // the card's part
  A.html = (v, when, cannot) => `<section class="oa" aria-labelledby="oa-h"><div class="row"><h3 id="oa-h">It asks</h3><span class="grow"></span>${stopBtn(v)}</div>
    ${stoppedHtml(v, when)}${v.asks.length ? `<ul>${v.asks.map(x => A.askHtml(x, when, cannot)).join("")}</ul>${cannotHtml(cannot)}` : v.stopped.ts ? "" : `<p class="hint">${v.on.length ? "It asks nothing now." : "It may do nothing at present: everything is off."}</p>`}
    ${v.problem && v.on.length ? `<p class="hint">It cannot ask or act now: ${esc(v.problem)}.</p>` : ""}
    <p class="hint">${A.alone(v) ? "It does what you said yes to, and by itself what you allowed." : "It does only what you said yes to."}</p></section>`;
  A.alone = v => Object.values(v.modes || {}).some(m => m.mode === "alone");

  // the drawer's part: what it did
  A.doneHtml = (x, when, cannot) => {
    const [cls, word] = STATE[x.status] || ["", x.status];
    return `<li><span class="mono hint" style="margin:0">${esc(when(x.done_ts || x.ts))}</span> <b>${esc(x.says)}</b> <span class="pill ${cls}">${esc(x.status === "no" ? `${who(x.by)} said no` : word)}</span>
      ${x.alone ? `<span class="pill info">by itself</span>` : ""}${x.order ? `<span class="pill">standing order</span>` : ""} ${x.by && x.status !== "no" ? `<span class="hint" style="margin:0">yes: ${esc(who(x.by))}</span>` : ""}${x.said ? `<p>${esc(x.said)}.</p>` : ""}${x.became ? `<p class="hint">${esc(x.became)}</p>` : ""}${about(x)}
      ${x.undo ? `<p class="hint">Undo by ${esc(who(x.undo.by))}, ${esc(when(x.undo.ts))}: ${esc(x.undo.said)}</p>` : ""}
      ${x.can_undo && !cannot ? `<div class="row"><button class="act" type="button" data-oa-undo="${esc(x.id)}" aria-label="${esc(x.can_undo.name)}: ${esc(x.target)}">${esc(x.can_undo.name)}</button><span class="hint" style="margin:0">${esc(x.can_undo.hint)}</span>${x.can_keep ? `<button class="act" type="button" data-oa-keep="${esc(x.id)}" aria-label="Keep it paused: ${esc(x.target)}">Keep it paused</button><span class="hint" style="margin:0">Then only a person lets it go on.</span>` : ""}</div>` : ""}</li>`;
  };
  A.logHtml = (v, when, admin, cannot) => `<section class="oa" aria-labelledby="oa-done"><h4 id="oa-done">What it did</h4>${stoppedHtml(v, when)}
    <ul>${v.done.map(x => A.doneHtml(x, when, cannot)).join("") || `<li class="hint">Nothing yet.</li>`}</ul>
    ${v.stopped.ts || v.done.some(x => x.can_undo) ? cannotHtml(cannot) : ""}${v.asks.length ? `<p class="hint">Its open questions stand on the card.</p>` : ""}
    <div class="row">${stopBtn(v)}${admin && !v.stopped.ts ? `<button class="act" type="button" data-oa-stop="all">Stop acting in every project</button>` : ""}${admin && v.stopped.ts && !cannot ? `<button class="act" type="button" data-oa-start="${v.stopped.all ? "all" : "1"}">Let it act again</button>` : ""}</div></section>`;

  // the switches; beside each, how often the same was done when it only said it
  A.settingsHtml = v => {
    const acts = v.settings.acts || {}, compare = v.compare, cannot = v.cannot, ready = (v.acts || {}).ready || {}, modes = (v.acts || {}).modes || {};
    const m = compare && (compare.models || []).find(x => x.picked);
    const figure = k => { const a = m && m.acts.find(x => x.act === k); return !a || !a.count ? "Not compared yet." : `So far ${Number(a.same)} of ${Number(a.count)} times the same was done by people.`; };
    return `<fieldset><legend>What it may do</legend>
      <p class="hint">Off as delivered. Nothing here can publish, push, delete, change prices, keys, sign-in, security or settings, lift a usage stop, or approve work. There is no switch for that.</p>
      ${cannot ? `<p class="hint">With this sign-in you can switch these off, not on: ${esc(cannot)}.</p>` : ""}
      <p class="hint">"By itself" can be picked after two weeks on "Ask me" with enough good cases, for the model that had them. When one does not hold, it asks again.</p>
      ${Object.entries(WORDS).map(([k, [name, hint]]) => {
        const now = acts[k] || "off", can = w => w === now || w === "off" || !cannot && (w === "ask" || (ready[k] || {}).ok);
        return `<label class="ow-f"><span>${esc(name)}</span><select data-ow-act="${esc(k)}">${Object.keys(WAY).filter(w => w !== "alone" || k !== "unblock").map(w => `<option value="${w}" ${w === now ? "selected" : can(w) ? "" : "disabled"}>${WAY[w]}</option>`).join("")}</select></label>
        <p class="hint">${esc(hint)} ${k === "note" ? "" : esc(figure(k))}${k === "unblock" ? " It always asks." : ready[k] ? ` ${esc(ready[k].text)}` : ""}${(modes[k] || {}).why && now === "ask" ? ` It asks again since ${esc(new Date(modes[k].since * 1000).toLocaleDateString())}: ${esc(modes[k].why)}` : ""}</p>`; }).join("")}
      <label class="sw"><input type="checkbox" id="ow-orders" ${v.settings.orders ? "checked" : cannot ? "disabled" : ""}><span>Standing orders</span></label>
      <p class="hint">"When this happens, do that", once, written by you and made only of what is switched on above. You see it first in plain words. No model decides anything while it runs.</p></fieldset>`;
  };

  // ---- standing orders
  A.orderHtml = (o, when, cannot) => {
    const [cls, word] = ORDER[o.status] || ["", o.status], b = (what, name) => `<button class="act" type="button" data-oa-order="${what}:${esc(o.id)}" aria-label="${name}: ${esc(o.says[0])}">${name}</button>`;
    return `<li><b>${esc(o.says[0])}</b> <span class="pill ${cls}">${esc(word)}</span><ul>${o.says.slice(1, -1).map(s => `<li>${esc(s)}</li>`).join("")}</ul>
      ${o.why ? `<p>${esc(o.why)}.</p>` : ""}${o.acts.some(a => a.st) ? `<p class="hint">${o.acts.filter(a => a.st).map(a => `${esc(a.target)}: ${a.st === "done" ? "done" : a.st === "out" ? "left out" : "on its way"}${a.said ? ` (${esc(a.said)})` : ""}`).join(" · ")}</p>` : ""}
      <p class="hint">From ${esc(who(o.by))}, ${esc(when(o.ts))}. ${o.status === "over" ? `Over since ${esc(when(o.end))}.` : `It ends ${esc(when(o.until))} at the latest.`}</p>
      ${o.status === "over" ? "" : `<div class="row">${o.status === "stuck" && !cannot ? b("again", "Try again") + (o.can_leave_out ? b("out", "Leave this step out") : "") : ""}${b("end", "End the order")}</div>`}</li>`;
  };
  // the card shows the open ones, the drawer all of them
  A.ordersHtml = (v, when, cannot, all) => {
    const rows = v.orders.filter(o => all || o.status !== "over");
    return !rows.length && !all ? "" : `<section class="oa" aria-labelledby="oa-orders${all ? "-all" : ""}"><h4 id="oa-orders${all ? "-all" : ""}">Standing orders</h4>
      <ul>${rows.map(o => A.orderHtml(o, when, cannot)).join("") || `<li class="hint">None yet.</li>`}</ul>${rows.some(o => o.status === "stuck") ? cannotHtml(cannot) : ""}</section>`;
  };
  A.fresh = () => ({text: "", kind: "done", sprint: "", at: "", days: 7, steps: [{}], shown: null});
  const local = ts => { const d = new Date(ts * 1000); return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16); };
  // a checked form of the server's, as the fields show it
  A.filled = (got, text) => ({text, kind: got.form.when.kind, sprint: got.form.when.sprint || "", at: got.form.when.at ? local(got.form.when.at) : "", days: got.form.days,
    steps: got.form.steps.map(s => ({...s, sprints: s.sprints.join(", ")})), shown: got});
  // the fields, as the server takes them: of each step only what belongs to it
  A.formOf = f => ({when: f.kind === "time" ? {kind: "time", at: Math.round(new Date(f.at).getTime() / 1000) || 0} : {kind: f.kind, sprint: f.sprint.trim()}, days: Number(f.days),
    steps: f.steps.map(s => { const o = {do: s.do || ""}, n = Number(s.next || 0);
      if (s.do === "start" && n) o.next = n; else if (s.do === "pause" && s.running) o.running = true; else o.sprints = String(s.sprints || "").split(/[\s,;]+/).filter(Boolean);
      if (s.do === "reorder") o.before = (s.before || "").trim();
      if (s.do === "start" && (s.slot || "").trim() || s.do === "move") o.slot = (s.slot || "").trim();
      if (s.do === "note") o.text = s.text || "";
      return o; })});
  A.orderForm = (v, f, admin, cannot) => {
    const inp = (i, k, label, value, more) => `<label class="ow-f"><span>${label}</span><input data-of="${i}:${k}" value="${esc(value)}" ${more || ""}></label>`;
    const opt = (pairs, now) => pairs.map(([k, t]) => `<option value="${esc(k)}" ${k === now ? "selected" : ""}>${esc(t)}</option>`).join("");
    if (!v.may.length) return `<p class="hint">Switch on first what it may do, under Settings. An order is made only of that.</p>`;
    return `${admin ? `<label class="ow-f"><span>In your own words</span><textarea data-of="text" maxlength="1500">${esc(f.text)}</textarea></label>
      <div class="row"><button class="act" type="button" data-of-read>Fill in the form from my words</button><span class="hint" style="margin:0">One call of the picked model. Nothing begins.</span></div>` : ""}
      <label class="ow-f"><span>When</span><select data-of="kind">${opt([["done", "a sprint is done and merged"], ["stopped", "a sprint has stopped"], ["time", "a time has come"]], f.kind)}</select></label>
      ${f.kind === "time" ? `<label class="ow-f"><span>Day and time</span><input type="datetime-local" data-of="at" value="${esc(f.at)}"></label>` : `<label class="ow-f"><span>Which sprint</span><input data-of="sprint" value="${esc(f.sprint)}"></label>`}
      ${f.steps.map((s, i) => `<div class="oa-step"><label class="ow-f"><span>Step ${i + 1}</span><select data-of="${i}:do"><option value="">(pick one)</option>${opt(v.may.map(m => [m.act, m.name]), s.do)}</select></label>
        ${s.do === "pause" ? `<label class="sw"><input type="checkbox" data-of="${i}:running" ${s.running ? "checked" : ""}><span>What runs now, instead of names</span></label>` : ""}
        ${s.do === "start" ? inp(i, "next", "The next ones in the queue: how many (empty = the ones named below)", s.next || "", `type="number" min="0" max="5"`) : ""}
        ${s.do && !(s.do === "pause" && s.running) && !(s.do === "start" && Number(s.next)) ? inp(i, "sprints", s.do === "reorder" || s.do === "move" ? "Sprint" : "Sprints, up to 5", s.sprints || "") : ""}
        ${s.do === "reorder" ? inp(i, "before", "Before this sprint", s.before || "") : ""}${s.do === "start" || s.do === "move" ? inp(i, "slot", s.do === "move" ? "To this slot" : "On this slot (empty = a free one)", s.slot || "") : ""}
        ${s.do === "note" ? `<label class="ow-f"><span>The note</span><textarea data-of="${i}:text" maxlength="400">${esc(s.text || "")}</textarea></label>` : ""}
        ${f.steps.length > 1 ? `<button class="act" type="button" data-of-rm="${i}">Remove step ${i + 1}</button>` : ""}</div>`).join("")}
      <div class="row">${f.steps.length < 6 ? `<button class="act" type="button" data-of-add>Add a step</button>` : ""}</div>
      <label class="ow-f"><span>It ends after this many days at the latest</span><input type="number" min="1" max="14" data-of="days" value="${esc(f.days)}"></label>
      <div class="row"><span class="grow"></span><button class="act" type="button" data-of-show>Show me the order</button></div>
      <div data-of-said role="status" tabindex="-1">${f.shown ? `<h4>It will do this</h4><p><b>${esc(f.shown.says[0])}</b></p><ul>${f.shown.says.slice(1).map(s => `<li>${esc(s)}</li>`).join("")}</ul>
        ${f.shown.at_once ? `<p><span class="pill warn">at once</span> What it waits for is so already: it begins within a minute.</p>` : ""}
        ${cannot ? cannotHtml(cannot) : `<div class="row"><button class="act primary" type="button" data-of-yes>Yes, do this</button><span class="hint" style="margin:0">Nothing else. What it pauses stays paused until the order ends; then it asks you.</span></div>`}` : ""}</div>`;
  };
  const forms = {};                          // project -> what was typed and not given yet
  // `post(path, body)` gives the server's answer; `given(answer)` is called after the yes
  A.wireOrder = (box, project, v, admin, cannot, post, given, fail) => {
    if (!box) return;
    const draw = focus => {
      const f = forms[project] = forms[project] || A.fresh();
      box.innerHTML = A.orderForm(v, f, admin, cannot);
      for (const el of box.querySelectorAll("[data-of]")) {
        const [a, k] = el.getAttribute("data-of").split(":"), at = k ? f.steps[+a] : f, key = k || a;
        const again = ["do", "kind", "running", "next"].includes(key);
        el[again ? "onchange" : "oninput"] = () => {
          at[key] = el.type === "checkbox" ? el.checked : el.value;
          if (key === "text" && !k) return;
          const was = f.shown; f.shown = null;             // another order now: it is shown anew before a yes
          if (again) draw(`[data-of="${el.getAttribute("data-of")}"]`); else if (was) box.querySelector("[data-of-said]").innerHTML = "";
        };
      }
      const on = (name, fn) => { for (const b of box.querySelectorAll(`[${name}]`)) b.onclick = async () => { b.disabled = true; try { await fn(b); } catch (e) { fail(e); b.disabled = false; } }; };
      const show = got => { forms[project] = A.filled(got, f.text); draw("[data-of-said]"); };
      on("data-of-add", () => { f.steps.push({}); f.shown = null; draw(`[data-of="${f.steps.length - 1}:do"]`); });
      on("data-of-rm", b => { f.steps.splice(+b.getAttribute("data-of-rm"), 1); f.shown = null; draw("[data-of-add]"); });
      on("data-of-show", async () => show(await post("/order/show", {form: A.formOf(f)})));
      on("data-of-read", async () => show(await post("/order/read", {text: f.text, zone: -new Date().getTimezoneOffset()})));
      on("data-of-yes", async () => { const r = await post("/order", {form: f.shown.form, says: f.shown.says}); delete forms[project]; given(r); });
      const to = focus && box.querySelector(focus); if (to) to.focus();
    };
    draw();
  };

  // the buttons of both parts; `go(path, body, what to say)`
  A.wire = (el, go) => {
    const on = (name, fn) => { for (const b of el.querySelectorAll(`[${name}]`)) b.onclick = async () => { b.disabled = true; await fn(b.getAttribute(name)); b.disabled = false; }; };
    on("data-oa-yes", id => go("", {id: Number(id), yes: true}, "Sent. The coordinator does it now."));
    on("data-oa-no", id => go("", {id: Number(id), yes: false}, "It will not do it."));
    on("data-oa-undo", id => go("/undo", {id: Number(id)}, "Sent. It is taken back."));
    on("data-oa-keep", id => go("/undo", {id: Number(id), keep: true}, "Sent. It stays paused until a person lets it go on."));
    on("data-oa-order", x => { const [what, id] = x.split(":"); return go("/order/answer", {id: Number(id), do: what}, what === "end" ? "The order ends." : "The order goes on."); });
    on("data-oa-stop", x => go("/stop", {stop: true, all: x === "all"}, "Stopped. It does nothing now."));
    on("data-oa-start", x => go("/stop", {stop: false, all: x === "all"}, "It may act again."));
  };
})();
