"""v0.181.371 (plan 8.2 step 7): a slot whose Roblox account is recorded runs no gate and takes no
push while its Studio is signed in to another account. Through the runner's own command (a fake
Studio) and the coordinator's gate end."""
import re
import time
from types import SimpleNamespace

import pytest

from foundry_coordinator import autoheal as AH
from foundry_coordinator import slot_pool as SP
from foundry_coordinator import studio_calls as SC
from foundry_coordinator.projects.roblox import place_rule as PR
from tests.coordinator.test_place_guard_v367 import (Studio, game, kit, push,  # noqa: F401
                                                     toml)


class Signed(Studio):
    def __init__(self, uid, **k):
        super().__init__(**k)
        self.uid, self.asked, self.noise = uid, 0, ""

    def execute_luau(self, code, datamodel="Edit", timeout=120.0):
        m = re.search(r"FOUNDRY ACCOUNT ([0-9a-f]{12}) ", code)
        if m:
            self.asked += 1
            if self.uid is None:
                return {"text": "timed out", "is_error": True}
            uid = self.uid.pop(0) if isinstance(self.uid, list) else self.uid
            return {"text": f"{self.noise}FOUNDRY ACCOUNT {m.group(1)} {uid}", "is_error": False}
        return super().execute_luau(code, datamodel, timeout)


def test_nothing_is_asked_without_a_record(game, monkeypatch):
    monkeypatch.delenv(PR.ACCOUNT_ENV, raising=False)
    toml(game)
    st = Signed("5")
    rc, out = push(game, st)
    assert rc == 0 and st.asked == 0, out


@pytest.mark.parametrize("uid,words", [
    ("5", "signed in to Roblox user 5"), ("0", "nobody is signed in"), ("?", "cannot say"),
    (None, "did not say which Roblox account")])
def test_another_account_gets_no_push(game, monkeypatch, uid, words):
    monkeypatch.setenv(PR.ACCOUNT_ENV, "42")
    toml(game)
    st = Signed(uid)
    before = dict(st.sources) if hasattr(st, "sources") else None
    rc, out = push(game, st)
    assert rc != 0 and words in out and "Nothing was written" in out
    if before is not None:
        assert dict(st.sources) == before


def test_the_recorded_account_is_pushed_to_and_asked_once(game, monkeypatch):
    monkeypatch.setenv(PR.ACCOUNT_ENV, "42")
    toml(game)
    st = Signed("42")
    rc, out = push(game, st)
    assert rc == 0 and st.asked == 1, out


def test_a_line_the_game_printed_is_never_the_answer(game, monkeypatch):
    monkeypatch.setenv(PR.ACCOUNT_ENV, "42")
    toml(game)
    st = Signed("5")
    st.noise = "FOUNDRY ACCOUNT 42\nFOUNDRY ACCOUNT 0123456789ab 42\n"
    rc, out = push(game, st)
    assert rc != 0 and "signed in to Roblox user 5" in out


def test_a_studio_that_still_starts_is_asked_again(game, monkeypatch):
    from foundry_coordinator.projects.roblox import studio_gate as SG
    monkeypatch.setenv(PR.ACCOUNT_ENV, "42")
    monkeypatch.setattr(SG, "PLACE_RETRY_S", 0)
    g = SG.Gate(str(game), "t", "t", official=Signed(["0", "?", "42"]), community=Studio())
    g.check_account(wait=30)
    assert g._account_ok and g.official.asked == 3
    g = SG.Gate(str(game), "t", "t", official=Signed(["0", "42"]), community=Studio())
    with pytest.raises(SG.GateTooling, match="nobody is signed in"):
        g.check_account()                        # nothing to wait for: the first answer counts


class ServerErrs(Signed):
    """Edit answers; the Server DataModel errors (outside a playtest), as a real Studio does."""

    def execute_luau(self, code, datamodel="Edit", timeout=120.0):
        if datamodel == "Server" and "FOUNDRY ACCOUNT" in code:
            self.asked += 1
            time.sleep(0.06)                     # longer than the test's wait: the last answer
            return {"text": "no Server DataModel", "is_error": True}
        return super().execute_luau(code, datamodel, timeout)


