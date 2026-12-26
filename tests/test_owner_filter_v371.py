"""v0.181.371 (plan 10.4, D14, gap audit B3): the admin's usage, events, code audit, MCP, media
and training views say whose each row is and can show one user's rows. The router filters; the
page only asks."""
import json
import shutil
import time
from pathlib import Path

import pytest

from foundry_router import owners as O
from tests.test_new_game_v321 import H, _user, g
from tests.test_new_game_v321 import env as ngenv  # noqa: F401

STATIC = Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "static"
A = "/admin/api/"


@pytest.fixture()
def two(ngenv):                                                           # noqa: F811
    """victor (first admin) and son; the project `sonsgame` and the key `sonskey` are the son's."""
    svc = ngenv["svc"]
    c, h = _user(ngenv)
    assert c.post("/control/api/newgame", json=g("sonsgame"), headers=h).status_code == 200
    svc.config_store.save(lambda raw: raw["clients"].append(
        {"name": "sonskey", "key_hash": "x" * 64, "scopes": ["inference"], "owner": "son"}))
    O.clear_cache()
    ngenv["get"] = lambda path: ngenv["c"].get(A + path, headers=H)
    ngenv["user"] = (c, h)
    return ngenv


def _req(svc, summary, project="", client=""):
    svc.db.execute("INSERT INTO request_log (ts, persona, status, summary, project_id, client_id) "
                   "VALUES ('2026-12-21T00:00:00', 'P', 'ok', ?, ?, ?)", (summary, project, client))


def test_usage_rows_say_whose_they_are_and_filter_on_the_server(two):
    svc = two["svc"]
    for s, p, k in (("none", None, None), ("admin", "", "ops"), ("key", "", "sonskey"),
                    ("project", "sonsgame", "ops"), ("key-in-victors", "victorsgame", "sonskey")):
        _req(svc, s, p, k)
    d = two["get"]("usage?limit=5").json()
    assert d["owners"] == ["son", "victor"]
    assert {r["summary"]: r["row_owner"] for r in d["requests"]} == {
        "none": "victor", "admin": "victor", "key": "son", "project": "son",
        "key-in-victors": "son"}
    son = two["get"]("usage?owner=son&limit=5").json()["requests"]
    assert {r["summary"] for r in son} == {"key", "project", "key-in-victors"}
    vic = two["get"]("usage?owner=victor&limit=5").json()["requests"]
    assert {"none", "admin"} <= {r["summary"] for r in vic} and all(
        r["row_owner"] == "victor" for r in vic)
    # the newest N OF THAT USER, not that user's of the newest N
    for i in range(6):
        _req(svc, f"v{i}", "", "ops")
    assert len(two["get"]("usage?owner=son&limit=3").json()["requests"]) == 3
    assert two["get"]("usage?owner=nobody").json()["requests"] == []


def test_a_deleted_users_rows_go_to_the_projects_owner(two):
    svc = two["svc"]
    svc.db.execute("INSERT INTO event_log (ts, level, source, message, project_id, owner) "
                   "VALUES ('2026', 'info', 'x', 'gone', 'sonsgame', 'left')")
    svc.db.execute("INSERT INTO event_log (ts, level, source, message, project_id, owner) "
                   "VALUES ('2026', 'info', 'x', 'gone2', '', 'left')")
    ev = {e["message"]: e["row_owner"] for e in two["get"]("events?limit=50").json()["events"]}
    assert ev["gone"] == "son" and ev["gone2"] == "victor"


