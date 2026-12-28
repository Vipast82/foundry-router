"""v0.181.359 (phase 8 R3): the Releases card's "Copy to the git server" block (index.html).

Through node (skipped without it), with the R1 card tests' harness: the block from GET
/admin/api/releases' `copy` (the ready text, Copy now disabled with the reason when the copy
cannot run or one runs, the running and stale lines, the last results table), every value
escaped; the "Copy automatically every hour" checkbox in the save body (only when changed);
the real releasesCard(): Save sends release_copy_auto, Copy now posts releases/copy and
renders the block again, a refusal is shown escaped, Refresh reads the block again.
"""
import json
import re

import pytest

from foundry_router import release_source as RS
from foundry_router.config import AppConfig
from tests.test_releases_card_r1_v357 import NODE, _answer, _card_js, _run

pytestmark = pytest.mark.skipif(not NODE, reason="node not installed")

TS = 1797595200            # 2026-12-18 12:00 UTC


def _copy(**over):
    c = {"ready": True, "code": "", "text": "copies to foundry/releases on git server git-lan",
         "auto": False, "state": {"state": "idle"}, "last": []}
    c.update(over)
    return c


ROWS = [{"tag": "v0.181.359", "result": "ok", "why": "", "step": "", "at": TS, "by": "adm",
         "copied": 7, "skipped": 0, "sig": "unpinned"},
        {"tag": "<v1>", "result": "failed", "why": "<img src=x onerror=alert(1)>",
         "step": "assets", "at": TS - 3600, "by": "<script>b()</script>", "copied": 1,
         "skipped": 2, "sig": '"><u>'}]


def test_the_block_is_in_the_card_js():
    js = _card_js()
    for t in ('api("releases/copy", {method: "POST"})', "Copy to the git server", "Copy now",
              "Copy automatically every hour", "release_copy_auto", 'id="rel-copy"',
              "relCopyHtml(d.copy)"):
        assert t in js, t


def test_the_block_renders_escaped_with_the_reasons():
    out = _run_js(f"""
      process.stdout.write(JSON.stringify({{
        none: relCopyHtml(undefined),
        notready: relCopyHtml({json.dumps(_copy(ready=False, code="no_local_source",
                                                text="save the local source <b>first</b>"))}),
        running: relCopyHtml({json.dumps(_copy(state={"state": "running", "since": TS,
                                                       "tag": "<t>", "step": "assets: <n>",
                                                       "by": "<by>"}))}),
        stale: relCopyHtml({json.dumps(_copy(state={"state": "failed",
                                                     "why": "stopped part way <x>",
                                                     "tag": "v1.2.3"}))}),
        ready: relCopyHtml({json.dumps(_copy(last=ROWS))})}}));""")
    assert "does not say" in out["none"]
    nr = out["notready"]
    assert '<b>Not ready:</b> save the local source &lt;b&gt;first&lt;/b&gt;.' in nr
    assert 'id="rel-copy-btn" type="button" disabled title="save the local source ' \
           '&lt;b&gt;first&lt;/b&gt;">Copy now</button>' in nr
    assert "No copy yet." in nr and "<b>first" not in nr
    run = out["running"]
    assert 'disabled title="a copy runs: wait for it to end"' in run
    assert ('<span class="pill warn">running</span> since 2026-12-18 12:00, &lt;t&gt;: '
            'assets: &lt;n&gt; (by &lt;by&gt;)') in run
    assert "<t>" not in run and "<by>" not in run and "<n>" not in run
    st = out["stale"]
    assert '<span class="pill bad">failed</span> stopped part way &lt;x&gt;, v1.2.3' in st
    assert "disabled" not in st                         # a stale running blocks nothing
    rd = out["ready"]
    assert "Ready: copies to foundry/releases on git server git-lan." in rd
    assert '<button class="act" id="rel-copy-btn" type="button">Copy now</button>' in rd
    for raw in ("<img", "<script", "<u>", "<v1>"):
        assert raw not in rd, raw
    rows = re.findall(r"<tr><td.*?</tr>", rd, re.S)
    assert len(rows) == 2
    assert '<span class="pill ok">ok</span>' in rows[0] and "7 / 0" in rows[0]
    assert "unpinned" in rows[0] and "2026-12-18 12:00" in rows[0]
    assert '<span class="pill bad">failed</span>' in rows[1]
    assert "assets: &lt;img src=x onerror=alert(1)&gt;" in rows[1]
    assert "&lt;script&gt;b()&lt;/script&gt;" in rows[1] and "&quot;&gt;&lt;u&gt;" in rows[1]


def _run_js(script: str) -> dict:
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as d:
        return _run(Path(d), script)


