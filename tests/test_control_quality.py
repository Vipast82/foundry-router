"""The Quality tab: GET /control/api/quality and the page's own script in node."""

import json
import re
import shutil
import subprocess
import time

import pytest

from foundry_router.control_center import CONTRACT
from tests.test_control_board import PAGE, PRELUDE
from tests.test_control_center import COORD, cc, login  # noqa: F401

ROW = {"key": "findings_fixed", "label": "Findings <b>x</b>", "unit": "%", "better": "higher",
       "value": 80.0, "of": 25, "before": 64.5, "before_of": 20,
       "parts": [{"label": "the code changed", "n": 20}]}
BLOCK = {"proj": {"on": True, "sprints": 25, "sprints_before": 25, "measures": [
    ROW, {**ROW, "key": "s", "label": "Sessions", "better": "lower", "value": 9.0, "before": 7.0},
    {"key": "bad", "label": "bad", "error": "KeyError"}],
    "flips": [{"row": "S<9>", "file": "tests/checks/a.lua", "owner": "T1", "times": 2, "passes": 3,
               "last_ts": 1.0, "state": "open", "why": "", "tasks": ["T1", "T2"], "secret": "x"}],
    "models": [{"role": "reviewer", "model": "claude-<i>", "sessions": 3, "counted": 2, "calls": 9,
                "input": 1500, "output": 20, "reasoning": 0, "cache_read": 2500000,
                "cache_write": 0}]},
         "other": {"on": False}}


def _beat(client, block):
    body = {"source": {"id": "coordinator:ws", "kind": "coordinator", "version": "0.181.373",
                       "capabilities": {"actions": []}},
            "contract": CONTRACT, "coordinator_version": "0.181.373", "features": [],
            "projects": ["proj", "other"], "sent_ts": time.time(), "quality": block}
    assert client.post("/v1/foundry/telemetry/heartbeat", headers=COORD, json=body).status_code == 200


def test_the_view_is_the_heartbeats_block_cut_to_its_shape(client, cc):  # noqa: F811
    login(client)
    assert client.get("/control/api/quality").json()["quality"] == {}
    _beat(client, {**BLOCK, "proj": {**BLOCK["proj"], "secret": "x", "measures": [
        *BLOCK["proj"]["measures"], "no table", {"key": "k" * 500, "value": "text", "of": True}]}})
    v = client.get("/control/api/quality").json()
    q = v["quality"]["proj"]
    assert v["source"] == "coordinator:ws" and "secret" not in q and v["quality"]["other"]["on"] is False
    assert q["measures"][0]["value"] == 80.0 and q["measures"][0]["parts"][0]["n"] == 20
    assert len(q["measures"]) == 4 and len(q["measures"][3]["key"]) <= 60
    assert q["measures"][3]["value"] is None and q["measures"][3]["of"] is None
    assert q["models"][0]["cache_read"] == 2500000
    assert q["flips"] == [{k: v for k, v in BLOCK["proj"]["flips"][0].items() if k != "secret"}]
    assert set(client.get("/control/api/quality?project=proj").json()["quality"]) == {"proj"}
    # what is no list is left out: one coordinator's odd block never breaks the page of all
    _beat(client, {"proj": {"on": True, "measures": {"a": 1}, "models": 7},
                   "other": {"on": True, "measures": [{"key": "k", "parts": {"b": 2}}]}})
    q = client.get("/control/api/quality").json()["quality"]
    assert q["proj"]["measures"] == [] == q["proj"]["models"] and q["other"]["measures"][0]["parts"] == []
    client.cookies.clear()
    assert client.get("/control/api/quality").status_code == 401


def test_a_session_limited_to_projects_sees_only_theirs(client, cc):  # noqa: F811
    login(client)
    _beat(client, BLOCK)
    assert set(cc.quality_view(["other"])["quality"]) == {"other"}
    [s] = [x for x in cc.public_sources(["other"]) if x["kind"] == "coordinator"]
    assert set(s["detail"]["quality"]) == {"other"}


def _js() -> str:
    script = re.findall(r"<script(?![^>]*src)[^>]*>(.*?)</script>", PAGE.read_text(encoding="utf-8"),
                        re.S)[0]
    i = script.index("S.ql = {data: null")
    return script[i:script.index("/* =====", i)]


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_tab_shows_the_measures_escaped(tmp_path):
    body = ("reply = " + json.dumps({"quality": BLOCK, "source": "coordinator:ws", "age_s": 4}) + r""";
await renderQuality(); const first = el.innerHTML;
S.ql.project = "other"; await renderQuality(); const off = el.innerHTML;
reply = {quality: {}}; S.ql.data = null; await renderQuality();
console.log(JSON.stringify({first, off, none: el.innerHTML}));
""")
    f = tmp_path / "t.js"
    f.write_text(PRELUDE + _js() + "\n(async () => {\n" + body + "\n})().catch(e => { "
                 "console.error(e); process.exit(1); });\n", encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:3000]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    h = out["first"]
    assert "Findings &lt;b&gt;x&lt;/b&gt;" in h and "claude-&lt;i&gt;" in h
    assert "<b>80</b>%" in h and "<b>64.5</b>%" in h and "20 the code changed" in h
    assert h.count('pill ok">better') == 1 and h.count('pill warn">worse') == 1
    assert "S&lt;9&gt;" in h and "seen in T1, T2" in h and "passed 3 runs since" in h
    assert "not read: KeyError" in h and "2.5M" in h and "2k" in h and "25 / 20" in h
    assert "quality_records" in out["off"] and "No coordinator has reported" in out["none"]


def test_the_page_has_the_tab_wired():
    html = PAGE.read_text(encoding="utf-8")
    assert 'id="tab-quality"' in html and 'id="v-quality"' in html
    assert 'if (S.view === "quality") return renderQuality();' in html
    assert 'v === "quality" || v === "walk" || v === "pictures" || v === "orders"' in html                  # no draft bar on it
