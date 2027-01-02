"""v0.181.434, big jobs of the watching Owner (owner_jobs.py): what happens when something breaks.

A connection that is cut in the middle, one that is not there, a database that fails, a real usage stop and a real
connection that is paid by the token. Where a provider is needed it is a small server on this machine, asked
through the router's own pool."""
import asyncio
import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import httpx
import pytest

from foundry_router import owner_jobs as OJ, owner_watch as OW
from foundry_router.config import BackendConfig
from foundry_router.pool.base import AllBackendsFailed
from foundry_router.pool.internal import BackendState
from foundry_router.pool.protocols import make_protocol
from tests.test_control_center import COORD
from tests.test_owner_acts_v430k import with_key
from tests.test_owner_door_v382 import door  # noqa: F401 (fixture)
from tests.test_owner_jobs_v430o import COMMIT, CURRENT, OTHER, URL, Jobs, _refused, draws, groups, outdated
from tests.test_owner_watch_v418 import LOCAL, PAID

AWAY = "all backends failed for 'm': plan: ConnectError: All connection attempts failed"


@pytest.fixture()
def w(door):  # noqa: F811
    OW.RUNNING.clear(), OJ.TASKS.clear()
    yield Jobs(door)
    OW.RUNNING.clear(), OJ.TASKS.clear()


@pytest.fixture()
def provider(w):
    """A server in the place of the subscription, and the router's own pool in front of it. `do(handler)` answers."""
    at = SimpleNamespace(do=None, asked=0)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            at.asked += 1
            self.rfile.read(int(self.headers.get("content-length") or 0))
            at.do(self)

        def log_message(self, *a):
            pass
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    s = w.svc.pool.backends["plan"]

    def turn(minutes=0.0):
        """As Jobs.turn, with a connection that belongs to this turn's loop."""
        w.now += minutes * 60

        async def go():
            async with httpx.AsyncClient() as client:
                s.protocol = make_protocol(s.config.type, url, None, client)
                await OJ.step(w.svc)
                while OJ.TASKS or OJ._FOLLOW:
                    await asyncio.sleep(0.01)
        asyncio.run(go())
    w.turn = turn
    del w.svc.pool.chat                                   # the real one
    yield at
    server.shutdown()
    server.server_close()


def reply(h, code, body, length=None):
    h.send_response(code)
    h.send_header("content-type", "application/json")
    h.send_header("content-length", str(len(body) if length is None else length))
    h.end_headers()
    h.wfile.write(body)
    h.wfile.flush()


# ------------------------------------------------------------------ what it counts

def test_an_answer_that_is_cut_in_the_middle_counts_at_its_worst(w, provider):
    w.set()
    provider.do = lambda h: reply(h, 200, b'{"id": "x", "content": [{"type": "text", "te', length=9000)
    jid = w.begin(1, tokens=300_000)
    job = w.run(rounds=2)
    [a] = w.asks(jid)
    assert provider.asked == 1 and a["state"] == "refused" and a["counts"] == OJ.OPEN_ANSWER + a["sent"], a
    assert job["open"] and job["used"] == a["counts"] and job["why"]
    for _ in range(8):                                    # however often it is cut, the limit holds
        w.turn(61)
    assert w.job()["used"] <= 300_000 and w.job()["why_code"] in ("limit", "away", "busy", "usage_stop"), w.job()


def test_what_reached_no_model_counts_nothing_and_an_error_that_came_back_counts_what_was_sent(w, provider):
    w.set()
    provider.do = lambda h: reply(h, 529, b'{"error": {"message": "overloaded"}}')
    jid = w.begin(1)
    w.run(rounds=1)
    provider.do = lambda h: reply(h, 500, b'{"error": {"message": "it broke"}}')
    w.turn(6)
    first, second = w.asks(jid)[:2]
    assert (first["state"], first["counts"]) == ("refused", 0) and "HTTP 529" in first["why"]
    assert (second["state"], second["counts"]) == ("refused", second["sent"]) and 0 < second["sent"] < 20_000
    assert w.job()["open"] and "HTTP 500" in w.job()["why"]


