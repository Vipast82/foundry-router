"""A coordinator's key made by hand whose list lacks a project its coordinator runs: the router says
so, and lets through what it had seen with that key before this release, until an admin adds the
project or keeps the list."""
import time

import pytest

from foundry_router import client_auth as CA
from foundry_router import key_projects as K
from foundry_router import machines as M
from foundry_router.client_keys import hash_key
from foundry_router.control_center import CONTRACT
from tests.test_coordinator_keys_v431k import GAME, OTHER, SSH, T, W, H, _let_in, _register, _ssh, env  # noqa: F401

NEW = "game-three"
CL = "/admin/api/setup/clients"


def _beats(env, kind, projects, sid=None):  # noqa: F811
    r = env["c"].post("/v1/foundry/telemetry/heartbeat", headers=H(kind), json={
        "contract": CONTRACT, "source": {"id": sid or "coordinator:" + kind, "kind": "coordinator"},
        "sent_ts": time.time(), "projects": projects})
    assert r.status_code == 200, r.text


def _before_the_update(env, kinds=("hand", "both"), seen=(GAME, OTHER), reports=(GAME, OTHER)):  # noqa: F811
    """What the router wrote while the release before this one ran; then the first start of this one."""
    for k in kinds:
        for p in seen:
            env["svc"].work.bind({"session_id": f"{k}-{p}", "project_id": p, "task_id": "S-1"}, client_id=k)
        _beats(env, k, list(reports))
    env["db"].execute("DELETE FROM key_projects")
    K.first_start(env["svc"])


def _alert(env, kind):  # noqa: F811
    return env["db"].query_one("SELECT * FROM cc_alerts WHERE dedupe_key=?", (f"{K.KIND}:{kind}",))


def _change(env, kind, **kv):  # noqa: F811
    r = env["c"].patch(f"{CL}/{kind}", headers=H("full"), json=kv)
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("kind", ["hand", "both"])
def test_what_ran_before_goes_on_and_is_named(env, kind):  # noqa: F811
    svc, c, h = env["svc"], env["c"], H(kind)
    _before_the_update(env)
    assert K.noted(svc, kind) == [OTHER]
    r = _register(env, kind, "pc", _ssh(1))
    assert len(r.json()["slots"]) == 4 and f"({OTHER} goes on for now)" in r.json()["held"]
    assert all(_ssh(1) in _let_in(env, s) for s in ("s1", "s2", "s3", "s4"))
    env["db"].execute("INSERT INTO request_log (ts, request_id, project_id, work_task_id, role, outcome) VALUES "
                      "('2027-01-01T00:00:00+00:00','req-far',?,'S-1','implementer','ok')", (OTHER,))
    for method, path, body in (("POST", W + "sessions", {"session_id": "n1", "project_id": OTHER, "task_id": "S-1"}),
                               ("PUT", W + f"tasks/{OTHER}/S-1", {"state": "REVIEWING"}),
                               ("POST", W + "sessions/n1/end", {"outcome": "ok"}),
                               ("POST", T + "outcomes", {"label": "gate_pass", "project_id": OTHER, "task_id": "S-1"}),
                               ("POST", T + "grades", {"project_id": OTHER, "task_id": "S-1", "rows": []})):
        r = c.request(method, path, headers=h, json=body)
        assert r.status_code == 200, (path, r.text)
    assert c.post(W + "events", headers=h, json={"events": [{"project_id": OTHER, "type": "x"}]}).json() == {
        "ok": True, "recorded": 1}
    # named: the page and one alert, which a project limited sign-in does not see
    assert c.get(CL, headers=H("full")).json()["lacks"][kind] == {"noted": [OTHER], "others": []}
    K.check(svc)
    K.check(svc)
    a = _alert(env, kind)
    assert a["status"] == "new" and OTHER in a["detail"] and "goes on for now" in a["detail"]
    assert a["alert_id"] in {x["alert_id"] for x in svc.control.alerts([], "open")}
    assert a["alert_id"] not in {x["alert_id"] for x in svc.control.alerts([GAME], "open")}