def test_the_checkbox_and_the_save_body():
    on = _answer(values={**RS.selected(AppConfig()), "release_copy_auto": True}, copy=_copy())
    off = _answer(values={**RS.selected(AppConfig()), "release_copy_auto": False}, copy=_copy())
    same = {k: off["values"][k] for k in RS.KEYS}
    old = _answer()                      # an older router's answer: no release_copy_auto
    same_old = {k: old["values"][k] for k in RS.KEYS}
    out = _run_js(f"""
      const on = {json.dumps(on)}, off = {json.dumps(off)}, old = {json.dumps(old)},
            same = {json.dumps(same)}, same_old = {json.dumps(same_old)};
      process.stdout.write(JSON.stringify({{
        on: relCardHtml(on), off: relCardHtml(off),
        turn_on: relSaveBody(off, {{...same, release_copy_auto: true, confirm: ""}}),
        turn_off: relSaveBody(on, {{...same, release_copy_auto: false, confirm: ""}}),
        none: relSaveBody(off, {{...same, release_copy_auto: false, confirm: ""}}),
        older: relSaveBody(old, {{...same_old, release_copy_auto: false, confirm: ""}})}}));""")
    assert '<input type="checkbox" id="rel-copy-auto" checked> Copy automatically every hour' \
        in out["on"]
    assert '<input type="checkbox" id="rel-copy-auto" > Copy automatically every hour' \
        in out["off"]
    assert "Copy to the git server" in out["off"] and '<div id="rel-copy">' in out["off"]
    assert out["turn_on"] == {"release_copy_auto": True}
    assert out["turn_off"] == {"release_copy_auto": False}
    assert out["none"] == {} and out["older"] == {}   # an older router: no value reads as off


def test_the_real_card_saves_the_checkbox_and_copies():
    d = _answer(values={**RS.selected(AppConfig()), "release_copy_auto": False}, copy=_copy())
    running = {**d, "copy": _copy(state={"state": "running", "since": TS, "tag": "v0.181.359",
                                         "step": "sync", "by": "adm"})}
    out = _run_js(f"""
      (async () => {{
        const res = {{}};
        answers["releases"] = {json.dumps(d)};
        await releasesCard();
        // the checkbox ticked, then Save: only it is sent
        $("#rel-copy-auto").checked = true;
        answers["config/releases"] = {{ok: true}};
        calls.length = 0;
        await $("#rel-save").onclick(); await flush();
        res.saved = calls.map(c => c[0] === "config/releases" ? c : c[0]);
        // Copy now: posted, then the block alone is read again and shows the running copy
        answers["releases/copy"] = {{started: true}};
        answers["releases"] = {json.dumps(running)};
        calls.length = 0;
        $("#rel-repo").value = "typed/but-unsaved";
        await $("#rel-copy-btn").onclick();
        res.copy = {{calls: calls.slice(), toast: toasts[toasts.length - 1],
                     block: $("#rel-copy").innerHTML, repo: $("#rel-repo").value}};
        // a refusal: the router's text, escaped
        const e = new Error("save the local source <b>first</b> (HTTP 409)");
        e.status = 409; e.body = {{error: "x", code: "no_local_source"}};
        answers["releases/copy"] = e;
        answers["releases"] = {json.dumps(d)};
        await $("#rel-copy-btn").onclick();
        res.refused = {{err: $("#rel-err").innerHTML, shown: $("#rel-err").style.display,
                        toast: toasts[toasts.length - 1]}};
        calls.length = 0;
        await $("#rel-copy-refresh").onclick();
        res.refresh = calls.map(c => c[0]);
        process.stdout.write(JSON.stringify(res));
      }})().catch(e => {{ console.error(e.stack); process.exit(1); }});""")
    assert out["saved"][0] == ["config/releases", {"method": "POST",
                                                   "body": {"release_copy_auto": True}}]
    assert out["saved"][1:] == ["releases"]
    c = out["copy"]
    assert c["calls"] == [["releases/copy", {"method": "POST"}], ["releases", None]]
    assert c["toast"] == ["Copy started", False]
    assert '<span class="pill warn">running</span>' in c["block"] and "sync" in c["block"]
    assert c["repo"] == "typed/but-unsaved"             # the form above is not drawn again
    r = out["refused"]
    assert r["shown"] == "" and "save the local source &lt;b&gt;first&lt;/b&gt;" in r["err"]
    assert r["toast"][1] is True
    assert out["refresh"] == ["releases"]


def test_waiting_missing_the_servers_text_and_the_hourly_check():
    rows = [{"tag": "v1.0.2", "result": "waiting", "why": "GitHub is still building v1.0.2",
             "step": "github", "at": TS, "by": "auto", "copied": 0, "skipped": 0, "sig": ""},
            {"tag": "v1.0.1", "result": "missing", "why": "not on GitHub yet", "step": "github",
             "at": TS - 60, "by": "adm", "copied": 0, "skipped": 0, "sig": ""},
            {"tag": "v1.0.0", "result": "failed", "why": "git-lan refused x (HTTP 422)",
             "said": "<b>too big</b>", "step": "assets", "at": TS - 120, "by": "adm",
             "copied": 1, "skipped": 0, "sig": "none"}]
    out = _run_js(f"""
      process.stdout.write(JSON.stringify({{
        with: relCopyHtml({json.dumps(_copy(last=rows, auto_last={"at": TS,
                                                  "outcome": "not ready: <i>locked</i>"}))}),
        without: relCopyHtml({json.dumps(_copy(auto_last={}))})}}));""")
    w = out["with"]
    found = re.findall(r"<tr><td.*?</tr>", w, re.S)
    assert '<span class="pill warn">waiting</span>' in found[0]
    assert '<span class="pill warn">missing</span>' in found[1]
    assert '<span class="pill bad">failed</span>' in found[2]
    assert ("assets: git-lan refused x (HTTP 422) (the server said: "
            "&lt;b&gt;too big&lt;/b&gt;)") in found[2]
    assert ('<div class="hint" id="rel-copy-auto-last">Last hourly check: 2026-12-18 12:00: '
            'not ready: &lt;i&gt;locked&lt;/i&gt;</div>') in w
    assert "<b>too big" not in w and "<i>locked" not in w
    assert "rel-copy-auto-last" not in out["without"]