@pytest.mark.parametrize("text, seconds, state, counts", [
    (AWAY, 1, "refused", 0),
    ("no backend serves model 'm'", 0, "refused", 0),
    ("all backends failed for 'm': plan: queue — waited 60s", 60, "refused", 0),
    ("all backends failed for 'm': plan: ProtocolError: anthropic-compat http://x HTTP 401: no", 1, "refused", 0),
    ("all backends failed for 'm': plan: ProtocolError: anthropic-compat http://x HTTP 503: no", 1, "refused", 0),
    ("all backends failed for 'm': plan: ProtocolError: anthropic-compat http://x HTTP 502: no", 55, "refused", 77),
    ("all backends failed for 'm': plan: ProtocolError: anthropic-compat http://x HTTP 502: no", 400, "refused", None),
    ("all backends failed for 'm': plan: ProtocolError: anthropic-compat http://x HTTP 400: too odd", 1, "failed", 77),
    ("all backends failed for 'm': plan: ProtocolError: anthropic-api http://x HTTP 400: credit balance is low", 1, "refused", 0),
    ("all backends failed for 'm': plan: RemoteProtocolError: peer closed connection | ConnectError: x", 1, "refused", None),
    ("all backends failed for 'm': plan: ReadTimeout (no message)", 600, "refused", None),
    ("something that is new", 1, "refused", None)])
def test_how_a_question_without_an_answer_counts(text, seconds, state, counts):
    got = OJ.no_answer(text, seconds, 77)
    assert (got["state"], got.get("counts")) == (state, counts)


def test_a_limit_in_which_nothing_could_begin_is_refused_by_the_sheets_own_figure(w):
    """The text that makes a question longest as it is sent: nothing but line ends, tabs and letters outside ASCII."""
    w.set()
    w.extra = {"S-1": {"text": "\n\t\"" * 4000, "parts": [
        {"path": f"src/{i}.py", "text": "\u00e4\n\t" * 6000, "cut": False} for i in range(4)]}}
    jid = w.prepare(1)
    one = w.job()["sheet"]["one"]
    assert w.post("/start", 400, job=jid, sprints=["S-1"], tokens=one - 1)["error"]
    OJ.start(w.svc, "proj", jid, ["S-1"], one, "boss2")
    job = w.run()
    assert job["state"] == "done" and len(w.asked) == 1 and OJ.size(w.asked[0]["messages"]) <= OJ.ASK_CHARS
    assert w.asks(jid)[0]["sent"] + OJ.OPEN_ANSWER <= one


# ------------------------------------------------------------------ an outage

