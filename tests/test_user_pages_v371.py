"""v0.181.371: a user's control center asked for backend capacity again at every render when the
answer was a refusal, and My account went back to the first project after a secret was saved, so
the next secret went to the wrong game. Run in node against the pages' own code."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
STATIC = Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "static"


def _js(tmp_path, body):
    f = tmp_path / "t.js"
    f.write_text('const esc = s => String(s ?? "").replace(/[&<>"\']/g, c => "&#" + '
                 'c.charCodeAt(0) + ";");\n' + body, encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:2000]
    return json.loads(r.stdout.strip().splitlines()[-1])


def _cut(src, start, end):
    i = src.index(start)
    return src[i:src.index(end, i)]


@pytest.mark.parametrize("role", ["user", "admin"])
@pytest.mark.parametrize("status", [403, 500, 200])
def test_the_sidebar_asks_once_per_interval_whatever_the_answer(tmp_path, role, status):
    src = (STATIC / "control.html").read_text(encoding="utf-8")
    capacity = _cut(src, "  capacity(s) {", "\n  },") + "\n  },"
    tokens = _cut(src, "      const tt = S.taskTotals;", "      const k = tt.data.kilo")
    out = _js(tmp_path, """
let now = 1000, asked = {}, renders = 0, dirty = false;
const S = {me: {role: "%s"}, tasks: new Map()}, NA = () => "N/A", kv = () => "", sel = "";
const nowS = () => now, relAge = String, tsText = String, taskKey = (a, b) => a + "/" + b;
const curTask = () => null, tdata = () => ({});
const scheduleInspector = () => { dirty = true; }, renderInspector = () => { dirty = true; };
async function api(p) { const k = p.split("/")[0]; asked[k] = (asked[k] || 0) + 1;
  if (%d !== 200) throw new Error("refused <b>");
  return k === "helpers" ? {policy: {}} : {kilo: {}, foundry: {}}; }
%s
%s
const sections = {%s};
function totals(s) { %s
  return "totals"; }
async function run(n) { for (let i = 0; i < n; i++) { if (!dirty) return; dirty = false; renders++;
    S.cap = sections.capacity(null); S.tot = totals({project_id: "p", task_id: "t"});
    await new Promise(r => setImmediate(r)); } }
(async () => {
  dirty = true; await run(50);
  const first = {...asked}, settled = renders; now += 31; dirty = true; await run(50);
  console.log(JSON.stringify({first, second: asked, settled, renders, cap: S.cap, tot: S.tot}));
})();
""" % (role, status, _cut(src, "async function loadHelperStatus()", "function wireSprint"),
       _cut(src, "async function loadTaskTotals(s)", "async function loadMcpAt"),
       capacity, tokens))
    helpers = 0 if role == "user" else 1
    assert out["first"].get("helpers", 0) == helpers and out["first"]["tasks"] == 1
    assert out["second"].get("helpers", 0) == 2 * helpers
    assert out["second"]["tasks"] == (1 if status == 200 else 2)
    assert out["settled"] <= 4 and out["renders"] <= 8
    if role == "user":
        assert "for admins" in out["cap"]
    elif status != 200:
        assert "refused &#60;b" in out["cap"]
    if status != 200:
        assert "Totals not read: refused &#60;b" in out["tot"]


def test_a_saved_secret_keeps_the_chosen_project(tmp_path):
    src = (STATIC / "account.html").read_text(encoding="utf-8")
    fill = _cut(src, "function fill(", "\nlet SE = null;")
    load = _cut(src, "async function loadSecrets()", "const SHARED_TEXT")
    submit = _cut(src, '$("#f-secret").addEventListener("submit"', '$("#secrets").addEventListener')
    out = _js(tmp_path, """
// a select as a browser has it: new options put the choice back on the first one
class El { constructor() { this.value = ""; this._h = ""; this.on = {}; }
  set innerHTML(h) { this._h = h; const m = [...h.matchAll(/<option value="([^"]*)"/g)]; if (m.length) this.value = m[0][1]; }
  get innerHTML() { return this._h; }
  addEventListener(k, f) { this.on[k] = f; } }
const els = {}, $ = s => els[s] || (els[s] = new El()), sent = [], said = [], when = String;
const say = (s, t) => said.push(t);
let projects = ["alpha", "beta", "gamma"], SE = null;
async function call(p, body, m) { if (m === "PUT") { sent.push(p); return {}; }
  return {projects: projects.map(x => ({project: x, secrets: []})), store: "unlocked", https: true}; }
%s
%s
%s
(async () => {
  const save = async n => { $("#se-name").value = n; await $("#f-secret").on.submit({preventDefault() {}}); };
  await loadSecrets(); const first = $("#se-proj").value;
  $("#se-proj").value = "beta"; await save("KEY_A"); await save("KEY_B");
  const kept = $("#se-proj").value; projects = ["alpha", "gamma"]; await loadSecrets();
  console.log(JSON.stringify({first, sent, said, kept, gone: $("#se-proj").value}));
})();
""" % (fill, load, submit))
    assert out["first"] == "alpha" and out["kept"] == "beta"
    assert [p.split("/")[-2] for p in out["sent"]] == ["beta", "beta"]
    assert out["said"] == ["Saved KEY_A for beta.", "Saved KEY_B for beta."]
    assert out["gone"] == "alpha"                      # a project that is no longer theirs
    # the other lists that are built again after a save use the same helper
    assert src.count('fill("#') == 4 and '$("#sh-proj").innerHTML' not in src
