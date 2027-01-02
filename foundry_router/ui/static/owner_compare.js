/* What the watching Owner said it would do, beside what was really done (v0.181.434, owner_compare.py,
   docs/OWNER_WATCH.md): the figures for each action on its card, and the cases behind them in its drawer.
   It only shows what the server counted. Used by owner_watch.js. */
(function () {
  "use strict";
  const C = window.OwnerCompare = {};
  const esc = s => String(s == null ? "" : s).replace(/[&<>"']/g,
    c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const num = n => Number(n || 0).toLocaleString("en-US");
  const many = (n, one, more) => `${num(n)} ${n === 1 ? one : more}`;
  // a table where there is room for one, a block for each action where there is none (the phone, the drawer)
  const css = `
  .oc { container-type:inline-size; margin:12px 0; overflow-wrap:anywhere; }
  .oc h3, .oc h4 { margin:0 0 4px; } .oc p { margin:4px 0; }
  .oc table { border-collapse:collapse; width:100%; font-size:13px; }
  .oc th, .oc td { border-top:1px solid var(--line); padding:6px 8px 6px 0; text-align:left; vertical-align:top; overflow-wrap:normal; }
  .oc thead th { border-top:0; color:var(--dim); font-weight:500; font-size:12px; }
  .oc tbody th { font-weight:600; min-width:130px; } .oc td small { display:block; color:var(--dim); font-size:12px; }
  .oc .oc-small { color:var(--dim); font-size:12px; } .oc .oc-small b { color:var(--fg); } .oc .oc-small li { margin:4px 0; }
  .oc ul { margin:4px 0; padding-left:18px; } .oc summary { cursor:pointer; padding:4px 0; }
  @container (max-width:900px) {
    .oc thead { position:absolute; width:1px; height:1px; overflow:hidden; clip-path:inset(50%); }
    .oc table, .oc tbody { display:block; }
    .oc tr { display:grid; grid-template-columns:repeat(auto-fill, minmax(min(100%, 130px), 1fr)); gap:6px 12px; padding:8px 0; border-top:1px solid var(--line); }
    .oc th, .oc td { border:0; padding:0; } .oc tbody th { grid-column:1 / -1; }
    .oc td::before { content:attr(data-l); display:block; color:var(--dim); font-size:12px; }
  }
  @media (max-width:600px) { .oc summary { min-height:44px; padding:12px 0; box-sizing:border-box; } }`;
  if (typeof document !== "undefined" && document.head) { const s = document.createElement("style"); s.textContent = css; document.head.append(s); }

  const unsaid = a => a.missed.people + a.missed[""];
  const all = a => a.count + a.unsure + a.nobody + a.open + a.again + a.itself + a.itself_unsaid + unsaid(a);
  const UNKNOWN = {
    tracks: "its tracks, so a track that is started or moved on the command line is not seen",
    slot: "the slot of a track, so a start or a move to a named slot cannot be told for certain",
    queue: "the order of its queue, so a change on the command line is not seen",
    project: "whether the project is paused, so a pause on the command line is not seen"};
  const missed = a => {
    const n = unsaid(a);
    return n ? `${num(n)}${a.missed[""] ? `<small>${num(a.missed[""])}, by whom is not known</small>` : ""}${a.missed_unseen ? `<small>${num(a.missed_unseen)} without a look before</small>` : ""}` : "0";
  };
  const nameless = n => n ? `${num(n)} of them without a name` : "";
  const named = (n, u) => num(n) + (u ? `<small>${nameless(u)}</small>` : "");
  const row = a => [["Compared so far", num(a.count) + (a.count ? `<small>with ${esc(many(a.targets, "sprint or track", "sprints or tracks"))}</small>` : "")],
    ["The same", named(a.same, a.unnamed_same)], ["Different", named(a.different, a.unnamed - a.unnamed_same)], ["Not said", missed(a)], ["Cannot be told", num(a.unsure)], ["Nobody did it", num(a.nobody)],
    ["The coordinator by itself", num(a.itself + a.itself_unsaid) + (a.itself_unsaid ? `<small>${num(a.itself_unsaid)} not said</small>` : "")],
    ["Still open", num(a.open)], ...[0, 1].map(i => [`Missing to ${i ? 20 : 10}`, !a.left ? "cannot be counted" : a.left[i] ? num(a.left[i]) : "none"])];
  const tokens = m => !m.tokens ? "" : !m.tokens.paid && !m.tokens.local ? ", no tokens" : m.tokens.paid && m.tokens.local ? `, ${num(m.tokens.paid)} tokens paid and ${num(m.tokens.local)} local`
    : m.tokens.paid ? `, ${num(m.tokens.paid)} tokens, paid` : `, ${num(m.tokens.local)} tokens, local`;
  const name = m => m.model || "No model picked";
  // another model's figures in a few words: only the actions it has something for
  const small = (m, when) => `<li><b>${esc(name(m))}</b> ${esc(many(m.looks, "look", "looks") + tokens(m))}${m.last ? `, last ${esc(when(m.last))}` : ""}${m.acts.filter(all).map(a =>
    `<br>${esc(a.says)}: ${esc([`${num(a.count)} compared`, `${num(a.same)} the same`, nameless(a.unnamed_same), `${num(a.different)} different`, nameless(a.unnamed - a.unnamed_same), `${num(unsaid(a))} not said`,
      a.left ? `missing ${num(a.left[0])} to 10, ${num(a.left[1])} to 20` : ""].filter(Boolean).join(", "))}`).join("") || "<br>No case yet."}</li>`;

  // the figures, one line for each action
  C.html = (v, when) => {
    const m = v.models.find(x => x.picked), others = v.models.filter(x => !x.picked), acts = m ? m.acts : [], some = acts.filter(all), none = acts.filter(a => !all(a)),
      unnamed = some.some(a => a.unnamed), lost = (v.unknown || []).filter(k => k !== "clock");
    return `<div class="oc"><h3>Said and done</h3>
      <p>${v.on ? "" : "Switched off; these are the figures until then. "}${v.since ? `Since ${esc(when(v.since))}.` : "It begins with the next minute."} ${m ? `<b>${esc(name(m))}</b>, the picked model: ${esc(many(m.looks, "look", "looks") + tokens(m))}.` : v.since ? "No model is picked now." : ""}</p>
      ${v.behind ? `<p><span class="pill warn">behind</span> Last compared ${esc(when(v.seen))}. What was done since then is not in the figures.</p>` : ""}
      <p class="hint">Ten cases of an action are a first impression, twenty are enough to decide whether the Owner may do it alone one day. Only what a person decided is counted, yours and that of an agent that works for you. Advice that nobody followed is not in it, and it may have been wrong.</p>
      ${some.length ? `<table role="table"><thead role="rowgroup"><tr role="row"><th role="columnheader" scope="col">Action</th>${row(some[0]).map(([l]) => `<th role="columnheader" scope="col">${esc(l)}</th>`).join("")}</tr></thead><tbody role="rowgroup">${some.map(a =>
        `<tr role="row"><th role="rowheader" scope="row">${esc(a.says)}</th>${row(a).map(([l, t]) => `<td role="cell" data-l="${esc(l)}">${t}</td>`).join("")}</tr>`).join("")}</tbody></table>` : ""}
      ${unnamed ? `<p class="hint">"Without a name" was done on the command line, where nobody is named. The router cannot tell whether that was you, an agent that works for you, or a session of the coordinator itself.</p>` : ""}
      ${none.length ? `<p class="hint">Nothing yet: ${esc(none.map(a => a.says).join("; "))}.</p>` : ""}
      ${others.length ? `<div class="oc-small"><p>Other models, the newest first. Their figures are kept, and go on when one is picked again.</p><ul>${others.map(x => small(x, when)).join("")}</ul></div>` : ""}
      ${lost.length ? `<p class="hint">This coordinator does not report ${esc(lost.map(k => UNKNOWN[k] || k).join("; nor "))}.</p>` : ""}
      ${lost.length < (v.unknown || []).length ? `<p class="hint">The coordinator's clock is not the router's. Until a day after it is right again, what only the coordinator gives a time for cannot be told.</p>` : ""}
      ${v.before ? `<p class="hint">The way of counting was changed: ${esc(many(v.before, "case", "cases"))} from before ${v.before === 1 ? "is" : "are"} kept, and not in these figures.</p>` : ""}</div>`;
  };

  const OUT = {same: ["ok", "the same was done"], different: ["warn", "something else was done"], unsure: ["", "cannot be told"],
    itself: ["", "the coordinator did it by itself"], again: ["", "not counted again"],
    nobody: ["", "nobody did it"], open: ["info", "still open"]};
  const place = p => p === "?" ? ", to a place that is not clear" : p === "" ? ", on no slot" : p ? ` (${esc(p)})` : "";
  const caseHtml = (c, when) => {
    const [tone, text] = OUT[c.outcome] || OUT.open;
    const by = c.by || (c.side === "coordinator" ? "the coordinator" : "");
    return `<li><b>${c.vague ? `Not clear which${c.of ? `: "${esc(c.of)}"` : ""}` : esc(c.of || "The project")}</b>${place(c.place)}, said ${esc(when(c.said))}${c.looks > 1 ? `, in ${num(c.looks)} looks` : ""}
      <br><span class="pill ${tone}">${text}</span>${c.why ? ` ${esc(c.why)}.` : ""}${by && c.done ? ` <span class="hint" style="margin:0">By ${esc(by)}, ${esc(when(c.done))}</span>` : ""}</li>`;
  };
  // the cases behind the figures
  C.casesHtml = (v, when) => `<div class="oc"><h4 style="margin-top:14px">Said and done: the cases</h4>
    <p class="hint">A case is one action with one sprint or track in one situation, however many looks of one model spoke of it. It ends when it was done, when something else happened to that sprint, when the Owner named something else, or 24 hours after it was first said. Said again after that, it is a new case. "The same" is only what a person did, for certain after it had said so, with nothing else in between. Every doubt is "cannot be told" and is not counted, and so is what the coordinator did by itself. One act is counted once. "Compared so far" is the same and different together. "Not said" counts for the model that answered the last look before, or for the picked one when there was none. Two models that said the same have a case each.</p>
    ${v.models.filter(m => m.acts.some(a => a.cases.length)).map(m => `<p><b>${esc(name(m))}</b>${m.picked ? " (picked now)" : ""}</p>${m.acts.filter(a => a.cases.length).map(a => `<details><summary>${esc(a.says)}: ${a.cases.length < a.count + a.unsure + a.nobody + a.open ? `the newest ${num(a.cases.length)}` : many(a.cases.length, "case", "cases")}</summary><ul>${a.cases.map(c => caseHtml(c, when)).join("")}</ul></details>`).join("")}`).join("") || `<p class="hint">No case yet.</p>`}</div>`;
})();
