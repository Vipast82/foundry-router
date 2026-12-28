"""v0.181.368: what a signed-in user, or an operator key limited to projects, may send as a
control action for their own project. The project check says WHICH project; the table
(control_center.USER_ACTIONS) says what an action may hold: nothing that runs a command, reads a
path of the coordinator's machine, or changes what every project there shares."""

import pytest
from fastapi.testclient import TestClient

from foundry_router import control_center as CC
from foundry_router.control_center import CONTRACT
from tests.test_isolation_v317 import COORD, H, SON_KEY, _signed_in, env  # noqa: F401

PATCH = "--- a/x.txt\n+++ b/x.txt\n@@ -1 +1 @@\n-a\n+b\n"
_n = [0]


def _beat(c, older=False):
    r = c.post("/v1/foundry/telemetry/heartbeat", headers=COORD, json={
        "contract": CONTRACT, "projects": ["animaluprising", "sonsgame"],
        "source": {"id": "coordinator:ws", "kind": "coordinator", "version": "0.181.368",
                   "capabilities": {"actions": list(CC.ACTION_KINDS)}},
        "features": ["queue", "prep_queue", "orders", "tracks", "kit", "lead", "assistant"]
        + ([] if older else ["prep_limited"])})
    assert r.status_code == 200, r.text


def _send(c, headers, **kw):
    _n[0] += 1
    return c.post("/control/api/actions", headers=headers, json={
        "project_id": "sonsgame", "idempotency_key": f"ua-{_n[0]:08d}", **kw})


# every field of a repo change or a standing order that runs, reads or changes something shared
REFUSED = [
    dict(kind="prep_add", entry_kind="script", message="m", command="whoami"),
    dict(kind="prep_add", entry_kind="patch", message="m", patch_text=PATCH, command="whoami"),
    dict(kind="prep_add", entry_kind="patch", message="m", source="C:/Users/x/secret.patch"),
    *(dict(kind="prep_add", entry_kind="patch", message="m", patch_text=PATCH,
           after_actions=[a]) for a in ("run: whoami", "copy: C:/a -> C:/b", "move_aside:src",
                                        "reload_kilo",
                                        "restart_client", "something_new")),
    dict(kind="prep_add", entry_kind="branch", message="m", source="fix",
         after_actions=["resume:T-S", "run: whoami"]),
    dict(kind="order_add", order_kind="claude_agents", n=9),
    dict(kind="set_max_agents", max_agents=32),
    dict(kind="client_restart", component="coordinator"),
    dict(kind="client_reload_kilo_config"),
    dict(kind="client_service_enable", component="kilo", enabled=False),
    dict(kind="playbook_add", file="howto/x.md", text="x"),
    dict(kind="playbook_edit", file="howto/x.md", text="x"),
]


@pytest.mark.parametrize("body", REFUSED, ids=lambda b: "-".join(
    str(x)[:24] for x in [b["kind"], b.get("entry_kind"), b.get("order_kind"), b.get("command"),
                          (b.get("after_actions") or [None])[-1]] if x))
def test_a_user_cannot_send_what_runs_reads_or_is_shared(env, body):  # noqa: F811
    c, h = _signed_in(env, "son")
    _beat(env["c"])
    r = _send(c, h, **body)
    assert r.status_code == 403 and r.json()["code"] == "admin_only", (body, r.text)
    assert not env["svc"].control.actions(["sonsgame"])
    # the key route: an operator key of that user is limited the same way
    r = _send(env["c"], {"Authorization": "Bearer " + SON_KEY}, **body)
    assert r.status_code in (401, 403), r.text
    assert not env["svc"].control.actions(["sonsgame"])


def test_a_user_may_still_queue_a_pasted_patch_a_branch_and_the_plain_orders(env):  # noqa: F811
    c, h = _signed_in(env, "son")
    _beat(env["c"])
    for body in (dict(kind="prep_add", entry_kind="patch", message="m", patch_text=PATCH,
                      after_task="T-S", after_actions=["resume:T-S", "kilo_config_apply"],
                      hold_tasks=["T-S"], hold_minutes=5, paths=["src/x.lua"]),
                 dict(kind="prep_add", entry_kind="branch", message="m", source="fix"),
                 dict(kind="order_add", order_kind="keep_going", task="T-S", gap_minutes=10,
                      per_day=3),
                 dict(kind="order_add", order_kind="pause_all", minutes=30)):
        r = _send(c, h, **body)
        assert r.status_code == 200, (body, r.text)


def test_an_admin_and_foundrys_own_callers_are_not_limited(env):  # noqa: F811
    _beat(env["c"])
    c, h = _signed_in(env, "victor")
    r = _send(c, h, kind="prep_add", entry_kind="script", message="m", command="whoami")
    assert r.status_code == 200, r.text
    r = _send(c, h, kind="order_add", order_kind="claude_agents", n=2)
    assert r.status_code == 200, r.text
    assert not CC.is_limited("admin", [], ["admin"])
    assert not CC.is_limited("", ["p"], None)               # Foundry's own code passes no scopes
    assert not CC.is_limited("", ["p"], ["admin"])
    assert CC.is_limited("", ["p"], ["operator"]) and CC.is_limited("user", [], ["operator"])