@pytest.mark.parametrize("kind", ["hand", "both"])
def test_what_was_refused_before_stays_refused(env, kind):  # noqa: F811
    _before_the_update(env)
    c = env["c"]
    r = c.post("/v1/foundry/control/workstation-active", headers=H(kind), json={"project": OTHER, "name": "pc"})
    assert r.status_code == 403, r.text
    assert c.get(W + f"sessions/hand-{OTHER}/served", headers=H(kind)).status_code == 403
    if kind == "both":
        assert c.get(CL, headers=H(kind)).status_code == 403
        assert c.get("/admin/api/training/datasets", headers=H(kind)).json()["datasets"] == []


@pytest.mark.parametrize("kind", ["hand", "both"])
def test_what_a_coordinator_says_opens_nothing(env, kind):  # noqa: F811
    svc, c = env["svc"], env["c"]
    _before_the_update(env, seen=(GAME,), reports=(GAME, OTHER))          # said, and never seen
    assert K.noted(svc, kind) == []
    _before_the_update(env, seen=(GAME, OTHER), reports=(GAME,))          # seen once, not run any more
    assert K.noted(svc, kind) == [] and K.missing(svc) == {}
    _before_the_update(env)
    _beats(env, kind, [GAME, OTHER, NEW])
    svc.work.bind({"session_id": "x", "project_id": NEW}, client_id=kind)
    K.first_start(svc)                                                     # the next start
    assert K.noted(svc, kind) == [OTHER] and K.missing(svc)[kind] == {"noted": [OTHER], "others": [NEW]}
    K.check(svc)
    assert f"{NEW}: not let through" in _alert(env, kind)["detail"]
    assert M.workstation_projects(svc, kind) == [GAME, OTHER]
    if kind == "both":
        assert c.post(W + "sessions", headers=H(kind), json={"session_id": "n", "project_id": NEW}).status_code == 403
        assert c.post(T + "grades", headers=H(kind), json={"project_id": NEW, "task_id": "S", "rows": []}).status_code == 403


def test_adding_it_to_the_list_or_keeping_the_list_settles_it(env):  # noqa: F811
    svc, c = env["svc"], env["c"]
    _before_the_update(env)
    for k in ("hand", "both"):
        _beats(env, k, [GAME, OTHER, NEW])
    K.check(svc)
    _change(env, "hand", projects=[GAME, NEW])                 # one of two: the other goes on
    assert K.missing(svc)["hand"] == {"noted": [OTHER], "others": []}
    _change(env, "hand", projects=[GAME, NEW, OTHER])
    r = c.post(f"{CL}/both/keep-to-list", headers=H("full"))
    assert r.status_code == 200 and sorted(r.json()["without"]) == sorted([OTHER, NEW]), r.text
    K.check(svc)
    assert K.missing(svc) == {} and [_alert(env, k)["status"] for k in ("hand", "both")] == ["resolved"] * 2
    assert K.noted(svc, "both") == [] and M.workstation_projects(svc, "both") == [GAME]
    assert c.post(W + "sessions", headers=H("both"), json={"session_id": "n", "project_id": OTHER}).status_code == 403
    _beats(env, "both", [GAME, OTHER, "game-four"])            # a project that is new again is named again
    K.check(svc)
    assert K.missing(svc)["both"]["others"] == ["game-four"] and _alert(env, "both")["status"] == "new"
    assert c.post(f"{CL}/nobody/keep-to-list", headers=H("full")).status_code == 404
    for k in ("both", "hand", "admin-one"):
        assert c.post(f"{CL}/both/keep-to-list", headers=H(k)).status_code == 403, k


@pytest.mark.parametrize("change", ["rotate", "scopes", "off", "fewer"])
def test_a_key_that_changes_has_nothing_noted(env, change):  # noqa: F811
    svc = env["svc"]
    svc.config_store.save(lambda raw: [k.update(projects=[GAME, "game-old"]) for k in raw["clients"] if k["name"] == "hand"])
    _before_the_update(env, kinds=("hand",))
    assert K.noted(svc, "hand") == [OTHER]
    if change == "rotate":
        assert env["c"].post(f"{CL}/hand/rotate", headers=H("full")).status_code == 200
    else:
        _change(env, "hand", **{"scopes": {"scopes": ["orchestration"]}, "off": {"enabled": False},
                                "fewer": {"projects": [GAME]}}[change])
    assert K.noted(svc, "hand") == []
    K.check(svc)
    _change(env, "hand", scopes=["inference", "orchestration"], enabled=True, projects=[GAME, "game-old"])
    assert K.noted(svc, "hand") == [] and (change == "off" or K.missing(svc)["hand"]["others"] == [OTHER])


