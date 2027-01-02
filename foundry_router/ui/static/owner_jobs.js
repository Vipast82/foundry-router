/* The big jobs of the watching Owner (v0.181.434, owner_jobs.py, docs/OWNER_WATCH.md): a drawer of their
   own, opened from its card. A job reads every sprint that is not finished, can plan the outdated ones
   anew, and ends with a list. It changes nothing, so there is no button here that carries anything out. */
(function () {
  "use strict";
  const J = window.OwnerJobs = {}, URL_ = "owner-watch/jobs";
  const esc = s => String(s == null ? "" : s).replace(/[&<>"']/g,
    c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const css = `
  #oj { overflow-wrap:anywhere; } #oj ul { margin:4px 0; padding-left:18px; } #oj .oj-sprints { list-style:none; padding:0; } #oj .oj-sprints > li { padding:6px 0; border-top:1px solid var(--line); }
  #oj textarea { width:100%; box-sizing:border-box; min-height:64px; resize:vertical; font:inherit; } #oj pre { white-space:pre-wrap; margin:4px 0; padding:6px 8px; border:1px solid var(--line); border-radius:4px; }
  #oj .oj-plan { direction:ltr; unicode-bidi:bidi-override; max-height:60vh; overflow:auto; } #oj .oj-plan mark { background:transparent; color:inherit; font-weight:600; text-decoration:underline; }
  #oj .oj-job { margin:10px 0; padding:10px 12px; border:1px solid var(--line); border-radius:6px; }
  @media (max-width:600px) { #oj textarea { font-size:16px; } #oj .act { min-height:44px; } }`;
  if (typeof document !== "undefined" && document.head) { const s = document.createElement("style"); s.textContent = css; document.head.append(s); }
  const num = n => Number(n || 0).toLocaleString("en-US");
  const many = (n, one, more) => `${num(n)} ${n === 1 ? one : more}`;
  const upper = s => String(s || "").replace(/^./, c => c.toUpperCase());
  const list = xs => xs.length ? `<ul>${xs.map(x => `<li>${esc(x)}</li>`).join("")}</ul>` : "";
  let when = t => new Date(t * 1000).toLocaleString();

  const STATE = {preparing: ["info", "the sprints are being read"], sheet: ["warn", "waits for your start"], running: ["info", "running"],
    done: ["ok", "done"], stopped: ["", "stopped"], failed: ["bad", "failed"], ended: ["", "ended"]};
  const KIND = {done: "the work is there already", changed: "the code it builds on is different now", gone: "what it needs was removed", other: "another reason"};
  const GROUP = [["without", "Goes without a new plan", "The work is done already, or it is not wanted any more. A second model looked at each of these."],
    ["anew", "Outdated, with a new plan", "Both helpers say it is outdated. A second model compared the new plan with the old one."],
    ["outdated", "Outdated", "Both helpers say so, each on its own."], ["unsettled", "Not settled", "The helpers disagree, are not sure, or could not judge it. Look at these yourself."],
    ["current", "Current", ""], ["open", "Not looked at to the end", "The job ended before."], ["alone", "Left alone", ""]];

  // ---- the list
  const fact = f => `<pre><b>${esc(f.path)}, line ${esc(f.line)}</b>\n${esc(f.quote)}${f.says ? `\n<span class="hint" style="margin:0">${esc(f.says)}</span>` : ""}</pre>`;
  const said = (a, n) => `<p><b>Helper ${n}</b>${a.model ? ` (${esc(a.model)})` : ""}: ${esc(a.verdict)}${a.kind && KIND[a.kind] ? `, ${esc(KIND[a.kind])}` : ""}. ${esc(a.reason)}${a.note ? ` <span class="hint" style="margin:0">${esc(upper(a.note))}.</span>` : ""}</p>
    ${a.facts.map(fact).join("")}${a.false ? `<p class="hint">${many(a.false, "quote was", "quotes were")} not found in the texts and not counted.</p>` : ""}`;
  const ids = xs => xs && xs.length ? esc(xs.join(", ")) : "nothing";
  const comes = (p, id) => p.none ? `<p>${esc(p.why)}</p>` : `<p><b>Comes: <span class="mono">${esc(p.new)}</span></b> ${esc(p.title)} <span class="pill ok">Format checked</span></p><p>${esc(p.why)}</p>
      <p>It waits for ${ids(p.waits)}${ids(p.waited) === ids(p.waits) ? "" : ` (the old one: ${ids(p.waited)})`}. Files: ${ids(p.files)}.</p>
      ${p.gone.length ? `<p>Files of the old plan that the new one leaves out: ${ids(p.gone)}.</p>` : ""}${p.wider.length ? `<p><span class="pill warn">${many(p.wider.length, "file", "files")} more</span> Files that only the new one may change: ${ids(p.wider)}.</p>` : ""}${p.off.length ? `<p class="hint">It no longer waits for ${esc(p.off.join("; "))}.</p>` : ""}
      ${p.marks ? `<p><span class="pill warn">${many(p.marks, "line names", "lines name")} something new</span> A command, an address, a tool or a path that the old plan does not have. They are marked in the plan. Not every order can be found this way: read the plan.</p>` : ""}
      ${p.left_out.length ? `<details><summary>${many(p.left_out.length, "line", "lines")} of the old plan left out</summary><p class="hint">They name what is gone, or stand where the new plan has no place for them. Goal, build, acceptance lines and steps are written anew and are not listed here.</p>${list(p.left_out)}</details>` : ""}
      <p><button class="act" type="button" data-oj-plan="${esc(id)}">Show the new plan</button></p><div data-oj-text></div>`;
  const compared = p => p ? `<p><b>Who compared</b> (${esc(p.judge.model)}): ${esc(p.judge.reason)}</p>${p.none ? p.facts.concat(p.judge.facts).map(fact).join("") : ""}` : "";
  // a plan as the file would be: plain text, never as a page, in the order of its signs
  J.planHtml = p => {
    const marks = {}; for (const m of p.marks) marks[m.n] = m.what;
    return `<p class="hint"><span class="mono">${esc(p.path)}</span>, sha256 <span class="mono">${esc(p.sha)}</span>. The underlined lines name something that is new, not in the old plan. Not every order can be found this way: read all of it.</p><pre class="oj-plan" tabindex="0" aria-label="The new plan ${esc(p.new)}">${p.text.split("\n").map((l, i) =>
      marks[i + 1] ? `<mark title="new, not in the old plan: ${esc(marks[i + 1].join(", "))}">${esc(l)}</mark>` : esc(l)).join("\n")}</pre>`;
  };
  const sprint = x => `<li><b class="mono">${esc(x.id)}</b> ${esc(x.title)} <span class="hint" style="margin:0">(${esc(x.state)})</span>${x.why ? `<p>${esc(upper(x.why))}.</p>` : ""}${x.plan ? comes(x.plan, x.id) : ""}
      ${x.held ? `<p class="hint">It could not be changed now: ${esc(x.held)}.</p>` : ""}
      ${x.signs.length ? `<p class="hint">Signs the program found: ${esc(x.signs.join("; "))}.</p>` : ""}
      ${(x.says || []).length ? `<details><summary>What the helpers say</summary>${x.says.map((a, i) => said(a, i + 1)).join("")}${compared(x.plan)}</details>` : ""}
      ${(x.refused || []).length ? `<details><summary>${many(x.refused.length, "file was", "files were")} not given to them</summary>${list(x.refused)}</details>` : ""}</li>`;
  J.listHtml = all => {
    const r = {...all, without: all.outdated.filter(x => x.plan && x.plan.none), anew: all.outdated.filter(x => x.plan && !x.plan.none), outdated: all.outdated.filter(x => !x.plan)};
    const links = (all.plans && all.plans.links) || [];
    return `<p>${many(r.total, "sprint", "sprints")}${r.more ? `, and ${num(r.more)} more that are not shown` : ""}. Nothing was changed.</p>${GROUP.filter(([k]) => (r[k] || []).length).map(([k, name, hint]) =>
    `<details ${["without", "anew", "outdated", "unsettled"].includes(k) ? "open" : ""}><summary><b>${name} (${num(r[k].length)})</b></summary>${hint ? `<p class="hint">${hint}</p>` : ""}<ul class="oj-sprints">${r[k].map(sprint).join("")}</ul></details>`).join("")}${links.length ? `<details open><summary><b>Would wait for something else (${num(links.length)})</b></summary><ul>${links.map(l => `<li><b class="mono">${esc(l.id)}</b>: now ${ids(l.before)}, then ${ids(l.after)}</li>`).join("")}</ul></details>` : ""}${all.plans && !all.plans.together && r.anew.length ? `<p class="hint">The job ended before the new plans were held against each other.</p>` : ""}`;
  };

  // ---- the start sheet
  const route = r => `${esc(r[1])} <span class="hint" style="margin:0">at ${esc(r[0])}</span>`;
  const cannotHtml = why => why ? `<p class="hint">With this sign-in you can stop a job and switch the jobs off, nothing else: ${esc(why)}.</p>` : "";
  J.sheetHtml = (s, cannot) => {
    const can = s.rows.filter(r => !r.rests), alone = s.rows.filter(r => r.rests), n = Math.max(1, can.length);
    if (!can.length) return `<p>There is no sprint to look at.</p>${alone.length ? `<ul class="oj-sprints">${alone.map(r => `<li><b class="mono">${esc(r.id)}</b> ${esc(upper(r.rests))}.</li>`).join("")}</ul>` : ""}`;
    const fits = Math.floor(Math.max(0, s.tokens - Math.max(s.one, s.write_one || 0)) / Math.max(1, (s.high + (s.write_high || 0)) / n));
    return `<form id="oj-start"><p><b>${many(can.length, "sprint", "sprints")}</b> can be looked at. Take the tick away from what you do not want.${s.more ? ` And ${num(s.more)} more that are not shown.` : ""}</p>
      <ul class="oj-sprints">${can.map(r => `<li><label class="sw"><input type="checkbox" data-oj-sprint="${esc(r.id)}" checked><span><b class="mono">${esc(r.id)}</b> ${esc(r.title)}</span></label>
        <p class="hint">${many(r.files, "file", "files")}, about ${num(r.low)} to ${num(r.high)} tokens.${r.signs.length ? ` Signs: ${esc(r.signs.join("; "))}.` : ""}${s.writes && r.held ? ` No new plan would be written for it: ${esc(r.held)}.` : ""}</p>
        ${r.refused.length ? `<details><summary>${many(r.refused.length, "file is", "files are")} not given</summary>${list(r.refused)}</details>` : ""}</li>`).join("")}</ul>
      ${alone.length ? `<details><summary>${many(alone.length, "sprint is", "sprints are")} left alone</summary><ul>${alone.map(r => `<li><b class="mono">${esc(r.id)}</b>: ${esc(r.rests)}</li>`).join("")}</ul></details>` : ""}
      <p><b>Who reads:</b> ${s.lists.reader.map(route).join(", then ")}<br><b>Who checks:</b> ${s.lists.checker.map(route).join(", then ")}, and never the model that has read the same sprint</p>
      ${s.lists.out.length ? `<p class="hint">Not used: ${esc(s.lists.out.join("; "))}.</p>` : ""}${s.held.length ? `<p><span class="pill warn">stopped now</span> ${esc(s.held.join(" "))}</p>` : ""}
      <p><b>These get the plans and the named files of this project:</b> ${esc(s.gets.join(", "))}.</p>
      <p class="hint">${s.kept ? "The questions and answers are kept as training data, because that is switched on for the Automation chat." : "The questions and answers are not kept as training data."}</p>
      <p><b>About ${num(s.low)} to ${num(s.high)} tokens</b> for all of them. This is a guess from the length of the texts: how long a model thinks, and which model of the list is free, is not known before. The limit is not a guess.</p>
      ${s.writes ? s.lists.no_writer ? `<p class="hint">No new plans: ${esc(s.lists.no_writer)}. The watching Owner's own model writes them.</p>` : `<label class="sw"><input type="checkbox" id="oj-write" checked><span>Plan the outdated ones anew</span></label>
      <p class="hint">${s.lists.writer.map(route).join(", then ")} writes, and the one who checks compares. About ${num(s.write_low)} to ${num(s.write_high)} tokens more, if every sprint were outdated. You see each new plan. Nothing is put in its place.</p>` : `<p class="hint">In this project a job only reads: no program can write its plans.</p>`}
      <label class="ow-f"><span>At most so many tokens</span><input type="number" id="oj-tokens" min="100000" max="5000000" step="1" value="${esc(s.tokens)}" required></label>
      <p class="hint">No question begins when it could go over the limit. ${s.open ? `Some of these providers do not keep to a length of an answer, so ${num(s.reserve)} tokens must be free for each answer. ` : ""}The longest question can take ${num(Math.max(s.one, s.write_one || 0))}. ${fits >= can.length ? "By the upper figure all sprints fit." : `If every sprint took as much as the upper figure, ${num(fits)} of ${num(can.length)} would fit. When the limit is reached the job waits, and you raise it or take the list of what is done.`}</p>
      ${cannotHtml(cannot)}<div class="row"><span class="grow"></span><button class="act" type="button" data-oj="stop">Drop it</button>${cannot ? "" : `<button class="act primary" type="submit">Start</button>`}</div></form>`;
  };

  // ---- a job
  // `cannot`: why this sign-in may only stop it (owner_acts.person); "" = it may everything an admin may
  // `may`: may this sign-in write in the project, and so stop it
  J.jobHtml = (j, admin, cannot, may = true) => {
    const [tone, text] = STATE[j.state] || ["", j.state], st = j.steps;
    return `<section class="oj-job" aria-label="Job of ${esc(when(j.ts))}"><div class="row"><b>${esc(when(j.ts))}</b> <span class="pill ${tone}">${esc(text)}</span><span class="grow"></span>
        ${may && (["running", "preparing"].includes(j.state) || j.state === "sheet" && !(admin && j.sheet && j.sheet.rows.some(r => !r.rests))) ? `<button class="act" type="button" data-oj="stop">Stop</button>` : ""}</div>
      ${j.goal ? `<p>${esc(j.goal)}</p>` : ""}<p class="hint">${j.by ? `By ${esc(String(j.by).replace(/^user:/, ""))}. ` : ""}${j.commit ? `All of it is judged as the project was at commit <span class="mono">${esc(j.commit)}</span>, read ${esc(when(j.read))}.` : ""}</p>
      ${st ? `<p role="status">${num(st.read)} of ${num(st.all)} read, ${num(st.done)} done${st.anew ? `, ${num(st.anew)} being planned anew` : ""}.${(j.now || []).map(n => ` ${esc(n.sprint)} is being ${{checker: "checked", writer: "planned anew", judge: "compared"}[n.role] || "read"}${n.model ? ` by ${esc(n.model)}` : ""}.`).join("")}</p>` : ""}
      ${j.why && j.state !== "sheet" ? `<p><span class="pill warn">waits</span> ${esc(upper(j.why))}.${j.since ? ` Since ${esc(when(j.since))}.` : ""} ${["limit", "only_reader", "no_model"].includes(j.why_code) ? "" : "It goes on by itself."}</p>` : ""}
      ${j.limit ? `<p>${num(j.used)} of ${num(j.limit)} tokens used or set aside.</p>${(j.models || []).length ? `<ul>${j.models.map(m => `<li>${esc(m.model)}: ${many(m.n, "question", "questions")}, ${num(m.tokens)} tokens${m.guess ? ` (${num(m.guess)} of them counted at a guess or at the worst)` : ""}${m.paid ? "" : ", local"}</li>`).join("")}</ul>` : ""}` : ""}
      ${admin && j.state === "running" && cannot ? cannotHtml(cannot) : admin && j.state === "running" ? `${j.why_code === "only_reader" ? `<p><button class="act" type="button" data-oj="same">Let the same model check too</button></p>` : ""}
        <form class="row" data-oj-raise><label>New limit <input type="number" min="100000" max="5000000" step="1" value="${esc(Math.min(5000000, (j.limit || 0) + 250000))}" required></label><button class="act" type="submit">Raise</button><span class="grow"></span><button class="act" type="button" data-oj="list">End it with the list of what is done</button></form>` : ""}
      ${j.note ? `<p class="hint">${esc(upper(j.note))}.</p>` : ""}${j.sheet && admin ? J.sheetHtml(j.sheet, cannot) : ""}${j.result ? J.listHtml(j.result) : ""}</section>`;
  };

  // ---- the settings
  const pickForm = (role, title, p, ch) => `<fieldset data-oj-role="${role}"><legend>${title}</legend>
      <label class="ow-f"><span>A persona with a fixed list of models</span><select data-oj-persona><option value="">(none: use the list below)</option>${(ch.personas || []).map(x => `<option value="${esc(x.name)}" ${x.name === p.persona ? "selected" : ""}>${esc(x.name)} (${esc(x.models.join(", "))})</option>`).join("")}${p.persona && !(ch.personas || []).some(x => x.name === p.persona) ? `<option value="${esc(p.persona)}" selected>${esc(p.persona)} (cannot be used now)</option>` : ""}</select></label>
      <div data-oj-list><p>Or models, asked in this order:</p><div data-oj-picks></div>
      <div class="row"><select data-oj-model aria-label="Model to add" class="grow">${(ch.backends || []).filter(b => b.models.length).map(b => `<optgroup label="${esc(b.name)}${b.paid ? " (paid)" : " (local)"}${b.enabled ? "" : ", off"}">${b.models.map(m => `<option value="${esc(JSON.stringify([b.name, m]))}">${esc(m)}</option>`).join("")}</optgroup>`).join("")}</select><button class="act" type="button" data-oj-add>Add</button></div></div></fieldset>`;
  const field = (id, label, value, min, max, hint) => `<label class="ow-f"><span>${label}</span><input type="number" id="oj-${id}" min="${min}" max="${max}" step="1" value="${esc(value)}" required></label><p class="hint">${hint}</p>`;
  J.settingsHtml = v => {
    const s = v.settings;
    return `<form id="oj-form"><fieldset><legend>Switch</legend><label class="sw"><input type="checkbox" id="oj-enabled" ${s.enabled ? "checked" : ""}><span>Allow big jobs for this project</span></label>
        <p class="hint">Nothing starts by itself. An admin prepares a job, sees what it can take, and starts it.</p>${v.cannot ? `<p class="hint">With this sign-in you can switch them off, not on, and not change who answers or raise a limit: ${esc(v.cannot)}.</p>` : ""}</fieldset>
      <p class="hint">Nothing picked = the models of the watching Owner, who also writes the new plans. Two different models are needed, because the one that checks is never the one that has read. A connection that is paid by the token is never used.</p>
      ${pickForm("reader", "Who reads", s.reader, v.choices)}${pickForm("checker", "Who checks", s.checker, v.choices)}
      <fieldset><legend>Limits</legend>${field("tokens", "Tokens of one job", s.tokens, 100000, 5000000, "What the start sheet suggests. You can change it there for each job.")}
        ${field("helpers", "Questions side by side", s.helpers, 1, 4, "A local model is asked one at a time.")}
        ${field("keep_days", "Days an ended job is kept", s.keep_days, 7, 730, "The texts of the project are deleted as soon as a job ends. What was found stays for this long.")}</fieldset>
      <div class="row"><span class="grow"></span><button class="act primary" type="submit">Save</button></div></form>`;
  };
  // what the form says, as the server takes it
  J.body = (form, routes) => {
    const g = id => form.querySelector("#oj-" + id), out = {enabled: g("enabled").checked};
    const pick = role => { const persona = form.querySelector(`[data-oj-role="${role}"] [data-oj-persona]`).value; return {persona, routes: persona ? [] : routes[role]}; };
    out.reader = pick("reader"); out.checker = pick("checker");
    for (const k of ["tokens", "helpers", "keep_days"]) out[k] = Number(g(k).value);
    return out;
  };
  J.topHtml = v => !v.on ? `<p>Big jobs are switched off for this project.${v.admin ? " Switch them on under Settings." : ""}</p>`
    : !v.admin ? v.writes ? `<div class="row"><p class="hint grow">You can switch the big jobs off for this project, which also ends a job that runs. Only an admin can switch them on again.</p><button class="act" type="button" data-oj-off>Switch big jobs off</button></div>` : ""
    : v.jobs.some(j => j.open) ? "" : v.cannot ? cannotHtml(v.cannot) : `<form id="oj-new"><label class="ow-f"><span>What should it look for? (may stay empty)</span><textarea id="oj-goal" maxlength="1000" placeholder="Check all sprints and name the outdated ones"></textarea></label>
      <p class="hint">It first reads the sprints and shows what the job can take. That asks no model.</p><div class="row"><span class="grow"></span><button class="act primary" type="submit">Prepare a job</button></div></form>`;

  J.open = async (project, ctx) => {
    if (ctx.when) when = ctx.when;
    const fail = e => ctx.toast(e.message, true), q = "?project=" + encodeURIComponent(project);
    let v; try { v = await ctx.api(URL_ + q); } catch (e) { return fail(e); }
    const d = ctx.drawer; ctx.opened();
    d.innerHTML = `<button class="ic x" type="button" data-oj-close aria-label="Close">✕</button><h3 id="drawer-h">Big jobs: ${esc(project)}</h3><div id="oj">
      <p class="hint">Helpers read every sprint that is not finished and say which plans are outdated. A second model checks the first. If you want, the outdated ones are planned anew. It ends with a list, and changes nothing.</p>
      <div id="oj-top"></div><div id="oj-jobs"></div><div id="oj-set"></div></div>`;
    d.hidden = false;
    const root = d.querySelector("#oj"), $ = s => root.querySelector(s), live = () => document.contains(root) && !d.hidden;
    d.querySelector("[data-oj-close]").onclick = ctx.close; d.querySelector("[data-oj-close]").focus();
    let top = null, shown = {}, tick = 0, lost = false;
    const send = async (path, method, body, b) => {
      if (b) b.disabled = true;
      try { const next = await ctx.api(URL_ + path, {method, body: {project, ...body}}); if (live()) draw(next); return true; }
      catch (e) { fail(e); if (live()) again(); return false; } finally { if (b) b.disabled = false; }
    };
    const wire = (box, j) => {
      for (const b of box.querySelectorAll("[data-oj]")) b.onclick = () => send("/change", "POST", {job: j.id, op: b.getAttribute("data-oj")}, b);
      for (const b of box.querySelectorAll("[data-oj-plan]")) b.onclick = async () => {
        const out = b.closest("li").querySelector("[data-oj-text]"); b.disabled = true;
        try { out.innerHTML = J.planHtml(await ctx.api(`${URL_}/plan${q}&job=${encodeURIComponent(j.id)}&sprint=${encodeURIComponent(b.getAttribute("data-oj-plan"))}`)); } catch (e) { fail(e); } finally { b.disabled = false; }
      };
      const raise = box.querySelector("[data-oj-raise]"), start = box.querySelector("#oj-start");
      if (raise) raise.onsubmit = ev => { ev.preventDefault(); const i = raise.querySelector("input"); i.blur(); send("/change", "POST", {job: j.id, op: "raise", tokens: Number(i.value)}, raise.querySelector("button")); };
      if (start) start.onsubmit = ev => {
        ev.preventDefault(); const sprints = [...start.querySelectorAll("[data-oj-sprint]")].filter(x => x.checked).map(x => x.getAttribute("data-oj-sprint"));
        if (!sprints.length) return ctx.toast("Pick at least one sprint.", true);
        const write = start.querySelector("#oj-write");
        send("/start", "POST", {job: j.id, sprints, write: !!(write && write.checked), tokens: Number(start.querySelector("#oj-tokens").value)}, start.querySelector('button[type="submit"]'));
      };
    };
    const draw = next => {
      v = next; clearTimeout(tick); if (!live()) return;
      const html = J.topHtml(v);
      if (html !== top) {
        $("#oj-top").innerHTML = top = html; const form = $("#oj-new");
        const off = $("[data-oj-off]"); if (off) off.onclick = () => send("/settings", "PUT", {enabled: false}, off);
        if (form) form.onsubmit = ev => { ev.preventDefault(); send("/prepare", "POST", {goal: $("#oj-goal").value}, form.querySelector("button")); };
      }
      const box = $("#oj-jobs"), ids = v.jobs.map(j => j.id).join();
      if (box.dataset.ids !== ids) { box.dataset.ids = ids; shown = {}; box.innerHTML = v.jobs.map(() => "<div></div>").join("") || (v.on ? `<p class="hint">There was no job yet.</p>` : ""); }
      v.jobs.forEach((j, i) => {
        const el = box.children[i], h = J.jobHtml(j, v.admin, v.cannot, v.writes), was = shown[j.id];
        // (what somebody types or opens in a job stays while nothing but its figures change)
        if (was && (was.html === h || (was.state === j.state && el.contains(document.activeElement) && document.activeElement.matches("input")))) return;
        shown[j.id] = {html: h, state: j.state}; el.innerHTML = h; wire(el, j);
      });
      tick = setTimeout(again, v.jobs.some(j => j.open) ? 5000 : 60000);
    };
    const again = async () => {
      if (!live()) return;
      if (!document.hidden) { try { const next = await ctx.api(URL_ + q); lost = false; return draw(next); } catch (e) { if (!lost) fail(e); lost = true; } }
      clearTimeout(tick); tick = setTimeout(again, 20000);
    };
    const settings = () => {
      if (!v.settings) return;
      $("#oj-set").innerHTML = `<details ${v.on ? "" : "open"}><summary><b>Settings</b></summary>${v.lists.why ? `<p class="hint">As it is now, no job can run: ${esc(v.lists.why)}.</p>` : ""}${J.settingsHtml(v)}</details>`;
      const form = $("#oj-form"), routes = {};
      for (const part of form.querySelectorAll("[data-oj-role]")) {
        const role = part.getAttribute("data-oj-role"), mine = routes[role] = v.settings[role].routes.map(r => ({backend: r.backend, model: r.model})), persona = part.querySelector("[data-oj-persona]");
        const picks = () => {
          const box = part.querySelector("[data-oj-picks]"); box.innerHTML = mine.length ? window.OwnerWatch.pickHtml(mine) : `<p class="hint">No model picked: the watching Owner's own are used.</p>`;
          for (const b of box.querySelectorAll("[data-ow-rm]")) b.onclick = () => { mine.splice(+b.getAttribute("data-ow-rm"), 1); picks(); };
          for (const b of box.querySelectorAll("[data-ow-up]")) b.onclick = () => { const i = +b.getAttribute("data-ow-up"); mine.splice(i - 1, 0, mine.splice(i, 1)[0]); picks(); };
          part.querySelector("[data-oj-list]").hidden = !!persona.value;
        };
        persona.onchange = picks; picks();
        part.querySelector("[data-oj-add]").onclick = () => {
          const x = part.querySelector("[data-oj-model]").value; if (!x) return;
          const [backend, model] = JSON.parse(x);
          if (mine.some(r => r.backend === backend && r.model === model)) return ctx.toast("That model is on the list already.");
          if (mine.length >= 6) return ctx.toast("At most six models.", true);
          mine.push({backend, model}); picks();
        };
      }
      form.onsubmit = async ev => { ev.preventDefault(); if (await send("/settings", "PUT", J.body(form, routes), form.querySelector('button[type="submit"]'))) { ctx.toast("Big jobs saved"); settings(); } };
    };
    draw(v); settings();
  };
})();