def test_events_code_audit_media_and_mcp(two):
    svc = two["svc"]
    for own in ("", "son"):
        n = own or "none"
        svc.db.execute("INSERT INTO event_log (ts, level, source, message, project_id, owner) "
                       "VALUES ('2026', 'info', 'x', ?, '', ?)", ("ev-" + n, own))
        svc.db.execute("INSERT INTO tool_call_log (ts, server, tool, ok, arguments, "
                       "executed_code, owner) VALUES ('2026', 's', ?, 1, '{}', 1, ?)", (n, own))
        svc.db.execute("INSERT INTO media_jobs (id, created_at, created_ts, op, status, model, "
                       "backend, client_id, params, owner) VALUES (?, '2026', ?, 'image', "
                       "'succeeded', 'm', 'b', 'ops', '{}', ?)", ("img-" + n, time.time(), own))
        svc.db.execute("INSERT INTO mcp_call_log (ts, source, server, tool, ok, duration_ms, "
                       "owner) VALUES (datetime('now'), 'worker', 'srv', ?, 1, 5, ?)", (n, own))
    get = two["get"]
    # (the fixture's own "new game ... for son" event is son's too)
    assert [e["message"] for e in get("events?owner=son").json()["events"]
            if e["message"].startswith("ev-")] == ["ev-son"]
    calls = get("tool_calls?executed_code=1&owner=son").json()["tool_calls"]
    assert [c["tool"] for c in calls] == ["son"]
    assert [j["job_id"] for j in get("media?owner=son").json()["jobs"]] == ["img-son"]
    assert {j["job_id"]: j["row_owner"] for j in get("media").json()["jobs"]} == {
        "img-none": "victor", "img-son": "son"}
    s = get("media?owner=son").json()["summary"]
    assert s["last_24h"] == {"succeeded": 1} and s["used_day"] == get("media").json()["summary"][
        "used_day"]                      # the budget is the router's: everyone's use of it
    assert get("media").json()["summary"]["last_24h"] == {"succeeded": 2}
    m = get("mcp-metrics?owner=son").json()
    assert m["totals"]["calls"] == 1 and m["owners"] == ["son", "victor"]
    assert [t["tool"] for t in m["by_tool"]] == ["son"]
    assert get("mcp-metrics").json()["totals"]["calls"] == 2
    r = get("mcp-metrics/recent?owner=son").json()["calls"]
    assert [(x["tool"], x["row_owner"]) for x in r] == [("son", "son")]


def test_the_code_audit_row_gets_its_owner_when_it_is_written(two, monkeypatch):
    from foundry_router import request_context as RC
    from foundry_router.usage import RequestLogger
    monkeypatch.setattr(RC, "project_owner", lambda: ("sonsgame", "son"))
    svc = two["svc"]
    log = RequestLogger(svc.db, client_model="m", persona="P", mode="direct", user_message="")
    log.record_tool_call("run", "sandbox", 5, True, caller="w", arguments={"code": "1"},
                         executes_code=True)
    row = svc.db.query_one("SELECT * FROM tool_call_log ORDER BY id DESC LIMIT 1")
    assert (row["project_id"], row["owner"], row["executed_code"]) == ("sonsgame", "son", 1)


def test_training_views(two):
    svc = two["svc"]
    for pid in ("sonsgame", "victorsgame"):
        svc.db.execute("INSERT INTO training_episodes (episode_id, pipeline_id, project_id, "
                       "task_id, kind, status, data, updated_ts) VALUES (?, 'p', ?, 't', 'k', "
                       "'selected', ?, 1)", ("ep-" + pid, pid, json.dumps(
                           {"episode_id": "ep-" + pid, "project_id": pid})))
        svc.db.execute("INSERT INTO training_datasets (dataset_id, project_id, kind, target, "
                       "path, manifest, uploaded_ts) VALUES (?, ?, 'k', 't', '', '{}', 1)",
                       ("ds-" + pid, pid))
    svc.db.execute("INSERT INTO training_status (pipeline_id, data, updated_ts) VALUES "
                   "('p', ?, 1)", (json.dumps({
                       "projects": {"sonsgame": {}, "victorsgame": {}},
                       "ingest_runs": [{"source_key": "x"}],
                       "gaps": [{"project_id": "sonsgame"}, {"project_id": "victorsgame"}, "bad"],
                       "datasets": [{"project_id": "victorsgame", "dataset_id": "d"}]}),))
    svc.db.execute("INSERT INTO training_status (pipeline_id, data, updated_ts) VALUES "
                   "('odd', '{\"projects\": [\"a\"]}', 1)")
    d = two["get"]("training").json()
    assert {e["episode_id"]: e["row_owner"] for e in d["episodes"]} == {
        "ep-sonsgame": "son", "ep-victorsgame": "victor"}
    assert d["project_owners"]["sonsgame"] == "son" and d["owners"] == ["son", "victor"]
    s = two["get"]("training?owner=son").json()
    assert [e["episode_id"] for e in s["episodes"]] == ["ep-sonsgame"]
    p = next(x for x in s["pipelines"] if x["pipeline_id"] == "p")
    assert list(p["projects"]) == ["sonsgame"] and p["gaps"] == [{"project_id": "sonsgame"}]
    assert p["datasets"] == [] and p["ingest_runs"] == []
    ds = two["get"]("training/datasets?owner=son").json()["datasets"]
    assert [(x["dataset_id"], x["row_owner"]) for x in ds] == [("ds-sonsgame", "son")]
    assert len(two["get"]("training/datasets").json()["datasets"]) == 2


