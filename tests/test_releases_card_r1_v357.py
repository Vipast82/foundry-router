"""v0.181.357 (R1, contract C4): the Releases card on Fleet → Setup (index.html).

The card reads GET /admin/api/releases, saves through POST /admin/api/config/releases (only the
keys that changed, plus confirm_github_repo when the GitHub repository changed: D68) and runs
POST /admin/api/releases/check. Local and Both are shown disabled with the router's reason (D67).
Every value is escaped. Through node (skipped without it) the page's own functions render the card
from a GET answer with hostile strings, and its real releasesCard() runs against a small stand-in
DOM and a recording api().
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from foundry_router import release_source as RS
from foundry_router.config import AppConfig

ROOT = Path(__file__).resolve().parents[1]
UI = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
NODE = shutil.which("node")
HOSTILE_REPO = 'a"><img src=x onerror=alert(1)>/r'


def _card_js() -> str:
    s = UI.index("// Fleet → Setup → Releases")
    e = UI.index("// Access → Secrets", s)
    return UI[s:e]


# ------------------------------------------------------------------------- the page's text

def test_the_card_sits_beside_recommended_specs_and_loads():
    i = UI.index('<div class="card" id="ms-card">')
    j = UI.index('<div class="card" id="rel-card"><h3>Releases</h3>')
    assert i < j < UI.index("const root = $(\"#main\");", i)
    assert "machineSpecsCard();\n  releasesCard();" in UI


def test_the_card_uses_the_three_routes_and_names_every_control():
    js = _card_js()
    for t in ('api("releases")', 'api("config/releases", {method: "POST", body})',
              'api("releases/check", {method: "POST"})',
              "Type the repository again to confirm", "Fill from git server", "Check sources",
              ">Save<", "In effect: ", "GitHub repository", "Local URL", "Local repository",
              "Local certificate SHA-256", "confirm_github_repo", "d.not_ready", "d.save_allowed",
              "selected_note", "Reads GitHub only, whatever is saved here:",
              "Follows this setting:", "d.r1_note", 'id="rel-r1"'):
        assert t in js, t
    for k in RS.KEYS:
        assert f"{k}:" in js, k                  # the save call names every key
    # no value from the answer is put into the markup bare (node checks the rendered output);
    # relEffectText builds plain text, escaped where it is used
    markup = js[js.index("function relCheckHtml("):]
    assert "${esc(relEffectText(eff))}" in markup
    bare = re.findall(r"\$\{(?:v|d|g|s|c|x|p|eff|nr|rd|df|b)\.[\w.]+\}", markup)
    assert not bare, bare


# ------------------------------------------------------------------------- through node

_HARNESS = r"""
const els = {};
const unesc = s => s.replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&lt;/g, "<")
  .replace(/&gt;/g, ">").replace(/&amp;/g, "&");
