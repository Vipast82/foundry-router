"""v0.181.372: what a person types, picks and edits in the pages survives the page's own redraws
and slow saves. Run in node against the pages' own code, on a small stand-in for the DOM."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
STATIC = Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "static"
CONTROL = (STATIC / "control.html").read_text(encoding="utf-8")
AUTO = (STATIC / "automation.html").read_text(encoding="utf-8")

# elements with attributes, the selectors these functions use, radio groups, focus and caret
DOM = r"""
const un = s => s.replace(/&#(\d+);/g, (m, n) => String.fromCharCode(+n));
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => "&#" + c.charCodeAt(0) + ";");
const document = {activeElement: null, on: {}, addEventListener(n, f) { this.on[n] = f; }};
class El {
  constructor(tag, attrs, text, root) {
    this.tagName = tag.toUpperCase(); this.attrs = attrs; this.root = root; this.h = {}; this.dataset = {};
    for (const k in attrs) if (k.startsWith("data-")) this.dataset[k.slice(5)] = attrs[k];
    this.id = attrs.id || ""; this.name = attrs.name || ""; this.type = attrs.type || "";
    this.disabled = "disabled" in attrs;
    this.value = this.defaultValue = this.tagName === "TEXTAREA" ? un(text) : attrs.value || "";
    this._c = this.defaultChecked = "checked" in attrs; this.selectionStart = this.selectionEnd = 0; this.style = {};
    this.classList = {toggle() {}, contains: () => false};
  }
  get checked() { return this._c; }
  set checked(v) { if (v && this.type === "radio") for (const o of this.root.els) if (o.name === this.name) o._c = false; this._c = v; }
  matches(sel) { return sel.split(",").some(s => one(this, s.trim())); }
  addEventListener(n, f) { this.h[n] = f; }
  focus() { document.activeElement = this; }
  setSelectionRange(a, b) { this.selectionStart = a; this.selectionEnd = b; }
  type_(t) { this.value = t; this.setSelectionRange(t.length, t.length); this.focus(); if (this.h.input) this.h.input(); if (this.oninput) this.oninput(); }
  pick() { this.checked = true; this.focus(); if (this.onchange) this.onchange(); }
}
function one(el, s) {
  s = s.split(" ").pop();
  const nots = []; s = s.replace(/:not\(([^)]*)\)/g, (m, x) => { nots.push(x); return ""; });
  if (nots.some(x => one(el, x))) return false;
  if (s.endsWith(":checked")) { if (!el.checked) return false; s = s.slice(0, -8); }
  const m = /^([a-z]*)(?:#([\w-]+))?((?:\[[^\]]+\])*)$/.exec(s); if (!m) return false;
  if (m[1] && el.tagName !== m[1].toUpperCase()) return false;
  if (m[2] && el.id !== m[2]) return false;
  return [...m[3].matchAll(/\[([\w-]+)(?:=([^\]]+))?\]/g)].every(([, k, v]) => v === undefined ? k in el.attrs : el.attrs[k] === v.replace(/"/g, ""));
}
class Root {
  constructor() { this.els = []; this.draws = 0; this.style = {}; this.scrollTop = 0; this.classList = {toggle() {}, contains: () => false}; }
  set innerHTML(h) {
    this.draws++; if (this.els.includes(document.activeElement)) document.activeElement = null;
    this.els = [...h.matchAll(/<(textarea|input|select|button|div|details|form)\b((?:\s+[\w-]+(?:="[^"]*")?)*)\s*>([^<]*)/g)].map(([, t, a, text]) =>
      new El(t, Object.fromEntries([...a.matchAll(/([\w-]+)(?:="([^"]*)")?/g)].map(x => [x[1], un(x[2] || "")])), text, this)); }
  contains(e) { return this.els.includes(e); }
  querySelectorAll(s) { return this.els.filter(e => e.matches(s)); }
  querySelector(s) { return this.querySelectorAll(s)[0] || null; }
}
"""


def _cut(src, start, end):
    i = src.index(start)
    return src[i:src.index(end, i)]


def _js(tmp_path, body):
    f = tmp_path / "t.js"
    f.write_text(DOM + body, encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:3000]
    return json.loads(r.stdout.strip().splitlines()[-1])


FORMS = _cut(CONTROL, "/* ======================================================================== redraws and forms */",
             "const STEPS = [")
COMPOSER = FORMS + r"""
const box = new Root(), sent = [], saved = {}; let timers = [], refuse = false;
const setTimeout = (f, ms) => { const t = {f}; timers.push(t); return t; }, clearTimeout = t => { timers = timers.filter(x => x !== t); };
const tick = () => { const t = timers; timers = []; t.forEach(x => x.f()); };
const $ = s => s === "#composer" ? box : box.querySelector(s), $$ = s => box.querySelectorAll(s);
const POPOUT = "", P = {composerCollapsed: false}, savePrefs = () => {}, confirm = () => true, toast = () => ({querySelector: () => null});
const taskKey = (a, b) => a + "/" + b, tdata = t => (t || {}).data || {}, curTask = () => S.tasks.get(taskKey(S.project, S.task));
const short = String, md = String, tsText = String, relAge = String, rel = String, sessionLabel = () => "s", statusPill = () => "", sitPill = () => "", stateCls = () => "", NA = () => "", highlight = String, uid = () => "u", paneById = () => null, nowS = () => 0, fmtN = String;
const S = {project: "g", task: "T1", composerMode: "instruction", drafts: {}, idem: {}, actions: new Map(), pending: new Map(), panes: [], sessions: new Map([["ses", {status: "busy"}]]),
  tasks: new Map([["g/T1", {project_id: "g", task_id: "T1", state: "IMPLEMENTING", data: {session_id: "ses"}}], ["g/T2", {project_id: "g", task_id: "T2", state: "IMPLEMENTING", data: {}}]])};
renderComposerStatus = () => {};
function onActionUpdate() {}
async function api(p, o) { if (p === "drafts") { saved[o.body.target] = o.body.text; return {}; }
  if (refuse) throw new Error("no"); sent.push(o.body); return {action_id: "a" + sent.length, ...o.body}; }
const settle = async () => { for (let i = 0; i < 20; i++) await null; };
"""


def _composer(tmp_path, body):
    return _js(tmp_path, "let renderComposerStatus;\n" + COMPOSER + "(async () => {\n" + body + "\n})();\n")


def test_pause_and_steer_stays_chosen_when_the_page_redraws(tmp_path):
    out = _composer(tmp_path, """
renderComposer(true);
$("#ins-text").type_("stop now, the save is broken");
$("input[name=ins-del][value=pause_and_steer]").pick();
const scope = $("#ins-scope"); scope.checked = true; scope.focus();      // focus on the checkbox: no text guard
const draws = box.draws; renderComposer(); renderComposer(true);          // a task event, then a forced one
const o = {draws: box.draws - draws, text: $("#ins-text").value, del: $("input[name=ins-del]:checked").value, scope: $("#ins-scope").checked,
           focus: document.activeElement === $("#ins-scope"), says: $("#ins-explain").textContent};
await sendInstruction(); await settle();
o.sent = sent[0]; o.after = [$("#ins-text").value, $("input[name=ins-del]:checked").value, $("#ins-scope").checked];
$("#ins-text").type_("for T1"); S.task = "T2"; renderComposer(true);
o.other = $("#ins-text").value; S.task = "T1"; renderComposer(true); o.back = $("#ins-text").value;
console.log(JSON.stringify(o));""")
    assert out["draws"] == 2 and out["text"] == "stop now, the save is broken"
    assert out["del"] == "pause_and_steer" and out["scope"] is True and out["focus"] is True
    assert "pauses the task" in out["says"]
    assert (out["sent"]["delivery"], out["sent"]["scope"]) == ("pause_and_steer", "session")
    assert out["after"] == ["", "next_session", False]                    # the next one starts clean
    assert out["other"] == "" and out["back"] == "for T1"


ASK = """
S.composerMode = "answer"; S.pending.set("r1", {request_id: "r1", project_id: "g", task_id: "T1", session_id: "ses", status: "open", kind: "question",
  data: {questions: [{question: "Which?", options: [{label: "A"}, {label: "B"}]}, {question: "And?", options: [{label: "C"}], multiple: true}]}});
renderComposer(true);
"""


def test_an_answer_and_its_options_survive_a_redraw_and_a_reload(tmp_path):
    out = _composer(tmp_path, ASK + """
$("#q0-txt").type_("because"); $("#q1-txt").type_("also");            // two fields within the 1.2 s
$("input[name=q0][value=B]").pick(); $("input[name=q1][value=C]").pick();
renderComposer(); tick();
const o = {texts: [$("#q0-txt").value, $("#q1-txt").value], picked: $$("input[name=q0]:checked").map(x => x.value).concat($$("input[name=q1]:checked").map(x => x.value)), saved: {...saved}};
S.drafts = {...saved}; box._form = ""; renderComposer(true);              // a reload: only the stored drafts
o.reload = [$("#q0-txt").value, $("#q1-txt").value];
$("input[name=q0][value=A]").pick(); $("input[name=q1][value=C]").pick();
refuse = true; await sendAnswer(); await settle(); o.kept = $("#q0-txt").value;
refuse = false; await sendAnswer(); await settle(); tick(); o.sent = sent[0].answers; o.cleared = saved; o.empty = $("#q0-txt").value;
console.log(JSON.stringify(o));""")
    assert out["texts"] == ["because", "also"] and out["picked"] == ["B", "C"]
    assert out["saved"] == {"answer:r1:0": "because", "answer:r1:1": "also"}
    assert out["reload"] == ["because", "also"] and out["kept"] == "because"
    assert out["sent"] == [["A", "because"], ["C", "also"]]
    assert out["cleared"] == {"answer:r1:0": "", "answer:r1:1": ""} and out["empty"] == ""


INSPECTOR = (_cut(CONTROL, "let inspTimer = null;", "function focusedSession()") + "\n"
             + _cut(CONTROL, "function renderInspector(", "function kv(") + "\n"
             + _cut(CONTROL, "function renderFloatSections(", 'addEventListener("resize"') + "\n"
             + _cut(CONTROL, "const TYPING", "/* ====="))


def test_the_inspector_waits_while_someone_types(tmp_path):
    out = _js(tmp_path, """
let timers = [];
const setTimeout = f => { timers.push(f); return f; }, clearTimeout = f => { timers = timers.filter(x => x !== f); };
const tick = () => { const t = timers; timers = []; t.forEach(f => f()); };
const el = new Root(), fw = new Root(), $ = s => s === "#inspector" ? el : null, POPOUT = "";
const S = {decDrafts: {}, focused: "main", panes: []}, SECTIONS = ["decisions"], SECTION_HELP = {}, SECTION_TITLES = {decisions: "D", search: "S"};
const P = {sidebar: {order: ["decisions"], hidden: [], collapsed: []}}, savePrefs = () => {}, short = String, isPopped = () => false, focusedSession = () => null;
const floatedSections = () => ["search"], floatWin = () => ({querySelector: () => fw}), popout = () => {}, floatSection = () => {}, dockFloat = () => {}, layout = () => {};
let n = 0;
const SECTION_RENDER = {decisions: () => `<textarea data-danswer="7">${esc(S.decDrafts[7] || "")}</textarea><input data-dnote="7" value="${++n}">`, search: () => `<input type="search" id="sq" value="${esc(S.q || "")}">`};
const SECTION_WIRE = {search: sec => {}};
""" + INSPECTOR + """
renderInspector();
const f = () => el.querySelector("[data-danswer]");
f().type_("take the second"); S.decDrafts[7] = f().value; const same = f();
let draws = el.draws; scheduleInspector(); tick(); scheduleInspector(); tick();
const o = {draws: el.draws - draws, same: f() === same && document.activeElement === same, floats: fw.draws};
same.setSelectionRange(4, 7); renderInspector();                          // asked for by the person: drawn, cursor kept
o.forced = el.draws - draws; o.caret = [document.activeElement === f(), f().selectionStart, f().selectionEnd, f().value];
scheduleInspector(); tick(); draws = el.draws;
document.activeElement = null; document.on.focusout(); tick(); o.blur = el.draws - draws;
fw.querySelector("#sq").type_("abc"); const fd = fw.draws; scheduleInspector(); tick(); o.float = [fw.draws - fd, el.draws - draws, fw.querySelector("#sq").value];
console.log(JSON.stringify(o));""")
    assert out["draws"] == 0 and out["same"] is True and out["floats"] == 3
    assert out["forced"] == 1 and out["caret"] == [True, 4, 7, "take the second"]
    assert out["blur"] == 1                                               # what waited comes when they leave
    assert out["float"] == [0, 2, "abc"]


def _automation(tmp_path, latency, body):
    return _js(tmp_path, """
const clone = x => JSON.parse(JSON.stringify(x)), store = {doc: {settings: {}}, etag: 1}, puts = [], said = []; let ok = true, inFlight = 0, most = 0;
const wait = ms => new Promise(r => setTimeout(r, ms)), toast = t => said.push(t), confirm = t => { said.push(t); return ok; };
const ownerMode = () => true, AP = p => p, $ = () => null, $$ = () => [], storeErr = () => "", renderDraftBar = () => {}, renderView = () => {}, refreshDry = () => {}, refreshWarnings = () => {};
function debounce(fn, ms) { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; }
async function cfgApi(p, o) {
  if (!o) return clone(store);
  inFlight++; most = Math.max(most, inFlight); await wait(%d); inFlight--;
  puts.push(p.split("/")[0]);
  if (o.body.etag !== store.etag) throw Object.assign(new Error("changed"), {code: "etag_mismatch"});
  store.doc = clone(o.body.doc); store.etag++; return {etag: store.etag, validation: {errors: []}}; }
const S = {cfgProject: "g", live: {backends: {}}, draft: null, deployed: {settings: {}}, changes: [], draftErrors: [], projects: ["g", "h"],
  c1: {project: "g", proj: {draft: clone(store)}, router: {draft: {doc: {settings: {}}}}}};
let reloads = 0; async function reload() { reloads++; S.c1.proj.draft = clone(store); S.draft = clone(store.doc); }
const C1 = {diff: async () => [], %s};
%s
%s
(async () => { %s })();
""" % (latency, _cut(AUTO, "  async saveDraft(d) {", "  async diff()"),
       _cut(AUTO, "function split(d) {", "// live routing changes") + "const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);",
       _cut(AUTO, "// v0.181.372: one save at a time", "function renderDraftBar()"), body))


@pytest.mark.parametrize("latency", [20, 900])
def test_two_quick_edits_are_both_saved(tmp_path, latency):
    out = _automation(tmp_path, latency, """
edit(d => { d.settings.a = 1; }); await wait(600); edit(d => { d.settings.b = 2; }); await wait(520); edit(d => { d.settings.c = 3; });
await flushDraft();                                                       // what Review and a project change do first
console.log(JSON.stringify({stored: store.doc.settings, page: S.draft.settings, most, said, reloads}));""")
    assert out["stored"] == out["page"] == {"a": 1, "b": 2, "c": 3}
    assert out["most"] == 1 and not out["said"] and not out["reloads"]


@pytest.mark.parametrize("keep", [True, False])
def test_someone_elses_change_asks_before_an_edit_is_dropped(tmp_path, keep):
    out = _automation(tmp_path, 1, """
ok = %s; store.doc = {settings: {theirs: 1}}; store.etag = 9;
edit(d => { d.settings.mine = 1; }); await flushDraft();
console.log(JSON.stringify({stored: store.doc.settings, page: S.draft.settings, said, reloads}));""" % str(keep).lower())
    assert "Someone else changed this draft" in out["said"][0]
    assert out["stored"] == out["page"] == ({"mine": 1} if keep else {"theirs": 1})
    assert out["reloads"] == (0 if keep else 1)