def test_a_server_error_after_an_answer_keeps_the_answer(game, monkeypatch):
    """Review of v0.181.371: Edit said 0, then Server errored, and the time ran out: the stop is
    the wrong-account one (autoheal's wrong_account), not a Studio that did not answer."""
    from foundry_coordinator.projects.roblox import studio_gate as SG
    monkeypatch.setenv(PR.ACCOUNT_ENV, "42")
    monkeypatch.setattr(SG, "PLACE_RETRY_S", 0)
    g = SG.Gate(str(game), "t", "t", official=ServerErrs("0"), community=Studio())
    with pytest.raises(SG.GateTooling) as e:
        g.check_account(wait=0.05)
    assert str(e.value).startswith(PR.ACCOUNT_START) and "nobody is signed in" in str(e.value)
    assert AH.infra_signature(str(e.value)) == "wrong_account"


def test_a_record_that_is_no_id_stops(game, monkeypatch):
    monkeypatch.setenv(PR.ACCOUNT_ENV, "4x")
    toml(game)
    rc, out = push(game, Signed("4"))
    assert rc != 0 and PR.ACCOUNT_ENV in out


def test_the_slots_record_becomes_the_value():
    assert SC.slot_account_env(None, {"id": "s", "roblox_user": 42}) == {PR.ACCOUNT_ENV: "42"}
    for none in ({}, {"roblox_user": 0}, {"roblox_user": "x"}, None):
        assert SC.slot_account_env(None, none) == {}
    assert PR.ACCOUNT_START == SC.ACCOUNT_STOP


class Store:
    def __init__(self):
        self.m, self.events = {}, []

    def meta(self, k):
        return self.m.get(k)

    def set_meta(self, k, v):
        self.m[k] = v

    def event(self, *a, **k):
        self.events.append((a, k))
        return k


def test_a_wrong_account_makes_the_slot_wait_for_its_owner():
    st = Store()
    P = SimpleNamespace(id="game", profile=SimpleNamespace(raw={"slots": {}}))
    slot = {"id": "slot-2", "roblox_user": 42, "signin_owner": "son"}
    c = SimpleNamespace(store=st, log=lambda m: None)
    me = SimpleNamespace(c=c, _slot=lambda P: slot)
    why = "tooling: " + PR.account_refusal(42, "5")
    SC.StudioCalls._account_stop(me, P, "tooling: something else")
    assert SP.reseeds(st, "game") == {}
    # a game's text further on in the error, or a slot with no record, signs nobody out
    SC.StudioCalls._account_stop(me, P, "tooling: suite S01 printed 'x' " + PR.ACCOUNT_START)
    SC.StudioCalls._account_stop(SimpleNamespace(c=c, _slot=lambda P: {"id": "slot-2"}), P, why)
    assert SP.reseeds(st, "game") == {}
    SC.StudioCalls._account_stop(me, P, why)
    rec = SP.reseeds(st, "game")["slot-2"]
    assert rec["state"] == "needs_signin" and rec["owner"] == "son" and rec["roblox_user"] == 42
    # no gate starts there until the check passes, and it is said once
    assert "son" in SP.account_block(st, "game", "slot-2", slot)
    SC.StudioCalls._account_stop(me, P, why)
    kinds = [a[2] for a, _ in st.events]
    assert kinds == ["slot_needs_signin", "operator_notice"]          # said once
    assert "recorded account" in st.events[1][1]["detail"]["text"]
    # a check that is only on its way is no passed check
    for state in ("waiting", "reseeding", "busy", "error"):
        SP.set_reseed(st, "game", "slot-2", state=state)
        assert "son" in SP.account_block(st, "game", "slot-2", slot), state
    SP.set_reseed(st, "game", "slot-2", state="ready")
    assert SP.account_block(st, "game", "slot-2", slot) == ""
    # ready again: the next time it is said again
    SC.StudioCalls._account_stop(me, P, why)
    assert [a[2] for a, _ in st.events].count("operator_notice") == 2
    assert AH.infra_signature(why) == "wrong_account" and "wrong_account" in AH.SLOT_SIGS


def test_slots_run_hands_the_account_into_the_slot(tmp_path, monkeypatch):
    from foundry_coordinator import slots
    ran = []

    class Proc:
        def __init__(self, argv, **k):
            ran.append(" ".join(argv))

        def wait(self):
            return 0
    monkeypatch.setattr(slots, "_docker", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout=b"SLOT-CHECKOUT abc OK\n"))
    monkeypatch.setattr(slots, "copy_back", lambda *a, **k: [])
    monkeypatch.setattr(slots.subprocess, "Popen", Proc)
    monkeypatch.setattr(slots, "GateMark", lambda *a: SimpleNamespace(
        start=lambda: SimpleNamespace(stop=lambda: None)))
    argv = ["run", "--container", "studio-slot", "--slot-repo", "/r", "--worktree",
            str(tmp_path), "--task", "T1", "--head", "a" * 40, "--", "pipeline", "--repo", "x"]
    monkeypatch.delenv(PR.ACCOUNT_ENV, raising=False)
    slots.main(argv)
    assert PR.ACCOUNT_ENV not in ran[-1]
    monkeypatch.setenv(PR.ACCOUNT_ENV, "42")
    slots.main(argv)
    assert f"{PR.ACCOUNT_ENV}=42" in ran[-1]