THERE_AND_BACK = {"projects": ([GAME, OTHER], [GAME]), "enabled": (False, True),
                  "scopes": (["orchestration"], ["inference", "orchestration"])}


@pytest.mark.parametrize("field", list(THERE_AND_BACK))
def test_a_change_and_back_before_the_next_check_ends_it_too(env, field):  # noqa: F811
    svc, (there, back) = env["svc"], THERE_AND_BACK[field]
    _before_the_update(env, reports=(GAME, OTHER, NEW), seen=(GAME, OTHER, NEW))
    assert sorted(K.noted(svc, "hand")) == sorted([OTHER, NEW])
    _change(env, "hand", **{field: there})
    _change(env, "hand", **{field: back})
    assert OTHER not in K.noted(svc, "hand") and OTHER in K.missing(svc)["hand"]["others"]
    assert M.workstation_projects(svc, "hand") == [GAME] + K.noted(svc, "hand")
    assert K.noted(svc, "hand") == []                          # a list that loses a project ends it for the key
    K.first_start(svc)
    K.check(svc)
    assert K.noted(svc, "hand") == [] and sorted(K.noted(svc, "both")) == sorted([OTHER, NEW])
    _change(env, "both", projects=[GAME, OTHER], note="n")     # another one of the two goes on
    _change(env, "both", note="m")
    assert K.noted(svc, "both") == [NEW]


CHANGES = {"off": ({"enabled": False}, {"enabled": True}, "it was turned off"),
           "scopes": ({"scopes": ["admin", "orchestration", "inference"]}, None, "its scopes were changed"),
           "rotate": (None, None, "it got a new key")}


@pytest.mark.parametrize("change", list(CHANGES))
@pytest.mark.parametrize("answered", ["new", "acknowledged", "dismissed"])
def test_a_change_that_ends_it_says_why_and_alerts_anew(env, change, answered):  # noqa: F811
    svc, c, (there, back, why) = env["svc"], env["c"], CHANGES[change]
    _before_the_update(env)
    K.check(svc)
    svc.db.execute("UPDATE cc_alerts SET status=?, ack_ts=? WHERE dedupe_key='key_projects:both'",
                   (answered, time.time() if answered == "acknowledged" else None))
    for body in (there, back):
        if body:
            _change(env, "both", **body)
    h = H("both")
    if change == "rotate":
        h = {"Authorization": "Bearer " + c.post(f"{CL}/both/rotate", headers=H("full")).json()["key"]}
    K.check(svc)
    K.check(svc)
    assert _alert(env, "both")["status"] == "resolved"
    a = _alert(env, "both:ended")
    assert a["status"] == "new" and "was changed" in a["title"] and f"({why}): add it to the key's list" in a["detail"]
    assert why in c.get(CL, headers=H("full")).json()["lacks"]["both"]["ended"]
    r = c.post(W + "sessions", headers=h, json={"session_id": "n", "project_id": OTHER})
    assert r.status_code == 403 and why in r.json()["error"] and "add it" in r.json()["error"], r.text
    r = c.post(W + "sessions", headers=h, json={"session_id": "n", "project_id": NEW})
    assert r.status_code == 403 and why not in r.text
    r = c.post(SSH, headers=h, json={"name": "pc", "public_key": _ssh(1)})
    assert why in r.json()["held"] and "goes on" not in r.json()["held"], r.text
    _change(env, "both", projects=[GAME, OTHER])
    K.check(svc)
    assert _alert(env, "both:ended")["status"] == "resolved" and "both" not in K.missing(svc)
    assert why not in c.post(SSH, headers=h, json={"name": "pc", "public_key": _ssh(1)}).json()["held"]


