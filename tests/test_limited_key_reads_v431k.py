"""An admin key that is limited to projects reads its projects' rows on the log pages of the admin
addresses, and a page that is one text for all projects answers which key it needs. An admin key
without a list, and an open page, read what they read before."""
import time

import pytest

from foundry_router import project_limits as PL
from tests.test_coordinator_keys_v431k import GAME, OTHER, H, _bound, env  # noqa: F401

A = "/admin/api/"
LIMITED = ("admin-one", "both")
TS = "2027-01-01T00:00:00+00:00"


@pytest.fixture()
def rows(env):  # noqa: F811
    """A request of each project, and one of no project, with what the router writes beside it."""
    _bound(env)
    db = env["db"]
    from foundry_router.db import utcnow
    now = utcnow()
    db.execute("INSERT INTO request_log (ts, request_id, summary) VALUES (?,'req-none','text-none')", (now,))
    for who, p in (("own", GAME), ("far", OTHER), ("none", "")):
        db.execute("UPDATE request_log SET ts=?, persona='P', served_model='m', summary=? WHERE request_id=?",
                   (now, "text-" + who, "req-" + who))
        db.execute("INSERT INTO interventions (ts, conversation_key, persona, request_id, kind, excerpt) VALUES "
                   "(?,?,'P',?,'dedupe',?)", (now, "talk-" + who, "req-" + who, "text-" + who))
        db.execute("INSERT INTO tool_call_log (ts, tool, arguments, executed_code, project_id) VALUES (?,'run',?,1,?)",
                   (now, "text-" + who, p))
        db.execute("INSERT INTO event_log (ts, level, source, message, project_id) VALUES (?,'info','x',?,?)",
                   (now, "text-" + who, p))
        db.execute("INSERT INTO mcp_call_log (ts, source, server, tool, ok, error, project_id) VALUES "
                   "(?,'chat','srv','run',0,?,?)", (now, "text-" + who, p))
        db.execute("INSERT INTO usage_events (ts, request_id, persona, backend, model, status, project_id, "
                   "session_id, input_tokens, output_tokens) VALUES (?,?,'P','b','m','settled',?,?,1,1)",
                   (time.time(), "req-" + who, p or None, who))
    return env


def _text(env, kind, path):
    r = env["c"].get(A + path, headers=H(kind))
    assert r.status_code == 200, (kind, path, r.text)
    return r.text


LOGS = ("interventions?hours=999999", "interventions/export?hours=999999", "usage", "tool_calls",
        "tool_calls?executed_code=1", "events?limit=2000", "mcp-metrics/recent",
        "routes/edge?kind=ok&src=persona:P&dst=model:m")


@pytest.mark.parametrize("path", LOGS)
def test_a_log_shows_the_keys_projects(rows, path):
    for kind in LIMITED:
        got = _text(rows, kind, path)
        assert "text-own" in got and "text-far" not in got and "text-none" not in got, kind
    got = _text(rows, "full", path)
    assert all("text-" + who in got for who in ("own", "far", "none"))


def test_a_request_id_that_two_projects_used_is_nobodys(rows):
    """A client may send the id of its request itself."""
    rows["db"].execute("INSERT INTO request_log (ts, request_id, project_id) VALUES (?,'req-far',?)", (TS, GAME))
    rows["db"].execute("INSERT INTO request_log (ts, request_id, project_id) VALUES (?,'req-none',?)", (TS, GAME))
    for kind in LIMITED:
        for path in LOGS[:2]:
            got = _text(rows, kind, path)
            assert "text-own" in got and "text-far" not in got and "text-none" not in got
    db = rows["db"]
    assert PL.own_request(db, "req-own", [GAME]) and PL.own_request(db, "req-far", [GAME, OTHER])
    assert not any(PL.own_request(db, x, [GAME]) for x in ("req-far", "req-none", "req-unknown", ""))


def test_one_requests_record(rows):
    c = rows["c"]
    for path in ("requests/req-{}/trace", "dash/journey?id=req-{}"):
        for kind in LIMITED:
            assert c.get(A + path.format("own"), headers=H(kind)).status_code == 200, path
            for who in ("far", "none", "unknown"):
                r = c.get(A + path.format(who), headers=H(kind))
                assert r.status_code == 404 and (who == "unknown" or "projects" in r.text), (path, who, r.text)
        for who in ("own", "far", "none"):
            assert c.get(A + path.format(who), headers=H("full")).status_code == 200, (path, who)


