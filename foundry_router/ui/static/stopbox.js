/* The box at the top of the page, on every tab, while Claude or ChatGPT is stopped (v0.181.415, usage_stop.py,
   docs/USAGE_GUARD.md): why, since when, and, for a stop because of speed, the way on in one step:
   the password and one press. The server decides all of it. The password goes with that one request:
   it is taken out of the field at once and kept nowhere. */
(function () {
  "use strict";
  const S = window.StopBox = {};
  const esc = s => String(s == null ? "" : s).replace(/[&<>"']/g,
    c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const css = `
  #stopbox:empty { display:none; } body.nav-side > #stopbox { grid-area:stop; } body > #stopbox { flex:none; }
  .sb { margin:10px clamp(12px, 1.8vw, 44px) 0; padding:8px 14px; border:1px solid var(--bad,#d66); border-left-width:4px; border-radius:6px;
    background:color-mix(in srgb, var(--bad,#d66) 12%, var(--panel,var(--bg,#111))); color:var(--fg,#eee); font-size:14px; overflow-wrap:anywhere; }
  .sb.went { border-color:var(--ok,#5a5); background:color-mix(in srgb, var(--ok,#5a5) 12%, var(--panel,var(--bg,#111))); }
  .sb:last-child { margin-bottom:10px; }
  .sb summary { cursor:pointer; font-weight:600; font-size:15px; padding:4px 0; color:var(--fg,#eee); text-transform:none; } .sb p { margin:6px 0; }
  .sb form { display:flex; flex-wrap:wrap; gap:8px; align-items:end; margin:8px 0; }
  .sb label { display:grid; gap:3px; flex:0 1 260px; } .sb input { width:100%; min-height:36px; box-sizing:border-box; }
  .sb button { min-height:36px; } .sb a { color:inherit; text-decoration:underline; } .sb .sb-say:empty { display:none; }
  .sb .sb-say { font-weight:600; } .sb.went p { display:flex; gap:12px; align-items:center; justify-content:space-between; }
  @media (max-width:600px) { .sb form { align-items:stretch; } .sb label, .sb button { flex:1 1 100%; } .sb button { min-height:44px; } .sb form button { flex:1 1 calc(50% - 4px); min-width:0; white-space:normal; } .sb input { min-height:44px; font-size:16px; } }`;
  const style = document.createElement("style"); style.textContent = css; document.head.append(style);

  const LONG = "#Alerts%20%26%20digest", EVERY = 60000;
  const pct = v => `${Math.round(v * 10) / 10}%`;
  const day = t => new Date(t * 1000).toLocaleString([], {weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit"});
  const upper = s => String(s || "").replace(/^./, c => c.toUpperCase());
  let el = null, opts = {}, seq = 0, timer = 0, drawn = "", last = null, busy = false;
  const went = {}, folded = {};                      // went: {provider: what to say}; folded: {stop: true}

  S.head = st => `${st.name} is stopped${st.used == null ? "" : `: ${pct(st.used)} of the week used`}`;
  S.facts = st => [`${upper(st.why)}.`, `Stopped since ${day(st.since)}.`,
    st.moved ? `${st.moved} session${st.moved === 1 ? "" : "s"} went on with another model.` : "",
    st.waiting ? `${st.waiting} sprint${st.waiting === 1 ? " waits" : "s wait"}.` : "",
    st.resets_at ? `The week starts over ${day(st.resets_at)}.` : ""].filter(Boolean).join(" ");
  // which stop a box is about: Claude can have one for each account (v0.181.425, claude_accounts.py)
  const keyOf = st => st.account ? `${st.provider}/${st.account}` : st.provider;
  // [amount, what its button says], for the amounts the router sent. The cutoff always holds, and is named before
  // it is pressed: the first amount that goes past it is the one up to it, and there is none beyond that
  S.buttons = st => {
    const out = [];
    for (const n of st.amounts || [5]) {
      if (st.left == null || n <= st.left) { out.push([n, `Go on for ${n}% more`]); continue; }
      const last = out.length ? out[out.length - 1][0] : 0;
      if (pct(st.left) !== pct(last)) out.push([n, `Go on up to your cutoff of ${pct(st.cutoff)} (${pct(st.left)} left)`]);
      break;
    }
    return out;
  };
  S.done = w => w.held_by ? `The stop of ${w.name} is over, and it still waits: the stop of ${w.held_by} holds it until its figures show that it is another subscription.` : `${w.name} goes on. ` + (w.cutoff != null ? `Your cutoff of ${pct(w.cutoff)} still holds.` : `It stops again at about ${pct(w.until)}.`);

  function boxHtml(st, d) {
    const p = esc(keyOf(st)), key = d.code === "admin_key_needed";
    const way = st.long_way ? `<p>${esc(st.long_way)}.</p><p><a href="${LONG}" data-sb-long="1">Look into it on Alerts &amp; digest</a></p>`
      : !d.may ? `<p>To let ${esc(st.name)} go on: ${esc(d.need)}.</p>${d.code === "protect_first" ? `<p><a href="#Clients%20%26%20Keys">Open Clients &amp; Keys</a></p>` : ""}`
      : `<form data-sb-form="${p}"><input type="text" name="username" autocomplete="username" value="${esc(d.user || "admin key")}" readonly hidden>
          <label>${key ? "Admin key" : "Your password"}<input type="password" name="password" autocomplete="current-password" required data-sb-pw="${p}" data-sb-id="${esc(st.id)}"></label>
          ${S.buttons(st).map(([n, t]) => `<button class="act primary" type="submit" value="${n}" data-sb-go="${n}">${esc(t)}</button>`).join("")}</form>
        <p><a href="${LONG}" data-sb-long="1">Look into it first: what the router found</a></p>`;
    return `<section class="sb" data-sb="${p}" aria-label="${esc(st.name)} is stopped"><details data-sb-fold="${p}"><summary data-sb-t="head">${esc(S.head(st))}</summary>
      <p data-sb-t="facts">${esc(S.facts(st))}</p>${way}<p class="sb-say" role="alert"></p></details></section>`;
  }
  const at = (name, p) => [...el.querySelectorAll(`[data-sb-${name}]`)].find(x => x.getAttribute(`data-sb-${name}`) === p);

  function draw(d) {
    last = d;
    for (const st of d.stops) delete went[keyOf(st)];               // stopped again: that is what counts now
    // what makes it another box. Figures that change are only written anew: what is typed stays
    const shape = JSON.stringify([went, d.may, d.code, d.need, d.user, d.stops.map(s => [keyOf(s), s.id, s.long_way, s.long_way ? 0 : S.buttons(s).length])]);
    if (shape !== drawn) {
      drawn = shape;
      // (what is typed for a stop that is still the same one stays, and so does the place in it)
      const typed = [...el.querySelectorAll("[data-sb-pw]")].map(f => [f.getAttribute("data-sb-pw"), f.getAttribute("data-sb-id"), f.value, document.activeElement === f]);
      el.innerHTML = d.stops.map(st => boxHtml(st, d)).join("") + Object.entries(went).map(([p, t]) =>
        `<section class="sb went" data-sb-went="${esc(p)}"><p tabindex="-1" role="status"><span>${esc(t)}</span><button class="act" type="button" data-sb-close="${esc(p)}">Close</button></p></section>`).join("");
      wire(d);
      for (const [p, id, value, focus] of typed) {
        const f = at("pw", p); if (!f || f.getAttribute("data-sb-id") !== id) continue;
        f.value = value; if (focus) f.focus();
      }
    }
    for (const st of d.stops) {
      const box = at("fold", keyOf(st)); if (!box) continue;
      const [head, facts] = box.querySelectorAll("[data-sb-t]");
      if (head.textContent !== S.head(st)) head.textContent = S.head(st);
      if (facts.textContent !== S.facts(st)) facts.textContent = S.facts(st);
      const go = box.querySelectorAll("[data-sb-go]");
      if (go.length) S.buttons(st).forEach(([, t], i) => { if (go[i] && go[i].textContent !== t) go[i].textContent = t; });
    }
  }
  function wire(d) {
    for (const st of d.stops) {
      const box = at("fold", keyOf(st)), form = at("form", keyOf(st));
      box.open = !folded[st.id];
      box.addEventListener("toggle", () => { folded[st.id] = !box.open; });
      if (form) form.addEventListener("submit", e => { e.preventDefault(); return go(st, +((e.submitter || {}).value || S.buttons(st)[0][0])); });
    }
    el.querySelectorAll("[data-sb-long]").forEach(a => a.addEventListener("click", () => setTimeout(() => toCard(30), 150)));
    el.querySelectorAll("[data-sb-close]").forEach(b => b.addEventListener("click", () => { delete went[b.getAttribute("data-sb-close")]; draw(last); }));
  }
  // the long way is a card far down that page, which is drawn a moment later
  const toCard = n => { const c = document.getElementById("usage-guard"); if (c) c.scrollIntoView({block: "start"}); else if (n) setTimeout(() => toCard(n - 1), 150); };
  const ask = async (path, body) => {
    const r = await fetch("/admin/api/usage-guard/" + path, {method: body ? "POST" : "GET", cache: "no-store", credentials: "same-origin",
      headers: {"Content-Type": "application/json", ...(opts.headers ? opts.headers() : {})}, body: body ? JSON.stringify(body) : undefined});
    return {status: r.status, ok: r.ok, data: await r.json().catch(() => ({}))};
  };
  const say = (p, text) => { const box = at("fold", p), s = box && box.querySelector(".sb-say"); if (s) s.textContent = text; return !!s; };

  async function go(st, n) {
    const mine = keyOf(st), field = at("pw", mine), password = field.value;
    if (busy || !password) return;
    busy = true; seq++; field.value = "";             // (seq: an answer that is on its way is an old one)
    const buttons = [...el.querySelectorAll("[data-sb-go]")];
    buttons.forEach(b => { b.disabled = true; });
    say(mine, "");
    let r, why = "";
    try { r = await ask("quick", {provider: st.provider, ...(st.account ? {account: st.account} : {}), pct: n, stop: st.id, password}); }
    catch (e) { why = "No answer from the router. Whether it goes on is not known: look again in a moment."; }
    busy = false; buttons.forEach(b => { b.disabled = false; });
    if (r && r.ok && r.data.went) {
      went[mine] = S.done(r.data.went);
      draw({...last, stops: r.data.stops || []});
      const w = at("went", mine); if (w) w.querySelector("[tabindex]").focus();
      if (opts.changed) opts.changed();
      return;
    }
    const err = r && r.data.error;
    why = why || String((err && err.message) || err || `the router answered ${r.status}`);
    why = upper(why).replace(/\.?$/, ".");
    if (!r || r.status === 409) await S.look(true);    // it is another stop now, or none
    if (at("fold", mine)) { say(mine, why); const f = at("pw", mine); if (f) f.focus(); }
    else { went[mine] = why; draw(last); }
  }

  // asked on every page that is opened and once a minute; no answer changes nothing
  S.look = async function (now) {
    if (!el) return;
    clearTimeout(timer); timer = setTimeout(() => S.look(), EVERY);
    if ((busy || document.hidden) && !now) return;
    const mine = ++seq;
    const r = await ask("box").catch(() => null);      // the page says itself when the router is away
    if (r && mine === seq && r.ok && Array.isArray(r.data.stops)) draw(r.data);
  };
  S.start = function (into, o) {
    el = into; opts = o || {}; drawn = "";
    document.addEventListener("visibilitychange", () => { if (!document.hidden) S.look(); });
    return S.look();
  };
})();