def test_the_captured_calls_of_one_user(two, monkeypatch):
    svc = two["svc"]
    now = __import__("time").time()
    rows = [{"id": i, "project_id": p, "client_id": k, "ts": now, "kind": "backend_call"}
            for i, (p, k) in enumerate((("sonsgame", "ops"), ("", "sonskey"), ("", "ops")), 1)]
    monkeypatch.setattr(type(svc.capture), "records",
                        lambda self, after=0, limit=0, *a, **kw: [r for r in rows
                                                                  if r["id"] > after])
    monkeypatch.setattr(svc.capture, "_store", object(), raising=False)
    from foundry_router import training_prep
    monkeypatch.setattr(training_prep, "capture_top", lambda s: 99)
    monkeypatch.setattr(training_prep, "_session_sets", lambda *a: {})   # no sessions here
    get = two["get"]

    def ids(q):
        r = get("training/capture/download?format=raw" + q)
        assert r.status_code == 200, r.text
        return [json.loads(x)["id"] for x in r.text.splitlines()]
    assert ids("&include_users=1&owner=son") == [1, 2]
    assert ids("&include_users=1&owner=victor") == [3]
    # D15 holds: a user not ticked for the exports stays out unless the admin asks
    assert ids("&owner=son") == []


def test_one_user_sees_no_owner_anywhere(app):
    from fastapi.testclient import TestClient
    svc = app.state.services
    _req(svc, "x")
    with TestClient(app) as c:
        d = c.get(A + "usage").json()
        assert d["owners"] == [] and "row_owner" not in d["requests"][0]
        assert c.get(A + "usage?owner=x").json()["requests"] == []
        assert c.get(A + "events?owner=x").json()["events"] == []
        assert c.get(A + "mcp-metrics?owner=x").json()["totals"]["calls"] == 0
        assert c.get(A + "media?owner=x").json()["jobs"] == []


def test_a_user_reaches_none_of_these_views(two):
    c, _ = two["user"]
    for p in ("usage", "events", "tool_calls", "mcp-metrics", "media", "training"):
        assert c.get(A + p + "?owner=son").status_code in (401, 403, 404), p


def test_the_python_rule_and_the_sql_rule_agree(two):
    svc = two["svc"]
    cases = [(o, p, k) for o in ("", "son", "victor", "left") for p in ("", "sonsgame", "other")
             for k in ("", "ops", "sonskey", "gone")]
    svc.db.execute("CREATE TABLE zz (n INTEGER, owner TEXT, project_id TEXT, client_id TEXT)")
    for n, (o, p, k) in enumerate(cases):
        svc.db.execute("INSERT INTO zz VALUES (?,?,?,?)", (n, o or None, p or None, k or None))
    sql, args = O.row_sql(svc, owner=True, project=True, client=True)
    whose = O.row_owner_fn(svc)
    for r in svc.db.query(f"SELECT *, ({sql}) AS w FROM zz", tuple(args)):
        assert r["w"] == whose(r), cases[r["n"]]


