"""v0.181.327, router side of the drift guard (plan 11 R2, D25): the coordinator's
studio_edits heartbeat block, the Inbox list, and the studio_edits_answer action
(validated against what the coordinator reported, handed only to a coordinator that
declares the studio_edits feature, kept to the session's projects)."""

import time
from pathlib import Path

from foundry_router.control_center import CONTRACT, EDITS_ACTIONS, ControlCenter
from tests.test_control_center import COORD, OP_B_KEY, cc, login  # noqa: F401
from tests.test_project_limits_v322 import SON, son  # noqa: F401
from tests.test_isolation_v317 import env  # noqa: F401  (son's fixture)

PAGE = Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "static" / "control.html"
SCRIPTS = ["src/server/Runtime.server.lua", "src/shared/Util.lua"]
_n = [0]


def _beat(client, features=("studio_edits",), items=None):
    body = {"source": {"id": "coordinator:ws", "kind": "coordinator", "version": "0.181.327",
                       "capabilities": {"actions": list(EDITS_ACTIONS)}},
            "contract": CONTRACT, "coordinator_version": "0.181.327",
            "features": list(features), "sent_ts": time.time(), "projects": ["proj"]}
    if items is not None:
        body["studio_edits"] = {"proj": {"items": items}}
    r = client.post("/v1/foundry/telemetry/heartbeat", headers=COORD, json=body)
    assert r.status_code == 200, r.text


def _item(state="open"):
    return {"id": "0123abcd", "branch": "studio-edits/2026-12-15-0123abcd", "state": state,
            "created": time.time(), "scripts": SCRIPTS, "detail": ""}


def _act(client, h, project="proj", **kw):
    _n[0] += 1
    return client.post("/control/api/actions", headers=h, json={
        "kind": "studio_edits_answer", "project_id": project,
        "idempotency_key": f"se-test-{_n[0]:06d}", **kw})


def _claim(client):
    r = client.post("/v1/foundry/control/claim", headers=COORD,
                    json={"source_id": "coordinator:ws", "projects": ["proj"]})
    assert r.status_code == 200, r.text
    return [a for a in r.json()["actions"] if a["kind"] in EDITS_ACTIONS]


def test_the_inbox_lists_the_reported_items(client, cc):
    h = login(client)
    _beat(client, items=[_item()])
    r = client.get("/control/api/inbox", headers=h)
    assert r.status_code == 200, r.text
    [it] = r.json()["studio_edits"]["proj"]["items"]
    assert it["id"] == "0123abcd" and it["scripts"] == SCRIPTS and it["state"] == "open"
    # a session kept to another project sees none of them
    hb = login(client, OP_B_KEY)
    assert client.get("/control/api/inbox", headers=hb).json()["studio_edits"] == {}


def test_an_item_with_no_base_offers_only_discard(client, cc):
    h = login(client)
    _beat(client, items=[{**_item(), "based": False}])
    r = _act(client, h, id="0123abcd", choice="accept")
    assert r.status_code == 409 and "only discard" in r.text
    r = _act(client, h, id="0123abcd", choice="discard", confirm=SCRIPTS)
    assert r.status_code == 200, r.text


def test_answers_are_checked_then_handed_to_a_coordinator_with_the_feature(client, cc):
    h = login(client)
    _beat(client, items=[_item()])
    for kw, code, msg in (
            ({"id": "zz", "choice": "accept"}, 400, "8-character id"),
            ({"id": "0123abcd", "choice": "keep"}, 400, "choice must be one of"),
            ({"id": "ffffffff", "choice": "accept"}, 404, "no open Studio hand-edit item"),
            ({"id": "0123abcd", "choice": "discard"}, 400, "needs confirm"),
            ({"id": "0123abcd", "choice": "discard", "confirm": SCRIPTS[:1]}, 400,
             "confirm must name exactly")):
        r = _act(client, h, **kw)
        assert r.status_code == code and msg in r.text, (kw, r.status_code, r.text)
    r = _act(client, login(client, OP_B_KEY), id="0123abcd", choice="accept")
    assert r.status_code == 403
    h = login(client)                       # the op-b sign-in replaced the session cookie
    r = _act(client, h, id="0123abcd", choice="discard", confirm=list(reversed(SCRIPTS)))
    assert r.status_code == 200, r.text
    a = r.json()
    assert a["summary"] == "Studio hand edits 0123abcd: discard (2 script(s) confirmed)"
    r = _act(client, h, id="0123abcd", choice="merge")
    assert r.status_code == 200 and r.json()["summary"] == "Studio hand edits 0123abcd: merge"
    # an older coordinator (no feature) is never handed them
    _beat(client, features=(), items=[_item()])
    assert _claim(client) == []
    _beat(client, items=[_item()])
    got = {x["payload"]["choice"]: x["payload"] for x in _claim(client)}
    assert set(got) == {"discard", "merge"}
    assert got["merge"] == {"id": "0123abcd", "choice": "merge", "confirm": None}
    assert sorted(got["discard"]["confirm"]) == sorted(SCRIPTS)
    # an item already answered (queued) is refused
    _beat(client, items=[_item("queued")])
    r = _act(client, h, id="0123abcd", choice="accept")
    assert r.status_code == 409 and "already queued" in r.text


def test_a_users_heartbeat_keeps_only_its_projects_block(son):
    import json
    assert "studio_edits" in ControlCenter._PER_PROJECT
    c, db = son["c"], son["svc"].db
    hb = {"contract": CONTRACT, "source": {"id": "coordinator:son", "kind": "coordinator"},
          "projects": ["animaluprising", "sonsgame"],
          "studio_edits": {"animaluprising": {"items": [_item()]},
                           "sonsgame": {"items": [_item()]}}}
    r = c.post("/v1/foundry/telemetry/heartbeat", headers=SON, json=hb)
    assert r.status_code == 200, r.text
    d = json.loads(db.query_one("SELECT detail FROM cc_sources WHERE "
                                "source_id='coordinator:son'")["detail"])
    assert list(d["studio_edits"]) == ["sonsgame"]           # never the admin's project


def test_the_inbox_page_shows_the_three_choices():
    s = PAGE.read_text(encoding="utf-8")
    assert 'kind: "edits"' in s and "studio_edits_answer" in s
    assert '"edits-accept", "Accept"' in s and '"edits-merge", "Merge"' in s
    assert '"edits-discard", "Discard…"' in s
    assert "studioEdits: (S.inboxData && S.inboxData.studio_edits) || {}" in s
    assert 'confirm: choice === "discard" ? e.scripts : undefined' in s


def test_the_inbox_page_offers_only_discard_with_no_base_and_shows_record_errors():
    s = PAGE.read_text(encoding="utf-8")
    assert "if (it.edits.based !== false)" in s
    assert '"The Studio hand-edit record cannot be read"' in s