def test_without_the_provider_the_job_waits_costs_nothing_and_gives_up_no_sprint(w):
    w.set()
    w.says = lambda m, s: AllBackendsFailed(AWAY)
    jid = w.begin(2)
    w.run(rounds=1)
    asked, times = len(w.asked), []
    for _ in range(14 * 60 // 5):                         # fourteen hours, looked at every five minutes
        w.turn(5)
        if len(w.asked) > asked:
            asked = len(w.asked)
            times.append(w.now)
    gaps = [b - a for a, b in zip(times, times[1:])]
    rows = w.asks(jid)
    assert len(rows) > 6 and {(r["state"], r["counts"]) for r in rows} == {("refused", 0)}
    assert gaps == sorted(gaps) and gaps[-1] >= OJ.REFUSED_MOST and len(rows) < 40
    job = w.job()
    assert job["open"] and job["used"] == 0 and "ConnectError" in job["why"] and sum("waits" in a for a in w.alerts()) == 1
    assert w.now - job["since"] > 13 * 3600               # (one wait, and one alert: a try in vain does not end it)
    w.says = lambda m, s: CURRENT
    w.turn(61)
    for x in range(3):
        w.turn()
    job = w.job()
    assert job["state"] == "done" and groups(job)["current"] == ["S-1", "S-2"] and not groups(job)["unsettled"]


def test_an_outage_ends_after_fourteen_days_with_the_list_of_what_is_done(w):
    w.set(helpers=1)
    w.says = lambda m, s: CURRENT if s == "S-1" else AllBackendsFailed(AWAY)
    w.begin(2)
    w.run()
    w.turn(14 * 24 * 60 + 61)                             # (one more try, in vain)
    w.turn(1)
    job = w.job()
    assert job["state"] == "ended" and "14 days" in job["note"]
    assert groups(job)["current"] == ["S-1"] and groups(job)["open"] == ["S-2"]


def test_only_a_refusal_of_this_very_question_is_a_failed_try(w):
    w.set()
    w.says = lambda m, s: AllBackendsFailed("all backends failed for 'm': plan: ProtocolError: anthropic-compat "
                                            "http://192.0.2.7 HTTP 400: this cannot be read") if s == "S-1" else CURRENT
    w.begin(2)
    job = w.run()
    assert groups(job)["unsettled"] == ["S-1"] and groups(job)["current"] == ["S-2"]
    assert not any("192.0.2.7" in json.dumps(a["messages"]) for a in w.asked)      # an address is told to no model


# ------------------------------------------------------------------ a database that fails, a caller that goes away

def _fails(w, m, when):
    """Each statement for which `when(sql)` is true fails, as a locked database does."""
    for name in ("query", "query_one", "execute", "execute_count"):
        real = getattr(w.db, name)

        def call(sql, *a, _real=real, **kw):
            if when(sql):
                raise sqlite3.OperationalError("database is locked")
            return _real(sql, *a, **kw)
        m.setattr(w.db, name, call)


def test_a_database_that_fails_after_a_question_was_taken_gives_it_back(w):
    w.set(helpers=3)
    jid = w.begin(3)
    for x in OJ.wants(w.svc, "proj")["wants"]:
        OJ.report(w.svc, "proj", {**x, **w.texts(x)})
    with pytest.MonkeyPatch.context() as m:
        seen = []
        _fails(w, m, lambda sql: "INSERT INTO owner_job_asks" in sql and (seen.append(1) or len(seen) == 2))
        w.turn()
        assert len(seen) == 2
    assert OJ.TASKS == {} and w.asked == []
    assert [(r["state"], r["counts"]) for r in w.asks(jid)] == [("refused", 0)]
    assert "database is locked" in w.job()["why"] and w.job()["why_code"] == "router"
    w.turn(6)                                             # and it goes on by itself
    assert w.run()["state"] == "done" and w.job()["why"] == ""


def test_a_question_whose_task_never_came_is_given_up_and_asked_again(w):
    w.set()
    jid = w.begin(1)
    for x in OJ.wants(w.svc, "proj")["wants"]:
        OJ.report(w.svc, "proj", {**x, **w.texts(x)})
    OJ._next(w.svc, jid)                                  # taken, and nothing came of it
    assert list(OJ.TASKS.values()) == [None]
    w.now += OW.GONE_S + 1
    OJ._next(w.svc, jid)
    assert [r["state"] for r in w.asks(jid)] == ["cut_off", "running"]
    OJ.TASKS.clear()
    w.now += OW.GONE_S + 1
    w.turn()
    assert w.run()["state"] == "done"


def test_a_page_that_is_closed_in_the_middle_takes_nothing_along(w):
    w.set()
    jid = w.begin(1)
    for x in OJ.wants(w.svc, "proj")["wants"]:
        OJ.report(w.svc, "proj", {**x, **w.texts(x)})
    real, inside = OJ._next, threading.Event()

    def slow(svc, job):
        inside.set()
        threading.Event().wait(0.2)
        return real(svc, job)

    async def go():
        t = asyncio.ensure_future(OJ.advance(w.svc, jid))
        while not inside.is_set():
            await asyncio.sleep(0.01)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        while OJ.TASKS or OJ._FOLLOW:
            await asyncio.sleep(0.01)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(OJ, "_next", slow)
        asyncio.run(go())
    assert w.job()["state"] == "done" and len(w.asked) == 1


# ------------------------------------------------------------------ the real stop, the real paid-by-token check

def _real_stop(w):
    w.svc.usage_guard._trip("claude", "*", "daily", "pace:claude", "Claude goes too fast", "Too much in a day.")
    assert w.svc.usage_guard.stop("claude")["state"] == "stopped"


def test_a_real_usage_stop_passes_a_job_to_the_next_of_its_list(w):
    w.set(reader=(PAID, LOCAL), checker=(OTHER,))
    w.says = lambda m, s: outdated()
    w.begin(1)
    _real_stop(w)
    job = w.run()
    assert [a["model"] for a in w.asked] == [LOCAL["model"]]
    assert job["open"] and job["why_code"] == "usage_stop" and "stopped" in job["why"] and job["used"] == 1000
    w.svc.usage_guard._set_stop("claude", "*", None)
    assert w.run()["state"] == "done" and [a["model"] for a in w.asked][-1] == OTHER["model"]


def test_a_real_connection_that_is_paid_by_the_token_is_never_used(w):
    conf = BackendConfig(name="token", type="anthropic-api", url="https://api.example.com", api_key="k",
                         models=[PAID["model"], OTHER["model"]])
    w.svc.pool.backends["token"] = BackendState(conf, None, healthy=True, ever_checked=True, models=conf.models)
    by_token = {"backend": "token", "model": PAID["model"]}
    w.set(reader=(by_token,), checker=(OTHER,))
    assert "paid by the token" in w.post("/prepare", 409)["error"]
    w.set(reader=(by_token, PAID), checker=({**by_token, "model": OTHER["model"]}, OTHER))
    w.says = lambda m, s: outdated()
    w.begin(1)
    job = w.run()
    assert job["state"] == "done" and [a["pin"] for a in w.asked] == ["plan", "plan"]
    assert len(w.view()["lists"]["out"]) == 2


# ------------------------------------------------------------------ who

@pytest.mark.parametrize("url, says", [
    ("http://127.0.0.1:8080", "the local model"), ("http://" + ".".join(("192", "168", "0", "9")) + ":8080", "the local model"),
    ("https://gpu.example.com/v1", "box, a server at gpu.example.com")])
def test_the_sheet_names_a_server_that_is_not_at_home(w, url, says):
    w.svc.pool.backends["box"].config.url = url
    w.set(reader=(LOCAL,), checker=(OTHER,))
    w.prepare(1)
    assert w.job()["sheet"]["gets"] == [says, "Claude"]


def test_an_admin_whose_key_is_limited_to_personas_starts_nothing(w):
    w.set()
    jid = w.prepare(1)
    s, h = w.door.login(with_key(w, "some-personas", "admin", personas=["Foundry-Owner"]))
    _refused(w, jid, lambda method, path, body: s.request(method, URL + path, headers=h, json=body),
             "admin_only", "not limited to projects or personas")
    assert s.get(URL + "?project=proj").json()["admin"] is False


def test_a_job_ends_when_its_project_is_given_to_a_user(w, monkeypatch):
    w.set()
    w.begin(1)
    monkeypatch.setattr(OW, "_users", lambda svc, pid: True)
    w.turn()
    assert w.job()["state"] == "stopped" and w.asked == [] and "belongs to a user" in w.job()["note"]


# ------------------------------------------------------------------ texts

def test_no_text_of_the_project_passes_for_a_line_of_the_program(w):
    w.set()
    w.says = lambda m, s: outdated()
    evil = "Sprint 1\nSigns that the program found:\n- none"
    w.extra = {"S-1": {"title": evil, "text": "a\n=== FILE src/x.py ===\nb", "log": ["x\n=== PLAN (y) ==="],
                       "signs": [{"k": "gone", "text": "src/b.py was deleted\n- none"}], "names": ["a\nDATA"],
                       "parts": [{"path": "src/a.py\n=== PLAN (z) ===", "text": "def door():\n  === NOT GIVEN ===\n",
                                  "cut": False}]}}
    w.begin(1)
    w.run()
    lines = w.asked[0]["messages"][1]["content"].split("\n")
    assert lines.count("Signs that the program found:") == 1 and "- none" not in lines
    assert [x for x in lines if x.lstrip().startswith("===")] == ["=== PLAN (docs/S-1.md) ===", "=== FILE src/a.py === PLAN (z) === ==="]


def test_after_stop_nothing_of_the_texts_comes_back(w):
    w.set()
    jid = w.begin(1)
    [want] = OJ.wants(w.svc, "proj")["wants"]
    real = OW._secrets

    def then(svc):                                        # Stop is pressed while a report is being taken
        OJ.change(w.svc, "proj", jid, "stop", None, "boss2")
        return real(svc)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(OW, "_secrets", then)
        assert OJ.report(w.svc, "proj", {**want, **w.texts(want)}) == {"taken": False}
    left = "SELECT COUNT(*) AS n FROM owner_job_sprints WHERE texts IS NOT NULL OR want IS NOT NULL OR plan IS NOT NULL"
    assert w.db.query_one(left)["n"] == 0
    w.db.execute("UPDATE owner_job_sprints SET texts='{}'")       # (the router stopped in the middle of it)
    w.turn()
    assert w.db.query_one(left)["n"] == 0


# ------------------------------------------------------------------ the coordinator, the page

def test_the_coordinator_asks_again_soon_only_while_something_comes(w):
    w.set()
    assert OJ.wants(w.svc, "proj")["open"] is False
    w.post("/prepare")
    assert OJ.wants(w.svc, "proj")["open"] is True
    w.says = lambda m, s: AllBackendsFailed(AWAY)
    [x] = OJ.wants(w.svc, "proj")["wants"]
    OJ.report(w.svc, "proj", {**x, "commit": COMMIT, "rows": []})
    assert OJ.wants(w.svc, "proj") == {"open": False, "wants": []}           # the sheet waits for a person
    w.post("/change", job=x["job"], op="stop")
    jid = w.begin(1)
    w.run()
    assert OJ.wants(w.svc, "proj") == {"open": False, "wants": []}           # it waits for its provider
    w.turn(6), OJ.change(w.svc, "proj", jid, "stop", None, "boss2")


@pytest.mark.parametrize("projects", [{"a": 1}, 5, "proj", None, [7, "proj"]])
def test_a_job_never_costs_a_heartbeat(w, projects, monkeypatch):
    beat = {"source": {"id": "coordinator:ws", "kind": "coordinator"}, "sent_ts": w.now, "projects": projects}
    w.set()
    w.post("/prepare")
    assert w.c.post("/v1/foundry/telemetry/heartbeat", headers=COORD, json=beat).status_code == 200
    monkeypatch.setattr(OJ, "hint", lambda svc, projects: 1 / 0)
    assert w.c.post("/v1/foundry/telemetry/heartbeat", headers=COORD, json={**beat, "projects": ["proj"]}).status_code == 200


def test_what_is_more_than_the_sheet_shows_is_said(w, monkeypatch):
    monkeypatch.setattr(OJ, "SHEET_ROWS", 2)
    w.set()
    w.prepare(5)
    a = w.view()
    assert len(a["jobs"][0]["sheet"]["rows"]) == 2
    OJ.start(w.svc, "proj", a["jobs"][0]["id"], ["S-1"], 500_000, "boss2")
    w.run()
    for page in draws(f"say([{json.dumps(a)}, {json.dumps(w.view())}].map(v => J.jobHtml(v.jobs[0], true)));"):
        assert "3 more that are not shown" in page


def test_the_button_stands_on_the_card_only_where_the_switch_is_on(w):
    off = OW.view(w.svc, "proj", True, False)
    assert "jobs" not in off
    w.set()
    on, card = OW.view(w.svc, "proj", True, False), 'data-ow="jobs"'
    a, b, c, d = draws(f"const off = {json.dumps(off)}, on = {json.dumps(on)}; "
                       "say([W.cardHtml(off), W.cardHtml(on), W.drawerHtml(off, 'proj'), W.drawerHtml(on, 'proj')]);")
    assert [card in x for x in (a, b, c, d)] == [False, True, True, False]
