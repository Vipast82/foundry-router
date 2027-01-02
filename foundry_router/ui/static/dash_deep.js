/* The detail pages of the live dashboard (v0.181.408, docs/DASHBOARD.md): Engines (each model), Journey (one request from
   start to end) and Tools (who called what, by the hour). They stand in the dashboard's own grid with its buttons and
   colours, so everything works in every style and can be hidden and brought back the same way.

   What runs now comes from the dashboard's answer (d); the rest from dash_deep.py, read while the page is open: got[name] is
   {d: the answer or null, err, none: there is no such thing, at}. Every name that comes from data goes through esc().
   What the router does not know is said, or left out: nothing in here is guessed.
   No panel scrolls (v0.181.427): what has the class "it" is a row of its panel's list, and those that do not fit are opened
   in place with "N more" (dash.js). data-more="0": a heading, which is no row of its own. */
(function (root) {
"use strict";
const Dash = typeof module !== "undefined" && module.exports ? require("./dash.js") : root.Dash;
const {VIEWS, DEEP, BODY, go, doing, speedTip, stepsHtml, btn, none, bar, cols, num, pct, clock, many, adding, esc, fmtN, fmtMs, fmtDur} = Dash;
const last = s => String(s || "").split("/").pop();
const enc = encodeURIComponent;
const ago = (d, at) => at ? `${fmtDur(Math.max(0, d.ts - at))} ago` : "";
const secs = s => s < 59.5 ? fmtMs(s * 1000) : `${Math.floor(Math.round(s) / 60)} min ${Math.round(s) % 60} s`;
/* What is to be said instead of figures, or "" when there are some; and the note above figures that are not the newest. */
const missing = x => !x || !x.d ? none(x && x.err ? (x.none ? x.err : "Could not be read: " + x.err) : "Asking the router…") : "";
const old = x => x && x.d && x.err ? `<p class="d-err">Not read since ${clock(x.at / 1000)}: ${esc(x.err)}</p>` : "";
const facts = rows => `<dl class="d-facts">` + rows.filter(r => r && r[1] !== "" && r[1] != null).map(([k, v]) =>
  `<div><dt class="dim">${esc(k)}</dt><dd class="num">${esc(v)}</dd></div>`).join("") + "</dl>";

// ---- Engines -----------------------------------------------------------------------------------
const WHERE = {plan: "a subscription", own: "an own machine", paid: "paid by use"};
const MEAS = {write: ["Writing speed", "tokens a second"], read: ["Reading speed", "tokens a second"], first: ["Time until the first word", ""]};
const engKey = m => `${m.model}|${m.backend}`;
/* The models of this moment and of the day in one list, in the order the dashboard has them. */
function rooms(d, x) {
  const day = new Map(((x && x.d || {}).engines || []).map(e => [engKey(e), e])), out = [];
  for (const m of (d || {}).models || []) { out.push({...day.get(engKey(m)), ...m}); day.delete(engKey(m)); }
  for (const e of day.values()) out.push({now: null, live: 0, usual: null, ...e});
  return out;
}
const kv = (k, p, text, c) => `<div class="d-kv d-kw"><span class="dim">${esc(k)}</span>${p == null ? "<span></span>" : bar(p, c || "m")}<span class="num">${esc(text)}</span></div>`;
const DIAL_TIP = "All requests of this model together, over the last 5 seconds. The mark is the usual speed of one answer in the last 24 hours.";
function dialHtml(m) {                                   // half a circle; the mark is the usual speed
  const top = Math.max(m.usual || 0, m.now || 0) * 1.25 || 1, a = Math.PI * (1 - Math.min(1, (m.usual || 0) / top));
  const at = r => `${(50 + r * Math.cos(a)).toFixed(1)} ${(50 - r * Math.sin(a)).toFixed(1)}`;
  return `<svg class="d-dial" width="116" height="67" viewBox="0 0 100 58" role="img" aria-label="${m.now == null ? "no speed known" : fmtN(m.now) + " tokens a second"}${m.usual ? `, usually ${fmtN(m.usual)} per answer` : ""}"><title>${esc(DIAL_TIP)}</title>` +
    `<path d="M10 50a40 40 0 0 1 80 0"/><path class="on" pathLength="100" stroke-dasharray="${pct(100 * (m.now || 0) / top).toFixed(1)} 200" d="M10 50a40 40 0 0 1 80 0"/>` +
    (m.usual ? `<path class="us" d="M${at(33)}L${at(47)}"/>` : "") + `<text x="50" y="43" text-anchor="middle">${fmtN(m.now)}</text><text class="un" x="50" y="56" text-anchor="middle">tokens/s</text></svg>`;
}
function roomHtml(m, d, S) {
  const on = S.at.eng && S.at.eng.join("|") === engKey(m), runs = d.requests.filter(r => r.model === m.model && r.backend === m.backend);
  const eng = (d.engines || []).find(e => e.backend === m.backend) || {}, usual = m.usual ? `usually ${fmtN(m.usual)}/s per answer${m.measured ? "" : ", worked out"}` : "no usual speed yet";
  return `<article class="d-room it${on ? " on" : ""}"><div class="d-two d-to"><h4 class="cut">${go("open:engines:" + engKey(m), last(m.model))}</h4><span class="num dim">${m.calls ? many(m.calls, "answer") : ""}</span></div>` +
    `<p class="cut dim">${esc([WHERE[m.where], m.backend].filter(Boolean).join(", "))}</p><div class="d-rm">${dialHtml(m)}<div>` +
    (m.seats ? kv("Seats", 100 * (m.busy || 0) / m.seats, `${m.busy || 0} of ${m.seats}`) : "") +
    (m.longest ? kv("Longest prompt", m.room ? 100 * m.longest / m.room : null, fmtN(m.longest) + (m.room ? ` of ${fmtN(m.room)}` : "")) : "") +
    (m.asked ? kv("Read from memory", m.kept ? 100 * m.kept / m.asked : null, m.kept ? Math.round(100 * m.kept / m.asked) + "%" : "none told", "t") : "") +
    (num(eng.kv) ? kv("Memory for text", eng.kv, Math.round(eng.kv) + "%", "t") : "") + `</div></div><p class="cut dim">${esc(usual)}</p>` +
    (runs.length ? runs.slice(0, 4).map(r => { const [step, text, part] = doing(r);
      return `<div class="d-req d-to"><div class="d-two"><span class="cut">${r.id ? go("open:journey:" + r.id, r.persona || r.who || "?") : `<b>${esc(r.persona || r.who || "?")}</b>`}</span><span class="num"${speedTip(r)}>${esc(text)}</span></div>${stepsHtml(step, part)}</div>`; }).join("") +
      (runs.length > 4 ? `<p><button type="button" class="d-more" data-do="page:journey" aria-label="${runs.length - 4} more requests: see all of them">${runs.length - 4} more</button></p>` : "") : `<p class="dim">Nothing is running on it.</p>`) + "</article>";
}
DEEP["e-rooms"] = "Models and the services they run on";
DEEP["e-line"] = "One model over time";
BODY["e-rooms"] = (d, S, feed, got) => { const all = rooms(d, got.engines);
  return old(got.engines) + (all.length ? `<div class="d-rooms">${all.map(m => roomHtml(m, d, S)).join("")}</div>` : none(d.day ? "No model was used in the last 24 hours." : "The router is adding up the day.")) +
    `<p class="dim">Prompts and what was read from memory: the last 24 hours. No engine reports the memory of its graphics card.</p>`; };
const measOf = S => MEAS[S.at.meas] ? S.at.meas : "write", spanOf = S => S.at.span === 1440 ? 1440 : 30;
function lineHtml(x, k, span) {
  const v = x[k], have = v.filter(num), unit = k === "first" ? fmtMs : n => fmtN(n) + "/s", most = Math.max(...have, 1);
  if (!have.length) return none(x.ended.some(n => n) ? (k === "read" ? "Its service does not say how fast it reads." : "Its answers were not measured: they came in one piece.")
    : `No answer of it ended in the last ${span === 30 ? "30 minutes" : "24 hours"}.`);
  return `<div class="d-chart" role="img" aria-label="${esc(MEAS[k][0])}: ${unit(x.middle[k])} in the middle, ${unit(Math.min(...have))} at least, ${unit(most)} at most">` +
    v.map((n, i) => `<i><b class="num">${clock(x.from + i * x.step).slice(0, 5)}: ${num(n) ? unit(n) : "nothing measured"}${x.ended[i] ? `, ${many(x.ended[i], "answer")}` : ""}</b>${num(n) ? `<u style="height:${Math.max(2, 100 * n / most).toFixed(1)}%"></u>` : ""}</i>`).join("") +
    `<s style="--at:${(x.middle[k] / most).toFixed(3)}"></s></div><div class="d-two d-ax dim"><span>${span === 30 ? "30 minutes" : "24 hours"} ago</span>` +
    `<span><b class="num">${unit(x.middle[k])}</b> in the middle, <b class="num">${unit(most)}</b> at most</span><span>now</span></div>`;
}
BODY["e-line"] = (d, S, feed, got) => { const [m, b] = S.at.eng || ["", ""], k = measOf(S), span = spanOf(S), x = got.engine;
  if (!m) return none("No model was used in the last 24 hours.");
  return `<div class="d-two d-wr"><span class="cut"><b>${esc(m)}</b> <span class="dim">${esc(b)}</span></span><span class="d-row">` +
    Object.keys(MEAS).map(q => btn("meas:" + q, MEAS[q][0], {cls: "sm", on: k === q})).join("") + `<span class="d-gap"></span>` +
    btn("span:30", "30 minutes", {cls: "sm", on: span === 30}) + btn("span:1440", "24 hours", {cls: "sm", on: span === 1440}) + "</span></div>" +
    old(x) + (missing(x) || lineHtml(x.d, k, span) + (x.d.cut ? `<p class="dim">Only its newest 4000 answers are in here.</p>` : "")); };
VIEWS.engines = {name: "Engines", say: "Each model: what it works on, how fast it is and how full", panels: [["e-rooms", 12, 0], ["e-line", 12, 0]],
  open(at, arg) { const i = arg.lastIndexOf("|"); return {...at, eng: i < 0 ? [arg, ""] : [arg.slice(0, i), arg.slice(i + 1)]}; },
  key: at => at.eng ? at.eng.join("|") : "",
  first(S, got, d) { const e = S.at.eng, all = rooms(d, got.engines);        // the map knows the model and not its service
    const m = !e ? all[0] : e[1] ? null : all.find(x => x.model === e[0] && x.backend);
    return m && (!e || m.backend) ? {...S.at, eng: [m.model, m.backend]} : null; },
  asks: S => [["engines", "dash/engines", 15], ...(S.at.eng ? [["engine", `dash/engine?model=${enc(S.at.eng[0])}&backend=${enc(S.at.eng[1])}&minutes=${spanOf(S)}`, spanOf(S) === 30 ? 10 : 60]] : [])],
  act(S, what, arg) {
    if (what === "meas" && MEAS[arg]) return {...S, at: {...S.at, meas: arg}};
    if (what === "span" && (arg === "30" || arg === "1440")) return {...S, at: {...S.at, span: +arg}};
    return null; }};

// ---- Journey -----------------------------------------------------------------------------------
const PLAY = 12;                                          // a whole journey is played in at most so many seconds
const END = {ok: "", error: "failed", timeout: "timed out", cancelled: "stopped by the program"};
const REF = {books: "Reference books", web: "Web pages", media: "Media made"};
const NOT = {refused: ["refused", "A limit of the router kept this model from being asked."], queued: ["not started", "The request was stopped while it waited for a seat."],
  stopped: ["stopped", "The request was stopped before this answer was complete. What had been written by then was not recorded."],
  unreached: ["not reached", "The model was not asked, or did not take the request."], failed: ["failed", "This try brought no complete answer."]};
/* Everything about one step in words: {name, k: its colour, say, facts}. */
function stepSay(s) {
  const long = secs(s.b - s.a), run = s.live ? " so far" : "";
  if (s.k === "prep") return {name: "Prepared by the router", k: "n", say: "The router chose the model and put together what it is sent.",
    facts: [["Took", long], ["Learned rules added", s.rules || ""], ["Past work added", s.past ? many(s.past, "piece") : ""]]};
  if (s.k === "end") return s.known ? {name: "Finished by the router", k: "n", say: "After the last step: checks and records.", facts: [["Took", long]]}
    : {name: "Not recorded", k: "n", say: "What happened in this time was not written down.", facts: [["Took", long]]};
  if (s.k === "failed") return {name: `${last(s.model)}: ${(NOT[s.how] || NOT.failed)[0]}`, k: "n", bad: s.how !== "stopped" && s.how !== "queued", say: (NOT[s.how] || NOT.failed)[1], facts: [["Service", s.backend], ["Took", long], ["Why", s.why]]};
  if (s.k === "helper") return {name: `Helper: ${last(s.model)}`, k: "n", bad: s.ok === false, say: "A helper model worked for the router.",
    facts: [["For", s.purpose], ["Took", long + run], ["Read", num(s.prompt) ? many(s.prompt, "token") : ""], ["Wrote", num(s.written) ? many(s.written, "token") : ""]]};
  if (s.k === "tool") return {name: `${s.tool}, ${s.server}`, k: s.ref ? "r" : "t", bad: s.ok === false, say: s.live ? `The tool runs on ${s.server}.` : s.ok ? `The tool ran on ${s.server} and its answer went to the model.` : `The tool on ${s.server} ${s.late ? "did not answer in time" : "failed"}.`,
    facts: [["Took", long + run], ["Brought", REF[s.ref] || ""], ["Size of its answer", s.brought ? "about " + many(s.brought, "token") : ""], ["Tries", s.tries > 1 ? String(s.tries) : ""], ["Why", s.why]]};
  if (s.live) { const text = doing({...s, s: s.b - s.a})[1];
    return {name: last(s.model), k: "m", say: `Now: ${text}.`, facts: [["Service", s.backend], ["So far", long], ["Prompt", s.to_read ? many(s.to_read, "token") : ""], ["Written", s.written == null ? "" : many(s.written, "token")]]}; }
  const wait = s.sent - s.a, begin = s.loaded == null ? s.sent : s.loaded;
  return {name: last(s.model), k: "m", say: s.word == null ? "The answer came in one piece: when its first word was there is not known." : "The model read its prompt and wrote an answer.",
    facts: [["Service", s.backend], ["Took", long], ["Waited for a seat", wait >= .05 ? secs(wait) : ""], ["Loading the model", s.loaded == null ? "" : secs(s.loaded - s.sent)],
      ["Reading, to the first word", s.word == null ? "" : secs(s.word - begin)], ["Writing", s.word == null ? "" : secs(s.b - s.word)], ["Prompt", num(s.prompt) ? many(s.prompt, "token") : ""],
      ["Of it read from memory", s.kept ? many(s.kept, "token") : ""], ["Written", num(s.written) ? many(s.written, "token") : ""], ["Of it thinking", s.thought ? many(s.thought, "token") : ""],
      ["Speed", num(s.tps) ? `${fmtN(s.tps)}/s${s.counted ? "" : ", worked out"}` : ""], ["Ended with", s.finish]]};
}
/* The parts of a step's bar: [from, to, class]. */
function parts(s) {
  if (s.k !== "call" || s.live) return [[s.a, s.b, s.live && /waiting/.test(s.phase || "") ? "wt" : s.live && /reading/.test(s.phase || "") ? "rd" : "wr"]];
  const p = [[s.a, s.sent, "wt"], [s.sent, s.loaded == null ? s.sent : s.loaded, "wt"], [s.loaded == null ? s.sent : s.loaded, s.word == null ? s.sent : s.word, "rd"]];
  return [...p.filter(q => q[1] > q[0]), [s.word == null ? Math.max(s.sent, s.loaded || 0) : s.word, s.b, "wr"]];
}
/* A step is chosen by its place after the preparation: that one can come first when the request ends. */
const lead = J => J.steps.length && J.steps[0].k === "prep" ? 1 : 0;
const before = J => J.before || 0;                          // of one that runs the router sends the last steps only
const chosen = (S, J) => { const i = S.at.step + lead(J) - before(J); if (num(S.at.step) && J.steps[i]) return i;
  const live = J.steps.findIndex(s => s.live), call = J.steps.findIndex(s => s.k === "call"); return live >= 0 ? live : Math.max(0, call); };
function pickHtml(id, name, right, under, on, bad) {
  return `<div class="d-pick it d-to${on ? " on" : ""}"><div class="d-two"><span class="cut">${go("open:journey:" + id, name)}</span><span class="num ${bad ? "d-bad" : "dim"}">${esc(right)}</span></div><div class="cut dim">${esc(under)}</div></div>`;
}
DEEP["j-list"] = "Requests";
DEEP["j-steps"] = "From question to answer";
DEEP["j-one"] = "The chosen step";
DEEP["j-read"] = "What the model read and wrote";
BODY["j-list"] = (d, S, feed, got) => { const x = got.requests, seen = new Set(), run = d.requests.filter(r => r.id && !seen.has(r.id) && seen.add(r.id));
  const done = ((x && x.d || {}).ended || []).filter(r => !seen.has(r.id));
  return old(x) + (run.length ? `<h4 class="it" data-more="0">Running now</h4>` + run.map(r => pickHtml(r.id, r.persona || r.who || "?", doing(r)[1], `${last(r.model)}, for ${r.who || "?"}`, S.at.req === r.id)).join("") : "") +
    (done.length ? `<h4 class="it" data-more="0">Ended</h4>` + done.map(r => pickHtml(r.id, r.persona || r.who, r.ok ? fmtMs(r.ms) : END[r.end] || r.end, `${ago(d, r.at)}, ${last(r.model) || "no model"}`, S.at.req === r.id, !r.ok)).join("") : "") +
    (run.length || done.length ? "" : missing(x) || none("No request was recorded yet.")); };
BODY["j-steps"] = (d, S, feed, got) => { const x = got.journey;
  if (!S.at.req) return none(got.requests && got.requests.d ? "No request to show." : "Asking the router…");
  const no = missing(x); if (no) return no;
  const J = x.d, T = Math.max(J.s, .001), at = v => (100 * v / T).toFixed(2), sel = chosen(S, J);
  const bars = s => parts(s).map(([a, b, c]) => `<i class="${c}" style="left:${at(a)}%;width:max(2px,${at(Math.max(0, b - a))}%)"></i>`).join("");
  return old(x) + `<div class="d-two d-wr"><span class="cut"><b>${esc(J.persona || J.who || "A request")}</b> <span class="dim">${esc([J.persona ? "for " + J.who : "", J.model, "started " + clock(J.at)].filter(Boolean).join(", "))}</span></span>` +
    `<span class="num${J.end === "error" || J.end === "timeout" ? " d-bad" : ""}">${J.live ? "runs for " + secs(J.s) : `${esc(END[J.end] === undefined ? J.end || "its end is not recorded" : END[J.end] || "done")}, ${secs(J.s)}`}</span></div>` +
    (J.why ? `<p class="d-err">${esc(J.why)}</p>` : "") +
    (J.live ? "" : `<div class="d-play">${btn("play", "Play", {cls: "sm j-play"})}<input id="d-time" type="range" min="0" max="1000" value="1000" aria-label="Time in this request"><span class="num j-now">${secs(J.s)}</span></div>`) +
    `<div class="d-rows${J.live ? " tail" : ""}">` + J.steps.map((s, i) => { const w = stepSay(s);
      return `<button type="button" class="d-step it k-${w.k}" data-do="step:${i - lead(J) + before(J)}" data-a="${s.a}" data-b="${s.b}" aria-pressed="${i === sel}"><span class="cut">${w.bad ? `<i class="dot is-bad"></i> ` : ""}${esc(w.name)}</span>` +
        `<span class="d-track"><span class="gh">${bars(s)}</span><span class="fl">${bars(s)}</span></span><span class="num ${w.bad ? "d-bad" : ""}">${secs(s.b - s.a)}</span></button>`; }).join("") + "</div>" +
    (before(J) ? `<p class="dim">While it runs only its last ${J.steps.length} steps are in here; ${fmtN(before(J))} came before them.</p>` : "") +
    (J.more ? `<p class="dim">Only its first ${J.steps.length} steps are in here; it had ${J.more} more.</p>` : "") +
    `<p class="d-leg dim"><span class="k-m"><i class="wt"></i>waiting</span><span class="k-m"><i class="rd"></i>reading</span><span class="k-m"><i class="wr"></i>writing</span><span class="k-t"><i class="wr"></i>tool</span><span class="k-r"><i class="wr"></i>reference data</span><span class="k-n"><i class="wr"></i>router and helpers</span></p>` +
    `<p class="dim">Tools that a program runs by itself are not in here: the router does not know for which request they were.</p>`; };
BODY["j-one"] = (d, S, feed, got) => { const x = got.journey, J = (x || {}).d;
  if (!J || !J.steps.length) return none(J ? "Nothing of it was written down." : "Choose a request.");
  const s = J.steps[chosen(S, J)], w = stepSay(s);
  return `<div><p><b class="${w.bad ? "d-bad" : ""}">${esc(w.name)}</b> <span class="dim">from ${secs(s.a)}</span></p><p>${esc(w.say)}</p></div>` + facts(w.facts); };
BODY["j-read"] = (d, S, feed, got) => { const J = ((got.journey || {}).d || {});
  const calls = (J.steps || []).filter(s => s.k === "call" && !s.live && num(s.prompt)), tools = (J.steps || []).filter(s => s.k === "tool" && s.brought), most = Math.max(1, ...calls.map(s => s.prompt + (s.written || 0)));
  if (!calls.length) return none(J.live ? "Counted when an answer ends." : J.steps ? "No answer of it was counted." : "Choose a request.");
  const w = v => (100 * v / most).toFixed(1);
  return `<div class="d-sheets">` + calls.map((s, i) => { const kept = Math.min(s.kept || 0, s.prompt), fresh = s.prompt - kept;
    return `<div class="it"><div class="d-two"><span class="cut">${i + 1}. ${esc(last(s.model))}</span><span class="num">${fmtN(s.prompt)} read, ${fmtN(s.written)} written</span></div>` +
      `<span class="d-sheet" role="img" aria-label="${fmtN(kept)} from memory, ${fmtN(fresh)} new, ${fmtN(s.written)} written"><i class="kp" style="width:${w(kept)}%"></i><i class="nw" style="width:${w(fresh)}%"></i><i class="wn" style="width:${w(s.written || 0)}%"></i></span></div>`; }).join("") + "</div>" +
    `<p class="d-leg dim"><span><i class="kp"></i>from memory</span><span><i class="nw"></i>read new</span><span><i class="wn"></i>written</span></p>` +
    (tools.length ? `<p class="dim">Its tools brought about ${many(tools.reduce((n, s) => n + s.brought, 0), "token")} back.</p>` : "") +
    `<p class="dim">Which part of a prompt is instructions, chat or web pages is not recorded.</p>`; };
VIEWS.journey = {name: "Journey", say: "One request from the question to the answer", panels: [["j-list", 3, 0], ["j-steps", 9, 0], ["j-one", 5, 0], ["j-read", 4, 0]],
  open: (at, arg) => at.req === arg ? at : {...at, req: arg, step: null, t: null, play: false},
  key: at => at.req || "",
  first(S, got, d) { if (S.at.req) return null;
    const r = ((d || {}).requests || []).find(q => q.id) || (((got.requests || {}).d || {}).ended || [])[0];
    return r ? VIEWS.journey.open(S.at, r.id) : null; },
  asks(S, got) { const x = got.journey, J = x && x.d; return [["requests", "dash/requests", 4], ...(S.at.req ? [["journey", "dash/journey?id=" + enc(S.at.req), J && !J.live && J.id === S.at.req ? 3600 : x && x.none ? 15 : 1.5]] : [])]; },
  act(S, what, arg) {
    if (what === "step") return {...S, at: {...S.at, step: +arg}};
    if (what === "play") { const on = !S.at.play;       // while it plays all its steps are to be seen
      return {...S, all: on && !S.all.includes("j-steps") ? [...S.all, "j-steps"] : S.all, at: {...S.at, play: on, t: on && S.at.t == null ? 0 : S.at.t}}; }
    return null; },
  /* The time that is shown: kept out of the HTML, so that the slider stays the same one while it moves. t is null at the end. */
  paint(G) {
    const J = (G.got.journey || {}).d, box = G.root.querySelector(".d-rows");
    if (!J || !box) return;
    const at = G.S.at, t = J.live || at.t == null ? J.s : at.t, set = (e, v) => { if (e && e.textContent !== v) e.textContent = v; };
    box.style.setProperty("--cut", (J.s ? 100 - 100 * t / J.s : 0).toFixed(2) + "%");
    for (const e of box.querySelectorAll(".d-step")) e.classList.toggle("on", at.t != null && +e.dataset.a <= t && t < +e.dataset.b);
    set(G.root.querySelector(".j-play"), at.play ? "Pause" : "Play");
    set(G.root.querySelector(".j-now"), at.t == null ? secs(J.s) : `${secs(t)} of ${secs(J.s)}`);
    const r = G.root.querySelector("#d-time"), v = String(Math.round(1000 * t / (J.s || 1)));
    if (r && r.value !== v) r.value = v;
    if (r) r.setAttribute("aria-valuetext", secs(t));
  },
  input(G, e) { const J = (G.got.journey || {}).d; if (!J || e.target.id !== "d-time") return;
    G.S = {...G.S, at: {...G.S.at, play: false, t: +e.target.value >= 1000 ? null : J.s * e.target.value / 1000}}; VIEWS.journey.paint(G); },
  tick(G, dt) { const at = G.S.at, J = (G.got.journey || {}).d; if (!at.play || !J) return;
    const t = (at.t || 0) + dt * Math.max(1, J.s / PLAY);
    G.S = {...G.S, at: t >= J.s ? {...at, play: false, t: null} : {...at, t}}; VIEWS.journey.paint(G); }};

// ---- Tools -------------------------------------------------------------------------------------
const hourSay = (a, one) => one ? `${clock(a).slice(0, 5)} to ${clock(a + 3600).slice(0, 5)}` : "the last 24 hours";
const REFSAY = {rules: "Taught by the reviews", past: "Earlier work that fits", web: "Pages and search results", books: "Documentation", media: "Pictures, sound and models"};
DEEP["t-hours"] = "Tool servers by the hour";
DEEP["t-who"] = "Who called it";
DEEP["t-refs"] = "Reference data the answers were built on";
BODY["t-hours"] = (d, S, feed, got) => { const x = got.tools, no = missing(x); if (no) return no;
  const X = x.d, quiet = X.quiet.length ? `<p class="dim">Not called: ${esc(X.quiet.join(", "))}.</p>` : "";
  if (!X.servers.length) return none("No tool was called in the last 24 hours.") + quiet;
  return old(x) + `<div class="d-serv dim"><span></span><span class="d-two"><span>${clock(X.from).slice(0, 5)}</span><span>now</span></span><span>calls</span><span>time</span><span>failed</span></div>` +
    X.servers.map(s => { const most = Math.max(1, ...s.hours), here = S.at.server === s.name, sel = here && S.at.hour != null ? (S.at.hour - X.from) / 3600 : -1;
      const stop = sel >= 0 && sel < 24 ? sel : Math.max(0, s.hours.reduce((k, n, i) => n ? i : k, 0));      // one stop of the Tab key per server; the arrow keys go on from there
      return `<div class="d-serv it${here ? " on" : ""}"><span class="cut">${go("open:tools:" + s.name, s.name)}</span><span class="d-hours" role="group" aria-label="${esc(s.name)} by the hour">` + s.hours.map((n, i) => {
        const a = X.from + i * 3600, say = `${hourSay(a, true)}: ${n ? many(n, "call") : "no call"}${s.failed[i] ? `, ${s.failed[i]} failed` : ""}`;
        return `<button type="button" data-do="${esc(`hour:${a}|${s.name}`)}" tabindex="${i === stop ? 0 : -1}" aria-pressed="${i === sel}" aria-label="${esc(say)}" title="${esc(say)}" class="${n ? "k-t" : ""}${s.failed[i] ? " bad" : ""}"><i style="opacity:${n ? (.3 + .7 * n / most).toFixed(2) : 1}"></i></button>`; }).join("") +
        `</span><span class="num">${fmtN(s.n)}</span><span class="num dim">${fmtMs(s.ms)}</span><span class="num ${s.bad ? "d-bad" : "dim"}">${fmtN(s.bad)}</span></div>`; }).join("") +
    (X.more ? `<p class="dim">Only the ${X.servers.length} most used are in here; ${X.more} more were called.</p>` : "") + quiet + `<p class="dim">Stronger colour: more calls. A marked corner: one of them failed.</p>`; };
BODY["t-who"] = (d, S, feed, got) => { const x = got.calls, at = S.at;
  if (!at.server) return none("No tool was called in the last 24 hours.");
  const one = at.hour != null, top = `<div class="d-two d-wr"><span class="cut"><b>${esc(at.server)}</b> <span class="dim">${hourSay(at.hour, one)}</span></span>${one ? btn("hourall", "All 24 hours", {cls: "sm"}) : ""}</div>`;
  const no = missing(x); if (no) return top + no;
  const X = x.d;
  if (!X.n) return top + none(one ? "It was not called in this hour." : "It was not called in the last 24 hours.");
  return top + old(x) + `<div class="d-uses">` + X.tools.map(([t, n, bad, ms]) => `<div class="it"><span class="cut">${esc(t)}</span>${bar(100 * n / X.tools[0][1], "t")}<span class="num">${many(n, "call")}, ${fmtMs(ms)}${bad ? `, <span class="d-bad">${fmtN(bad)} failed</span>` : ""}</span></div>`).join("") + "</div>" +
    `<h4 class="it" data-more="0">${X.calls.length < X.n ? `The newest ${X.calls.length} of ${fmtN(X.n)} calls` : "The calls"}</h4>` + X.calls.map(c => `<div class="d-use it${c.req ? " d-to" : ""}"><span class="num dim">${clock(c.at)}</span><span class="cut">${c.req ? go("open:journey:" + c.req, c.who) : `<b>${esc(c.who)}</b>`} <span class="dim">${esc(c.tool)}</span></span>` +
      `<span class="num ${c.ok ? "dim" : "d-bad"}">${c.ok ? fmtMs(c.ms) : c.late ? "too late" : "failed"}</span>${c.ok || !c.why ? "" : `<span class="d-why dim cut" title="${esc(c.why)}">${esc(c.why)}</span>`}</div>`).join("") +
    `<p class="dim">A name that can be clicked leads to its request. For a program's own calls the router does not know the request.</p>`; };
BODY["t-refs"] = (d, S, feed, got) => { const x = got.tools, no = missing(x); if (no) return no;
  return old(x) + `<div class="d-kinds">` + x.d.kinds.map(([k, name, n, h, at, talks]) => { const u = x.d.refs[k];
    return `<article class="d-room"><div class="d-two"><h4 class="cut">${esc(name)}</h4><b class="num big">${fmtN(n)}</b></div><p class="dim d-wrap">${esc(REFSAY[k] || "")}${talks ? `, ${many(n, "call")} in ${many(talks, "conversation")}` : ""}</p>${h.length ? cols(h, "r", "Uses by the hour, last 24 hours") : ""}` +
      `<p class="cut" title="${esc(u ? `${u.who}: ${u.how}` : "")}">${u ? `<b>${esc(u.who)}</b>, ${ago(d, u.at)}` : `<span class="dim">${n ? at ? "last " + ago(d, at) : "" : n === 0 ? "Not used in the last 24 hours" : adding}</span>`}</p><p class="d-wrap dim">${esc(u ? u.how : "")}</p></article>`; }).join("") + "</div>"; };
VIEWS.tools = {name: "Tools", say: "Each tool server: who called it, how long it took, what failed", panels: [["t-hours", 8, 0], ["t-who", 4, 0], ["t-refs", 12, 0]],
  open: (at, arg) => ({...at, server: arg, hour: null}),
  key: at => at.server || "",
  first(S, got) { const s = (((got.tools || {}).d || {}).servers || [])[0]; return S.at.server || !s ? null : VIEWS.tools.open(S.at, s.name); },
  asks: S => [["tools", "dash/tools", 10], ...(S.at.server ? [["calls", `dash/calls?server=${enc(S.at.server)}${S.at.hour == null ? "" : "&hour=" + S.at.hour}`, 10]] : [])],
  act(S, what, arg) {
    if (what === "hourall") return {...S, at: {...S.at, hour: null}};
    if (what !== "hour") return null;
    const i = arg.indexOf("|"), at = {...S.at, server: arg.slice(i + 1), hour: +arg.slice(0, i)};
    return {...S, at: at.server === S.at.server && at.hour === S.at.hour ? {...at, hour: null} : at}; },
  keydown(G, e) { const d = {ArrowLeft: -1, ArrowRight: 1}[e.key], b = d && e.target.closest && e.target.closest(".d-hours button"); if (!b) return;
    const all = [...b.parentNode.children], n = all[all.indexOf(b) + d]; if (n) { e.preventDefault(); n.focus(); } }};

if (typeof module !== "undefined" && module.exports) module.exports = Dash;
})(typeof window === "undefined" ? globalThis : window);
