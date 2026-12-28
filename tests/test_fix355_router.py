"""v0.181.355 fix round 1, router side.

- security F3: a Windows slot's move to another user waits while its self-upgrade runs (the
  current project's fresh heartbeat shows the slot's `upgrade` state started or running); a
  failed or ok upgrade does not hold it. Through Assign to with an app client, as the move-gate
  tests of v0.181.354.
(pass-1 F11, the windows_scripts_old warning without the auto-upgrade note, is checked through
Fleet's route in tests/test_fleet_slot_upgrade_v355.py and tests/test_windows_w4_v349.py.)"""
import pytest

from foundry_router import slot_pool as SP
from foundry_router.client_keys import hash_key
from tests.test_slot_pool_v307 import _inline  # noqa: F401  (autouse)
from tests.test_slot_signin_v324 import users_on  # noqa: F401
from tests.test_router_d62b_v354 import (OLD_SLOT_KEY, SCRIPTS_OK, _assign, _beat, _key,
                                         _release, _windows, _fresh_limits)  # noqa: F401

AT = "2026-12-18T10:00:00Z"


def _upgrade(svc, state, at=AT, **slot):
    _beat(svc, "animaluprising", sid="coordinator:ws",
          slot={**SCRIPTS_OK, **slot, "upgrade": {"state": state, "at": at, "rc": None,
                                                  "to": "", "last": ""}})


@pytest.mark.parametrize("state", ["started", "running"])
def test_the_move_waits_while_the_slots_upgrade_runs(app, client, users_on, state):
    svc = _windows(app, client)
    _upgrade(svc, state)
    r = _assign(client)
    assert r.status_code == 409 and r.json()["error"]["code"] == "signin", r.text
    msg = r.json()["error"]["message"]
    assert ("slot-2: its upgrade runs (since 2026-12-18T10:00:00Z): move it when the upgrade "
            "has ended") in msg, msg
    m = svc.machines.get("slot-2")
    assert m["project"] == "animaluprising" and not SP.pending(m)
    assert _key(svc).key_hash == hash_key(OLD_SLOT_KEY)          # the old key still works
    assert svc.secret_store.slot_key_held("slot-2") is None
    # the upgrade ended: the move goes ahead
    _upgrade(svc, "ok", scripts="0.181.355")
    r = _assign(client)
    assert r.status_code == 200 and r.json()["state"] == "releasing", r.text


def test_the_upgrade_holds_the_move_even_with_its_scripts_behind(app, client, users_on):
    """The upgrade's text comes first (the scripts read as behind while it runs)."""
    svc = _windows(app, client)
    _upgrade(svc, "running", scripts_behind="slot scripts v0.181.354, these need v0.181.355")
    msg = _assign(client).json()["error"]["message"]
    assert "its upgrade runs (since 2026-12-18T10:00:00Z)" in msg and "are behind" not in msg


@pytest.mark.parametrize("state", ["failed", "ok"])
def test_an_ended_upgrade_does_not_hold_the_move(app, client, users_on, state):
    svc = _windows(app, client)
    _upgrade(svc, state)
    r = _assign(client)
    assert r.status_code == 200 and r.json()["state"] == "releasing", r.text


@pytest.mark.parametrize("at, shown", [
    (1766052000, "2025-12-18T10:00:00Z"),                       # an epoch, written as ISO UTC
    (None, "?"),
    ("2026-12-18T10:00:00Z\nforged line", "2026-12-18T10:00:00Z forged line"),
])
def test_the_upgrade_time_is_shown_plain(app, client, users_on, at, shown):
    svc = _windows(app, client)
    _upgrade(svc, "started", at=at)
    msg = _assign(client).json()["error"]["message"]
    assert f"slot-2: its upgrade runs (since {shown}): move it" in msg, msg
    assert "\n" not in msg


def test_an_upgrade_that_starts_before_the_release_gives_the_slot_back(app, client, users_on):
    svc = _windows(app, client)
    assert _assign(client).status_code == 200
    _upgrade(svc, "started")
    _release(svc)
    m = svc.machines.get("slot-2")
    assert m["project"] == "animaluprising" and not SP.pending(m)
    assert SP.moves(svc.machines.db, "slot-2", 1)[0]["state"] == "failed"
    assert _key(svc).key_hash == hash_key(OLD_SLOT_KEY)
    assert svc.secret_store.slot_key_held("slot-2") is None


def test_upgrade_refusal_reads_only_a_dict_block():
    assert SP.upgrade_refusal("slot-2", {}) == ""
    assert SP.upgrade_refusal("slot-2", {"upgrade": "running"}) == ""
    assert SP.upgrade_refusal("slot-2", {"upgrade": {"state": "RUNNING"}}) == ""
    assert SP.upgrade_refusal("slot-2", None) == ""
