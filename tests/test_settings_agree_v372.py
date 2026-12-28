"""v0.181.372: the router refuses every settings change the coordinator could not load, and the
page's pause follows what the coordinator says now."""

import copy
import time

import pytest

from foundry_automation import document as D
from foundry_coordinator import profile as PR
from tests import test_slot_pool_v307 as T

RAW = {"schema_version": 1, "id": "p", "name": "p",
       "workspace": {"path": ".", "allowed_dirs": ["src"]}, "roles": {"implementer": "X"},
       "tasks": {"source": "json"}, "client": {"kind": "kilo"}}
CHECK = {"name": "a", "command": ["x"]}
CASES = {
    "nothing changed": lambda s: None,
    "a full approval rule": lambda s: s.update(approval={"rules": [
        {"match": "S1", "kind": "visual", "stage": "before_close"}]}),
    "an approval rule without match": lambda s: s.update(approval={"rules": [{"kind": "visual"}]}),
    "an approval rule with another stage": lambda s: s.update(approval={"rules": [
        {"match": "S1", "kind": "v", "stage": "zz"}]}),
    "a check": lambda s: s.update(verify={"checks": [CHECK]}),
    "a check whose time is text": lambda s: s.update(verify={"checks": [
        {**CHECK, "timeout_seconds": "15m"}]}),
    "a check without a command": lambda s: s.update(verify={"checks": [{"name": "a"}]}),
    "an unknown studio_calls key": lambda s: s.update(studio_calls={"enabledd": True}),
    "an unknown studio_calls tier": lambda s: s.update(studio_calls={"tiers": ["Q"]}),
    "no allowed folder": lambda s: s["workspace"].update(allowed_dirs=[]),
    "a folder outside the workspace": lambda s: s["workspace"].update(allowed_dirs=["../x"]),
    "a role for a client that is not there": lambda s: s.update(client_roles={"implementer": "no"}),
}


@pytest.mark.parametrize("name", CASES)
def test_the_router_refuses_what_the_coordinator_could_not_load(name):
    base, _, _ = D.import_profile(copy.deepcopy(RAW), "p")
    doc = copy.deepcopy(base)
    CASES[name](doc["settings"])
    said = D.validate(doc, "p")
    try:
        PR.from_raw(D.overlay(copy.deepcopy(RAW), doc), "x.toml")
        loads = True
    except PR.ProfileError:
        loads = False
    assert said["ok"] is loads, said["errors"]
    assert loads is (name in ("nothing changed", "a full approval rule", "a check"))


def test_a_check_pattern_that_is_no_regular_expression_is_a_warning():
    doc, _, _ = D.import_profile(copy.deepcopy(RAW), "p")
    doc["settings"]["verify"] = {"checks": [{**CHECK, "pass_regex": "("}]}
    said = D.validate(doc, "p")
    assert said["ok"] and any("verify.checks" in w["path"] for w in said["warnings"])


def test_a_project_resumed_on_the_workstation_can_be_paused_again(app, client):
    svc = app.state.services
    cc = svc.control
    T._deploy(app, "animaluprising")
    now = [time.time()]

    def clock():
        now[0] += 1
        return now[0]
    cc.clock = clock

    def beat(paused):
        cc.heartbeat({"source": {"id": "coordinator:ws", "kind": "coordinator", "version": "0.181.372"},
                      "contract": "foundry.cc.v1", "coordinator_version": "0.181.372",
                      "features": ["project_pause"], "projects": ["animaluprising"],
                      "project_pause": {"animaluprising": {"paused": paused}}},
                     {"client_id": "coord", "projects": []})

    def act(kind, key):
        return cc.create_action("admin", [], {"kind": kind, "project_id": "animaluprising",
                                              "idempotency_key": key, "note": "x"}, ["admin"])

    def done(status="applied"):
        for x in cc.claim("coordinator:ws", ["animaluprising"], []):
            cc.report(x["action_id"], "coordinator:ws", status, "ok", {})
    beat(False)
    act("project_pause", "k1-aaaaaaaa")
    done()
    beat(True)
    with pytest.raises(Exception):
        act("project_pause", "k2-aaaaaaaa")              # it is paused
    beat(False)                                          # resumed on the workstation itself
    act("project_pause", "k3-aaaaaaaa")
    done()
    # before the next status the action just applied is the newest word
    act("project_resume", "k4-aaaaaaaa")


def test_every_way_the_agent_answers_takes_the_personas_request_settings():
    """11/R1: the coding pipeline's worker calls had no effort, sampling or output cap."""
    import asyncio

    from foundry_router.brain.agent import AgentRunner

    class Seen(Exception):
        pass

    for name in ("run", "run_worker_tools", "run_main", "run_pipeline"):
        got = []
        me = AgentRunner.__new__(AgentRunner)

        def note(persona, got=got):
            got.append(persona)
            raise Seen
        me._set_request = note
        ctx = type("Ctx", (), {"persona": {"virtual_name": "P"}, "messages": []})()

        async def go(fn=getattr(me, name), ctx=ctx):
            async for _ in fn(ctx):
                pass
        try:
            asyncio.run(go())
        except Seen:
            pass
        assert got == [{"virtual_name": "P"}], name