def test_the_work_pages_show_the_keys_projects(rows):
    c = rows["c"]
    for p in (GAME, OTHER):
        r = c.put(f"/v1/foundry/work/tasks/{p}/S-1", headers=H("full"), json={"state": "RUNNING"})
        assert r.status_code == 200, r.text
    for kind in LIMITED:
        d = c.get(A + "work", headers=H(kind)).json()
        assert d["projects"] == [GAME]
        for part in ("tasks", "sessions", "events"):
            assert {x["project_id"] for x in d[part]} <= {GAME}, part
        assert c.get(A + "work?project=" + GAME, headers=H(kind)).json()["projects"] == [GAME]
        assert c.get(A + "work/usage", headers=H(kind)).json()["calls"] == 1
        assert c.get(A + "work/usage?session=far", headers=H(kind)).json()["calls"] == 0
        s = c.get(A + "work/scorecard", headers=H(kind)).json()
        assert {x["project_id"] for x in s["sprints"]} == {GAME} and s["totals"]["sprints"] == 1
        for path in ("work", "work/usage", "work/scorecard"):
            r = c.get(f"{A}{path}?project={OTHER}", headers=H(kind))
            assert r.status_code == 403 and "not limited to projects" in r.json()["error"], path
    assert c.get(A + "work", headers=H("full")).json()["projects"] == [GAME, OTHER]
    assert c.get(A + "work/usage", headers=H("full")).json()["calls"] == 3
    assert c.get(A + "work/scorecard", headers=H("full")).json()["totals"]["sprints"] == 2   # no answer of another key


@pytest.mark.parametrize("path", ["devlog", "lessons", "alerts/digests", "insights", "diagnostics", "media"])
def test_one_text_for_all_projects_needs_a_key_without_a_list(rows, path):
    for kind in LIMITED:
        r = rows["c"].get(A + path, headers=H(kind))
        assert r.status_code == 403 and "admin key that is not limited to projects" in r.text
    assert rows["c"].get(A + path, headers=H("full")).status_code == 200


def test_the_alert_settings_name_no_sent_alert(rows):
    svc = rows["svc"]
    svc.control.raise_alert("k", "x", "critical", "text-far", "text-far", {})
    assert "text-far" in _text(rows, "full", "alerts/settings")
    for kind in LIMITED:
        assert "text-far" not in _text(rows, kind, "alerts/settings")


def test_the_error_lines_of_every_project_are_empty(rows, monkeypatch):
    """What the pages count stays; the line that may quote a request does not come along."""
    db, svc = rows["db"], rows["svc"]
    from foundry_router.db import utcnow
    db.execute("INSERT INTO agent_runs (ts, agent, mode, status, error) VALUES (?,'a','tool','failed','text-far')", (utcnow(),))
    db.execute("INSERT INTO brain_calls (ts, purpose, model, latency_ms, outcome, reason) VALUES (?,'p','m',1,'failed','text-far')",
               (utcnow(),))
    monkeypatch.setattr(svc.pool, "backend_status", lambda: [
        {"name": "b", "type": "ollama", "url": "http://192.0.2.8", "models": [], "busy": 0, "enabled": True,
         "healthy": False, "last_error": "text-far"}])
    svc.__dict__.pop("_dash", None)
    monkeypatch.setattr(svc.health, "status", lambda: [{"backend": "b", "reachable_error": "text-far",
                                                        "last_error": {"model": "m", "detail": "text-far"}}])
    from foundry_router.config import MCPServerConfig
    svc.config_store.config.mcp_servers.append(MCPServerConfig(name="srv", url="http://192.0.2.9/mcp"))
    monkeypatch.setattr(svc.mcp, "usage", lambda: {"srv": {"calls": 1, "last_error": "text-far"}})
    for path in ("activity", "status", "setup/wizard", "agent-runs", "brain/metrics", "dash", "dash/calls?server=srv",
                 "health/functional", "mcp_servers", "perf/advisor"):
        for kind in LIMITED:
            got = _text(rows, kind, path)
            assert "text-far" not in got and len(got) > 50, (path, kind)
        assert "text-far" in _text(rows, "full", path), path
    r = rows["c"].get(A + "agent-runs", headers=H("both")).json()["recent"][0]
    assert (r["agent"], r["status"], r["error"]) == ("a", "failed", "")
    from foundry_router import client_auth as CA
    have = {getattr(x, "path", "") for x in rows["app"].routes}
    assert {A + p for p in CA.ERROR_LINES} <= have


def test_the_sums_of_the_tool_calls(rows):
    for kind, n in (("admin-one", 1), ("both", 1), ("full", 3)):
        assert rows["c"].get(A + "mcp-metrics", headers=H(kind)).json()["totals"]["calls"] == n


def test_an_open_page_shows_everything(rows):
    rows["svc"].config_store.save(lambda raw: raw["client_auth"].update(protect_admin=False))
    for path in (*LOGS, "work", "devlog", "lessons", "alerts/digests"):
        got = _text(rows, "admin-one", path)
        assert path not in LOGS or "text-far" in got, path


def test_the_alerts_page_opens_without_the_digests():
    import pathlib
    html = (pathlib.Path(__file__).resolve().parents[1] / "foundry_router/ui/static/index.html").read_text(encoding="utf-8")
    page = html[html.index("async function tabAlerts("):]
    assert "if (e.status === 403) return {digests: [], no: e.message}; throw e;" in page[:600]
    assert 'esc(g.no || "No digest yet.")' in page[:6000]