function parse(html) {
  for (const m of html.matchAll(/<(input|select|div|button|table)\b([^>]*?)\bid="([^"]+)"([^>]*)>/g)) {
    const attrs = m[2] + m[4], id = m[3];
    const el = {tag: m[1], id, style: {display: /display:none/.test(attrs) ? "none" : ""}, disabled: false, _html: ""};
    if (m[1] === "input") { const v = /\bvalue="([^"]*)"/.exec(attrs); el.value = v ? unesc(v[1]) : ""; }
    if (m[1] === "select") {
      const body = html.slice(m.index, html.indexOf("</select>", m.index));
      const opts = [...body.matchAll(/<option value="([^"]*)"([^>]*)>/g)];
      const sel = opts.find(o => /\bselected\b/.test(o[2])) || opts[0];
      el.value = sel ? unesc(sel[1]) : "";
    }
    Object.defineProperty(el, "innerHTML", {get() { return this._html; }, set(h) { this._html = h; parse(h); }});
    els[id] = el;
  }
}
const card = {_html: "", get innerHTML() { return this._html; }, set innerHTML(h) { this._html = h; parse(h); }};
els["rel-card"] = card;
const $ = sel => els[sel.replace(/^#/, "")] || null;
const calls = [], toasts = [], answers = {};
async function api(path, opts) {
  calls.push([path, opts ? JSON.parse(JSON.stringify(opts)) : null]);
  const a = answers[path];
  if (a instanceof Error) throw a;
  return JSON.parse(JSON.stringify(a));
}
const toast = (m, isErr) => toasts.push([m, !!isErr]);
const flush = () => new Promise(r => setTimeout(r, 0));
"""


def _run(tmp_path, script: str) -> dict:
    esc = re.search(r"^const esc = .*$", UI, re.M).group(0)
    ts = UI[UI.index("const _tsText = "):UI.index("\n\n", UI.index("const _tsText = "))]
    js = "\n".join([esc, ts, _HARNESS, _card_js(), script])
    f = tmp_path / "releases_card.js"
    f.write_text(js, encoding="utf-8")
    p = subprocess.run([NODE, str(f)], capture_output=True, text=True, encoding="utf-8")
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


# v0.181.363: this router saves both; the page still shows any mode a router refuses
BOTH_WHY = "needs something this router does not have"


def _answer(**over) -> dict:
    """A GET /admin/api/releases answer in the contract's shape, the effective part from the
    layer itself, with hostile strings where an admin or a git server chooses the text."""
    cfg = AppConfig()
    values = {**RS.selected(cfg), "release_github_repo": HOSTILE_REPO}
    d = {
        "values": values,
        "defaults": RS.selected(cfg),
        "effective": RS.describe(cfg, "0.181.357"),
        "selected_note": "",
        "readers": [{"name": "the router's <i>install</i> commands", "reads": "setting"},
                    {"name": "installers <script>x()</script>", "reads": "github"}],
        "git_servers": [{"name": "<script>alert(1)</script>", "url": "https://git.lan:3000",
                         "tls_fingerprint": "AB:" * 31 + "AB"},
                        {"name": "gs2", "url": 'https://x"><u>', "tls_fingerprint": "cd" * 32}],
        "save_allowed": ["github"],
        "not_ready": {"local": RS.NOT_READY["local"] + ' "><svg onload=alert(1)>',
                      "both": BOTH_WHY},
        "check": None,
    }
    d.update(over)
    return d


CHECK = {"ts": 1797595200, "release": "0.181.357",
         "sources": [
             {"id": "github", "kind": "github", "repo": "Vipast82/foundry-router",
              "release": "0.181.357", "latest": "v0.181.357", "result": "ok", "paths": 10},
             {"id": "local", "kind": "forgejo", "repo": "o/<r>", "release": "0.181.357",
              "latest": '"><x>', "result": "pin_mismatch",
              "detail": "<img src=x onerror=alert(2)>", "spki_sha256": "<s>pin</s>"}],
         "sums_equal": False, "differing": ["install/<p>.sh", "install/slot.ps1"],
         "latest_equal": False, "spki_sha256": "<s>pin</s>"}


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_the_card_renders_escaped_with_local_and_both_disabled(tmp_path):
    d = _answer(selected_note="selected both, in effect github in this release <b>!</b>")
    out = _run(tmp_path, f"""
      const d = {json.dumps(d)};
      process.stdout.write(JSON.stringify({{html: relCardHtml(d),
        none: relCheckHtml(null), confirm_same: relConfirmShown(d, d.values.release_github_repo),
        confirm_other: relConfirmShown(d, "other/repo"), confirm_spaces: relConfirmShown(d, " " + d.values.release_github_repo + " ")}}));""")
    html = out["html"]
    for raw in ("<img", "<script", "<svg", "<i>", "<b>!", "<u>"):
        assert raw not in html, raw
    assert "&lt;img src=x onerror=alert(1)&gt;" in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt; (https://git.lan:3000)" in html
    assert "&lt;i&gt;install&lt;/i&gt;" in html and "&lt;script&gt;x()&lt;/script&gt;" in html
    # the effective line and the note
    assert '<div class="row" id="rel-effect">In effect: GitHub (Vipast82/foundry-router)</div>' in html
    assert "selected both, in effect github in this release &lt;b&gt;!&lt;/b&gt;" in html
    # GitHub selectable; Local and Both disabled with the router's reason as their title
    assert '<option value="github" selected>GitHub</option>' in html
    loc = re.search(r'<option value="local"[^>]*>', html).group(0)
    both = re.search(r'<option value="both"[^>]*>', html).group(0)
    assert "disabled" in loc and "disabled" in both
    assert 'title="' + RS.NOT_READY["local"].replace('"', "&quot;") in loc
    assert "&quot;&gt;&lt;svg onload=alert(1)&gt;" in loc
    assert f'title="{BOTH_WHY}"' in both
    assert "Local (not in this release)" in html and "Both (not in this release)" in html
    note = re.search(r'<div class="hint" id="rel-not-ready">(.*?)</div>', html).group(1)
    assert BOTH_WHY in note and "<b>Local</b>" in note
    # the confirm field starts hidden; it shows only for another repository
    assert '<div class="row" id="rel-confirm-row" style="display:none">' in html
    assert out["confirm_same"] is False and out["confirm_spaces"] is False
    assert out["confirm_other"] is True
    assert "No check yet" in out["none"]
    # a rolled-back config (selected both) keeps Both selected, still disabled
    out2 = _run(tmp_path, f"""
      const d = {json.dumps(_answer(values={**RS.selected(AppConfig()), "release_source": "both"}))};
      process.stdout.write(JSON.stringify({{html: relCardHtml(d)}}));""")
    both2 = re.search(r'<option value="both"[^>]*>', out2["html"]).group(0)
    assert "selected" in both2 and "disabled" in both2


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_the_check_table_shows_each_source_the_sums_and_the_pin(tmp_path):
    eq = {**CHECK, "sums_equal": True, "differing": [], "latest_equal": True,
          "sources": [dict(CHECK["sources"][0]), {**CHECK["sources"][0], "id": "local"}]}
    one = {"ts": "2026-12-18T10:00:00Z", "release": "0.181.357",
           "sources": [{"id": "github", "kind": "github", "repo": "Vipast82/foundry-router",
                        "release": "0.181.357", "latest": "", "result": "unreachable",
                        "detail": "timed out"}]}
    out = _run(tmp_path, f"""
      process.stdout.write(JSON.stringify({{bad: relCheckHtml({json.dumps(CHECK)}),
        eq: relCheckHtml({json.dumps(eq)}), one: relCheckHtml({json.dumps(one)})}}));""")
    bad = out["bad"]
    for raw in ("<img", "<x>", "<p>", "<s>", "<r>"):
        assert raw not in bad, raw
    rows = re.findall(r"<tr><td.*?</tr>", bad, re.S)
    assert len(rows) == 2
    assert '<span class="pill ok">ok</span>' in rows[0] and "v0.181.357" in rows[0] and ">10<" in rows[0]
    assert '<span class="pill bad">certificate differs from the pin</span>' in rows[1]
    assert "&lt;img src=x onerror=alert(2)&gt;" in rows[1] and "&quot;&gt;&lt;x&gt;" in rows[1]
    assert "o/&lt;r&gt;" in rows[1]
    assert "SHA256SUMS differ" in bad
    assert "<code>install/&lt;p&gt;.sh</code>, <code>install/slot.ps1</code>" in bad
    assert "Latest release tags differ." in bad
    assert "(SPKI SHA-256): <code>&lt;s&gt;pin&lt;/s&gt;</code>" in bad
    assert "Last check 2026-12-18 12:00" in bad
    assert "for v0.181.357" in bad
    assert '<span class="pill ok">SHA256SUMS equal</span>' in out["eq"]
    assert "Latest release tags equal." in out["eq"]
    assert "SPKI" not in out["one"]
    assert '<span class="pill warn">unreachable</span>' in out["one"] and "timed out" in out["one"]
    assert "SHA256SUMS" not in out["one"].split("</table>")[1]   # one source: nothing compared
    assert "Last check 2026-12-18 10:00" in out["one"]


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_the_save_body_carries_only_changed_keys_and_the_confirm(tmp_path):
    d = _answer()
    v = d["values"]
    same = {k: v[k] for k in RS.KEYS}
    out = _run(tmp_path, f"""
      const d = {json.dumps(d)}, same = {json.dumps(same)};
      process.stdout.write(JSON.stringify({{
        none: relSaveBody(d, {{...same, confirm: ""}}),
        order: relSaveBody(d, {{...same, release_order: "local", confirm: "ignored"}}),
        repo: relSaveBody(d, {{...same, release_github_repo: "me/fork", confirm: "me/fork"}}),
        wrong: relSaveBody(d, {{...same, release_github_repo: "me/fork", confirm: "Me/Fork"}}),
        local: relSaveBody(d, {{...same, release_local_url: "https://git.lan:3000",
          release_local_repo: "o/r", release_local_fingerprint: "ab".repeat(32), confirm: ""}})}}));""")
    assert out["none"] == {}
    assert out["order"] == {"release_order": "local"}
    assert out["repo"] == {"release_github_repo": "me/fork", "confirm_github_repo": "me/fork"}
    # the page sends what was typed; the router decides (case-sensitive, D68)
    assert out["wrong"] == {"release_github_repo": "me/fork", "confirm_github_repo": "Me/Fork"}
    assert out["local"] == {"release_local_url": "https://git.lan:3000", "release_local_repo": "o/r",
                            "release_local_fingerprint": "ab" * 32}


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_the_real_card_saves_fills_checks_and_shows_errors(tmp_path):
    """releasesCard() itself, against a stand-in DOM (ids read from the markup it writes) and a
    recording api(): the confirm row follows the repository field, Save posts only the changed
    keys plus the confirm, a refused save lists the router's errors escaped, Fill from git server
    fills URL and fingerprint, Check sources renders the table."""
    d = _answer()
    out = _run(tmp_path, f"""
      (async () => {{
        const res = {{}};
        answers["releases"] = {json.dumps(d)};
        await releasesCard();
        res.loaded = calls.map(c => c[0]);
        res.repo_value = $("#rel-repo").value;
        res.hidden0 = $("#rel-confirm-row").style.display;
        $("#rel-repo").value = "me/fork"; $("#rel-repo").oninput();
        res.shown = $("#rel-confirm-row").style.display;
        $("#rel-repo").value = res.repo_value; $("#rel-repo").oninput();
        res.hidden1 = $("#rel-confirm-row").style.display;
        // nothing changed: no request
        calls.length = 0;
        await $("#rel-save").onclick();
        res.nothing = {{calls: calls.length, toast: toasts[toasts.length - 1]}};
        // a refused save: the router's errors listed, escaped
        const e = new Error("bad (HTTP 400)");
        e.status = 400; e.body = {{error: "x", code: "invalid", errors: ["release_local_url: <b>no</b>", "two"]}};
        answers["config/releases"] = e;
        $("#rel-repo").value = "me/fork"; $("#rel-repo").oninput(); $("#rel-confirm").value = "me/fork";
        $("#rel-order").value = "local";
        await $("#rel-save").onclick();
        res.refused = {{body: calls[calls.length - 1], err: $("#rel-err").innerHTML, shown: $("#rel-err").style.display,
                        toast: toasts[toasts.length - 1]}};
        // a plain error (no list)
        answers["config/releases"] = new Error("needs an admin's sign-in <x> (HTTP 403)");
        await $("#rel-save").onclick();
        res.forbidden = $("#rel-err").innerHTML;
        // saved: the card loads again
        answers["config/releases"] = {{ok: true}};
        calls.length = 0;
        await $("#rel-save").onclick(); await flush();
        res.saved = {{calls: calls.map(c => c[0]), toast: toasts[toasts.length - 1],
                      err_hidden: $("#rel-err").style.display}};
        // fill from git server
        $("#rel-fill").value = "0"; $("#rel-fill").onchange();
        res.fill = [$("#rel-url").value, $("#rel-fp").value];
        $("#rel-fill").value = ""; $("#rel-url").value = "kept"; $("#rel-fill").onchange();
        res.fill_none = $("#rel-url").value;
        // check sources
        answers["releases/check"] = {json.dumps(CHECK)};
        calls.length = 0;
        await $("#rel-check-btn").onclick();
        res.check = {{calls: calls.slice(), html: $("#rel-check").innerHTML, disabled: $("#rel-check-btn").disabled}};
        // a failed GET: the error in the card, escaped
        answers["releases"] = new Error("<b>down</b> (HTTP 500)");
        await releasesCard();
        res.failed = card.innerHTML;
        process.stdout.write(JSON.stringify(res));
      }})().catch(e => {{ console.error(e.stack); process.exit(1); }});""")
    assert out["loaded"] == ["releases"]
    assert out["repo_value"] == HOSTILE_REPO          # the hostile value round-trips as text
    assert out["hidden0"] == "none" and out["shown"] == "" and out["hidden1"] == "none"
    assert out["nothing"] == {"calls": 0, "toast": ["Nothing changed", False]}
    path, opts = out["refused"]["body"]
    assert path == "config/releases" and opts["method"] == "POST"
    assert opts["body"] == {"release_order": "local", "release_github_repo": "me/fork",
                            "confirm_github_repo": "me/fork"}
    assert out["refused"]["shown"] == ""
    assert "<li>release_local_url: &lt;b&gt;no&lt;/b&gt;</li><li>two</li>" in out["refused"]["err"]
    assert out["refused"]["toast"][1] is True
    assert out["forbidden"] == "needs an admin's sign-in &lt;x&gt; (HTTP 403)".replace("'", "&#39;")
    assert out["saved"]["calls"] == ["config/releases", "releases"]
    assert out["saved"]["toast"] == ["Releases saved", False]
    assert out["fill"] == ["https://git.lan:3000", "AB:" * 31 + "AB"]
    assert out["fill_none"] == "kept"
    assert out["check"]["calls"] == [["releases/check", {"method": "POST"}]]
    assert '<table id="rel-check-table">' in out["check"]["html"]
    assert "certificate differs from the pin" in out["check"]["html"]
    assert "<img" not in out["check"]["html"]
    assert out["check"]["disabled"] is False
    assert out["failed"] == '<h3>Releases</h3><div class="err">&lt;b&gt;down&lt;/b&gt; (HTTP 500)</div>'