def test_another_name_in_the_file_ends_it_and_says_so(env):  # noqa: F811
    svc = env["svc"]
    _before_the_update(env)
    svc.config_store.save(lambda raw: [k.update(name="hand-2") for k in raw["clients"] if k["name"] == "hand"])
    _beats(env, "hand", [GAME, OTHER], sid="coordinator:pc2")              # the same key value
    assert K.noted(svc, "hand-2") == [] and "its name was changed from hand" in K.missing(svc)["hand-2"]["ended"]
    assert env["c"].post(f"{CL}/hand-2/keep-to-list", headers=H("full")).status_code == 200
    assert K.missing(svc).get("hand-2") is None


def test_an_unreadable_row_is_that_ones_alone(env):  # noqa: F811
    svc, db = env["svc"], env["db"]
    _before_the_update(env)
    for text in ("{not json", "[1, 2]", '{"projects": {"a": 1}}', ""):
        db.execute("UPDATE cc_sources SET detail=? WHERE client_id='hand'", (text,))
        db.execute("DELETE FROM key_projects")
        K.first_start(svc)
        assert K.noted(svc, "hand") == [] and K.noted(svc, "both") == [OTHER], text
        r = env["c"].get(CL, headers=H("full"))
        assert r.status_code == 200 and list(r.json()["lacks"]) == ["both"], text
    db.execute("UPDATE key_projects SET listed='{', noted='{' WHERE client='both'")
    assert env["c"].get(CL, headers=H("full")).json()["lacks"]["both"] == {"noted": [], "others": [OTHER]}
    K.check(svc)
    assert [r["client"] for r in db.query("SELECT client FROM key_projects")] == [""]


def test_one_key_that_cannot_be_compared_stops_no_other(env, monkeypatch):  # noqa: F811
    real = K._reported
    with monkeypatch.context() as m:
        m.setattr(K, "_reported", lambda svc, name: 1 / 0 if name == "hand" else real(svc, name))
        _before_the_update(env)
    assert K.noted(env["svc"], "hand") == [] and K.noted(env["svc"], "both") == [OTHER]


def test_an_enrolled_pc_with_a_key_made_by_hand_has_the_hosts_of_both(env, monkeypatch):  # noqa: F811
    """A PC has one ssh key. What a user's key asked to run does not count, whatever name it gives."""
    from foundry_router import project_limits as PL
    db = env["db"]
    _register(env, "hand", "pc", _ssh(1))
    for client in ("ws-1", "free"):
        db.execute("DELETE FROM workstation_claims")
        db.execute("INSERT INTO workstation_claims (project, client, name, addr, first_ts, last_ts) SELECT ?, ?, name, addr, ?, ? "
                   "FROM workstation_keys WHERE client='hand'", (OTHER, client, time.time(), time.time()))
        assert _ssh(1) in _let_in(env, "s1") and _ssh(1) in _let_in(env, "s3"), client
    monkeypatch.setattr(PL, "owner_limited", lambda svc, cur=None: (cur or {}).get("client_id") == "free")
    assert _ssh(1) not in _let_in(env, "s3")


def test_a_key_made_after_the_update_has_nothing_noted(env):  # noqa: F811
    svc = env["svc"]
    _before_the_update(env)
    svc.config_store.save(lambda raw: raw["clients"].append({
        "name": "late", "key_hash": hash_key("fnd_late_key_123456"), "scopes": ["inference", "orchestration"],
        "projects": [GAME]}))
    svc.work.bind({"session_id": "l", "project_id": OTHER}, client_id="late")
    _beats(env, "late", [GAME, OTHER])
    K.first_start(svc)
    assert K.noted(svc, "late") == [] and K.missing(svc)["late"] == {"noted": [], "others": [OTHER]}


def test_the_other_keys_are_not_looked_at(env):  # noqa: F811
    svc = env["svc"]
    _before_the_update(env, kinds=("ws-1", "free", "full"))
    assert K.missing(svc) == {} and K.check(svc) == {}
    assert [r["client"] for r in env["db"].query("SELECT client FROM key_projects")] == [""]
    assert M.workstation_projects(svc, "ws-1") == [] and M.workstation_projects(svc, "free") == []