def test_a_code_audit_row_from_before_the_owner_was_kept_is_nobodys(two):
    """Not the first admin's: it may be anyone's."""
    svc = two["svc"]
    svc.db.execute("INSERT INTO tool_call_log (ts, persona, caller, server, tool, ok, duration_ms, "
                   "executed_code) VALUES ('2026', 'P', 'brain', 's', 'old', 1, 5, 1)")
    row = two["get"]("tool_calls?executed_code=1").json()["tool_calls"][0]
    assert row["tool"] == "old" and row["row_owner"] == ""
    assert two["get"]("tool_calls?executed_code=1&owner=victor").json()["tool_calls"] == []


# ----------------------------------------------------------------------------------- pages

@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_picker_on_the_page(tmp_path):
    import subprocess
    s = (STATIC / "index.html").read_text(encoding="utf-8")
    block = s[s.index("/*owner-filter-start*/"):s.index("/*owner-filter-end*/")]
    f = tmp_path / "o.js"
    f.write_text("""
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => "&#" + c.charCodeAt(0) + ";");
const sel = {value: "", onchange: null};
const document = {querySelectorAll: () => [sel]};
""" + block + """
const out = {none: ownerPick([]), all: ownerQ("&"), evil: ownerTag("<b>")};
let drawn = 0; bindOwnerPick(() => drawn++);
sel.value = "a&b"; sel.onchange();
out.q = ownerQ("&"); out.drawn = drawn; out.pick = ownerPick(["a&b", "v"]);
out.kept = ownerStale(["a&b", "v"]); out.stale = ownerStale(["v"]); out.after = ownerQ("&");
console.log(JSON.stringify(out));
""", encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:1500]
    out = json.loads(r.stdout)
    assert out["none"] == "" and out["all"] == "" and "<b>" not in out["evil"]
    assert out["q"] == "&owner=a%26b" and out["drawn"] == 1
    assert '<option value="a&#38;b" selected>' in out["pick"]
    assert out["kept"] is False and out["stale"] is True and out["after"] == ""


def test_every_log_page_asks_with_the_owner():
    s = (STATIC / "index.html").read_text(encoding="utf-8")
    for needle in ('api("usage?limit=100" + ownerQ("&"))', 'api("events?limit=200" + ownerQ("&"))',
                   'executed_code=1&limit=50" + ownerQ("&")', 'api("media?limit=20" + ownerQ("&"))'):
        assert needle in s, needle
    mcp = s[s.index("async function tabMcpMetrics()"):s.index("async function tabUsage()")]
    assert mcp.count('${ownerQ("&")}') >= 2
    tr = s[s.index("async function tabTraining()"):s.index("async function _downloadAdmin(")]
    assert tr.count('ownerQ("&")') == 3 and "include_users=1" in tr


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_all_games_views_carry_the_owner_and_the_filter(tmp_path):
    from tests.test_control_games_v311 import _run
    out = _run(tmp_path, """
S.me = {owners: {projects: {crash: "son"}, first_admin: "victor"}};
add("au", "AS-1", "IMPLEMENTING");
const one = ownerChip("au");
add("crash", "C-1", "IMPLEMENTING");
S.agOwner = "son"; S.view = "queue";
globalThis.qFetch = async pid => ({rows: [pid], tracks: []});
globalThis.qMergeLive = r => r;
globalThis.qLanes = r => [{name: "", now: [{task_id: r[0] + "-Q", state: "READY"}], next: []}];
globalThis.qStatePill = () => ""; globalThis.usageHoldHtml = () => "";
setAllGames(true);
const live = $("#ag-body").innerHTML;
renderAllQueues().then(() => console.log(JSON.stringify({one, live, q: $("#qb-body").innerHTML,
  sum: $("#qb-sum").textContent})));
""")
    assert out["one"] == ""                                     # one owner: nothing to tell apart
    for page, tid in (("live", "C-1"), ("q", "crash-Q")):
        assert tid in out[page] and "AS-1" not in out[page] and "au-Q" not in out[page]
        assert 'title="Owner of crash">son</span>' in out[page]
        assert "<select data-agowner>" in out[page]
    assert out["sum"] == "1 games"