def test_every_action_kind_is_on_one_list_so_a_new_one_starts_closed():
    assert set(CC.USER_ACTIONS) | set(CC.ADMIN_ACTIONS) == set(CC.ACTION_KINDS)
    assert not set(CC.USER_ACTIONS) & set(CC.ADMIN_ACTIONS)
    assert CC.user_action_problem("a_new_kind", {})
    # a field the table does not know is refused too
    assert "for admins" in CC.user_action_problem("prep_add", {
        "kind": "patch", "message": "m", "patch_text": PATCH, "shiny": 1})


def test_the_coordinator_is_told_which_entry_is_a_limited_callers(env):  # noqa: F811
    c, h = _signed_in(env, "son")
    _beat(env["c"])
    body = dict(kind="prep_add", entry_kind="patch", message="m", patch_text=PATCH)
    assert _send(c, h, **body, limited=False).status_code == 200
    r = env["c"].post("/v1/foundry/control/claim", headers=COORD, json={
        "source": {"id": "coordinator:ws"}, "source_id": "coordinator:ws", "projects": ["animaluprising", "sonsgame"]})
    assert r.status_code == 200, r.text
    got = [a for a in r.json()["actions"] if a["kind"] == "prep_add"]
    assert got and got[0]["payload"]["limited"] is True


def test_a_coordinator_taken_back_to_an_older_one_does_not_get_it(env):  # noqa: F811
    c, h = _signed_in(env, "son")
    _beat(env["c"])
    assert _send(c, h, kind="prep_add", entry_kind="patch", message="m",
                 patch_text=PATCH).status_code == 200
    _beat(env["c"], older=True)
    ask = lambda: [a for a in env["c"].post("/v1/foundry/control/claim", headers=COORD, json={  # noqa: E731
        "source": {"id": "coordinator:ws"}, "source_id": "coordinator:ws",
        "projects": ["sonsgame"]}).json()["actions"] if a["kind"] == "prep_add"]
    assert ask() == []
    row = env["svc"].control.actions(["sonsgame"])[0]
    assert row["status"] == "accepted" and "upgrade the coordinator" in row["status_detail"]
    _beat(env["c"])
    assert len(ask()) == 1


def test_another_projects_action_is_not_shown_for_its_key(env):  # noqa: F811
    c, h = _signed_in(env, "son")
    _beat(env["c"])
    svc = env["svc"].control
    a = svc.create_action("victor", [], {"kind": "project_pause", "project_id": "animaluprising",
                                         "note": "why", "idempotency_key": "guessable-1"}, scopes=None)
    r = c.post("/control/api/actions", headers=h, json={
        "kind": "project_pause", "project_id": "sonsgame", "note": "why", "idempotency_key": "guessable-1"})
    assert r.status_code == 403 and a["action_id"] not in r.text
    again = svc.create_action("victor", [], {"kind": "project_pause",
                                             "project_id": "animaluprising",
                                             "note": "why", "idempotency_key": "guessable-1"}, scopes=None)
    assert again["duplicate"] and again["action_id"] == a["action_id"]


def test_a_coordinator_that_cannot_check_a_users_change_gets_none(env):  # noqa: F811
    """One before v0.181.368 would land it without looking at its files."""
    c, h = _signed_in(env, "son")
    body = dict(kind="prep_add", entry_kind="patch", message="m", patch_text=PATCH)
    assert _send(c, h, **body).status_code == 409                       # none is running
    _beat(env["c"], older=True)
    r = _send(c, h, **body)
    assert r.status_code == 409 and r.json()["code"] == "no_prep_limited_feature", r.text
    assert not env["svc"].control.actions(["sonsgame"])
    _beat(env["c"])
    assert _send(c, h, **body).status_code == 200


def _key_session(env):  # noqa: F811
    """An operator key limited to one project, signed in to the control center with it."""
    c = TestClient(env["peer"], base_url="https://testserver")
    r = c.post("/control/api/login", json={"key": SON_KEY})
    assert r.status_code == 200, r.text
    s = c.get("/control/api/session").json()
    assert s["projects"] == ["sonsgame"]
    return c, {"x-foundry-csrf": s["csrf"]}


def test_the_shared_settings_are_not_a_restricted_keys(env):  # noqa: F811
    before = env["svc"].control.settings()
    for c, h in (_signed_in(env, "son"), _key_session(env)):
        r = c.put("/control/api/settings", headers=h, json={"rate_per_minute": 1})
        assert r.status_code == 403 and r.json()["code"] != "csrf", r.text
    assert env["svc"].control.settings() == before


def test_a_restricted_keys_session_gets_the_users_table(env):  # noqa: F811
    _beat(env["c"])
    c, h = _key_session(env)
    r = _send(c, h, kind="prep_add", entry_kind="script", message="m", command="whoami")
    assert r.status_code == 403 and r.json()["code"] == "admin_only", r.text