def test_a_pc_with_a_key_for_each_project(env):  # noqa: F811
    """The PC's ssh key came with one of them: its slots are those of both, and nothing is lacking."""
    svc = env["svc"]
    svc.config_store.save(lambda raw: raw["clients"].append({
        "name": "two", "key_hash": hash_key("fnd_two_key_123456"), "scopes": ["orchestration"], "projects": [OTHER]}))
    assert _register(env, "hand", "pc", _ssh(1)).status_code == 200
    assert _ssh(1) not in _let_in(env, "s3")
    r = _register(env, "two", "pc", _ssh(1))
    assert r.json()["status"] == "seen" and "with the key hand:" in r.json()["held"], r.text
    for k, p in (("hand", GAME), ("two", OTHER)):
        r = env["c"].post("/v1/foundry/control/workstation-active", headers=H(k), json={"project": p, "name": "pc"})
        assert r.json()["active"] is True, r.text
    _before_the_update(env, kinds=("hand",), seen=(GAME,))
    assert _ssh(1) in _let_in(env, "s3") and K.missing(svc) == {} and K.noted(svc, "hand") == []
    assert len(_register(env, "hand", "pc", _ssh(1)).json()["slots"]) == 4
    # a claim from elsewhere, an old one, and a key that is gone count no more
    db = env["db"]
    for change in ("addr='192.0.2.99'", "last_ts=1"):
        was = db.query_one("SELECT addr, last_ts FROM workstation_claims WHERE client='two'")
        db.execute(f"UPDATE workstation_claims SET {change} WHERE client='two'")
        assert _ssh(1) not in _let_in(env, "s3"), change
        db.execute("UPDATE workstation_claims SET addr=?, last_ts=? WHERE client='two'", (was["addr"], was["last_ts"]))
    assert _ssh(1) in _let_in(env, "s3")
    assert env["c"].delete(f"{CL}/two", headers=H("full")).status_code == 200
    assert _ssh(1) not in _let_in(env, "s3")


def test_a_dismissed_alert_comes_back_after_a_day(env, monkeypatch):  # noqa: F811
    svc = env["svc"]
    _before_the_update(env, kinds=("hand",))
    K.check(svc)
    svc.control.dismiss(_alert(env, "hand")["alert_id"], "admin", [])
    K.check(svc)
    assert _alert(env, "hand")["status"] == "dismissed"
    now = time.time() + K.AGAIN_S + 5
    monkeypatch.setattr(K, "_now", lambda: now)
    K.check(svc)
    assert _alert(env, "hand")["status"] == "new"


def test_a_router_that_cannot_tell_lets_nothing_more_through(env, monkeypatch):  # noqa: F811
    svc = env["svc"]
    with monkeypatch.context() as m:
        m.setattr(K, "_reported", lambda *a: 1 / 0)
        _before_the_update(env)
    K.first_start(svc)
    assert K.noted(svc, "hand") == [] and K.missing(svc)["hand"]["others"] == [OTHER]


def test_a_start_looks_once_before_anything_is_served(env):  # noqa: F811
    assert env["db"].query_one("SELECT client FROM key_projects WHERE client=''")
    assert CA.held_to() == []


def test_another_coordinator_asks_when_the_first_ones_pc_is_refused(app, client):
    from tests.test_slot_pool_v307 import ASK, _ask, _beat, _deploy, _slot
    svc = _slot(app, client)
    _, h = _ask(svc, client, {"state": "unknown", "why": "not let in", "refused": True})
    assert h["state"] == "unknown" and h["confirm"].endswith("NOT CHECKED")          # a forced move stays possible
    _, h = _ask(svc, client)
    assert h["asked"] == "crashmageddon"                                             # nobody else: the same one again
    _ask(svc, client, {"state": "unknown", "why": "not let in", "refused": True})
    _deploy(app, "third-game")
    _beat(svc, "third-game", features=("slot_pool", "slot_ask"), sid="coordinator:c")
    r = client.post(ASK, json={"project": "crashmageddon"})
    assert r.status_code == 200 and r.json()["asked"] == "third-game", r.text


def test_the_page_offers_both_answers():
    from pathlib import Path
    t = (Path(__file__).resolve().parents[1] / "foundry_router/ui/static/index.html").read_text(encoding="utf-8")
    for x in ("data-list-add", "data-list-keep", "/keep-to-list`", "Add to the list", "Keep to the list", "${lacks(c)}", "esc(m.ended)"):
        assert x in t, x
