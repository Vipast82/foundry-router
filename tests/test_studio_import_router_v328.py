"""v0.181.328, router side of the Studio import (plan 11 R2, D24): the import item comes
through the coordinator's studio_edits block as kind "import" (with how many scripts it
took), is approved (accept) or discarded, never merged, and the page draws it as a Studio
import with Approve and Discard."""

import time
from pathlib import Path

from tests.test_control_center import cc, login  # noqa: F401
from tests.test_studio_edits_router_v327 import _act, _beat, _claim

PAGE = Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "static" / "control.html"
SCRIPTS = ["src/studio/ServerScriptService/Main.server.luau"]


def _imp(**kw):
    return {"id": "89abcdef", "kind": "import", "taken": 120,
            "branch": "import/2026-12-15-89abcdef", "state": "open", "created": time.time(),
            "scripts": SCRIPTS, "detail": "", **kw}


def test_the_inbox_shows_an_import_and_only_accept_or_discard_go_through(client, cc):
    h = login(client)
    _beat(client, items=[_imp(), {"id": "0123abcd", "branch": "studio-edits/x",
                                  "state": "open", "scripts": ["a.lua"], "kind": "weird"}])
    items = client.get("/control/api/inbox", headers=h).json()["studio_edits"]["proj"]["items"]
    by = {i["id"]: i for i in items}
    assert by["89abcdef"]["kind"] == "import" and by["89abcdef"]["taken"] == 120
    assert by["0123abcd"]["kind"] == "edits"                 # anything else reads as edits
    r = _act(client, h, id="89abcdef", choice="merge")
    assert r.status_code == 409 and "approved (accept) or discarded" in r.text
    assert _act(client, h, id="89abcdef", choice="accept").status_code == 200
    assert [a["payload"]["choice"] for a in _claim(client)] == ["accept"]


def test_a_reported_count_is_bounded(client, cc):
    h = login(client)
    _beat(client, items=[_imp(taken=-5)])
    [it] = client.get("/control/api/inbox", headers=h).json()["studio_edits"]["proj"]["items"]
    assert it["taken"] == 0
    _beat(client, items=[_imp(taken="lots")])
    [it] = client.get("/control/api/inbox", headers=h).json()["studio_edits"]["proj"]["items"]
    assert it["taken"] == 0


def test_the_page_draws_the_import():
    html = PAGE.read_text(encoding="utf-8")
    for needle in ('e.kind === "import"', "Studio import of ${n} script",
                   'ibBtn(it, "edits-accept", "Approve"',
                   "Discard the Studio import ${e.branch}?",
                   "No sprint starts until it lands"):
        assert needle in html, needle