# ------------------------------------------------------------------ the reseed and Use anyway

def _tick(c, P, monkeypatch):
    """One tick; the reseed it starts, as its `acct` (None = none started)."""
    got = []
    SP.tick(c, P, start=lambda fn, args: got.append(args[-1].get("acct") or {}))
    return got[0] if got else None


def _wrong(slot):
    from tests.coordinator.test_slot_reseed_v308 import _c
    c, P = _c(slot)
    SP.account_failed(c, P, "slot-2", ["account: x"], 42, "son")
    rec = SP.reseeds(c.store, P.id)
    rec["slot-2"]["ts"] = 0
    c.store.set_meta(SP.RESEED + P.id, __import__("json").dumps(rec))
    return c, P


@pytest.mark.parametrize("cfg,want", [
    ({"roblox_user": 42, "signin_owner": "son"}, {"roblox_user": 42, "owner": "son"}),
    ({"roblox_user": 43, "signin_owner": "eva"}, {"roblox_user": 43, "owner": "eva"}),   # corrected
    ({}, {})])                                                                    # taken back
def test_the_next_check_uses_the_record_as_it_is_now(monkeypatch, cfg, want):
    from tests.coordinator.test_slot_reseed_v308 import REMOTE
    c, P = _wrong({**REMOTE, **cfg})
    got = _tick(c, P, monkeypatch)
    assert {k: got[k] for k in ("roblox_user", "owner") if k in got} == want
    if not cfg:
        assert "account" not in got and not SP.reseeds(c.store, P.id)["slot-2"].get("account")


def test_a_slot_only_a_gate_can_check_stays_stopped_until_check_again(monkeypatch):
    local = {"container": "studio-slot", "roblox_user": 42, "signin_owner": "son"}
    c, P = _wrong(local)
    for _ in range(2):
        assert _tick(c, P, monkeypatch) is None
        assert SP.reseeds(c.store, P.id)["slot-2"]["state"] == "needs_signin"
    with pytest.raises(SP.SlotPoolError, match="another Roblox account"):
        SP.assigned(c, P, "slot-2", "victor", accept=True)
    SP.assigned(c, P, "slot-2", "victor", retry=True)
    _tick(c, P, monkeypatch)
    assert SP.reseeds(c.store, P.id)["slot-2"]["state"] == "manual"       # the next gate looks
    # with the record gone nothing is left to check
    c, P = _wrong({"container": "studio-slot"})
    SP.assigned(c, P, "slot-2", "victor", accept=True)
    assert SP.reseeds(c.store, P.id)["slot-2"]["state"] == "manual"


def test_the_doctor_names_the_account_apart_from_the_place(game, monkeypatch):
    from foundry_coordinator.projects.roblox import studio_gate as SG
    toml(game)

    def doctor(uid):
        lines = []
        st = Signed(uid)
        st.client = SimpleNamespace(tool_names=lambda: ["execute_luau"])   # the official MCP
        st.studio_id, st.studio_name = "1", "Studio"                       # set by resolve()

        def no_state(*a, **k):                    # the doctor's other reads are not this test's
            raise SG.M.McpError("not in this test")
        st.call = no_state
        own = st.execute_luau

        def run(code, datamodel="Edit", timeout=120.0):
            if "StudioDeviceSimulatorService" in code:          # the doctor's place read
                return {"text": "{}", "is_error": False}
            return own(code, datamodel, timeout)
        st.execute_luau = run
        SG.run_doctor(str(game), None, out=lines.append, official=st,
                      community=SimpleNamespace(tool_names=lambda: ["capture_screenshot"]))
        return [x for x in "\n".join(map(str, lines)).splitlines() if "doctor.account" in x]
    monkeypatch.delenv(PR.ACCOUNT_ENV, raising=False)
    assert doctor("5") == []
    monkeypatch.setenv(PR.ACCOUNT_ENV, "42")
    assert "FAIL" in doctor("5")[0] and "Roblox user 5" in doctor("5")[0]
    assert "PASS" in doctor("42")[0]
