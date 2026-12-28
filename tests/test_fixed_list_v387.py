"""v0.181.387: a persona with a fixed model list never answers from a model outside it.

A list is a non-empty `model_allowlist`, or, without one, a route set by `pinned_models`
(persona_list.py). When none of its own models can answer, the request fails with one message
that names the persona and says why, and the event log records it. A persona without a list is
routed as before.

Through the functions each path asks (`_main_ladder`, `run_main`, the router model's tool call,
the direct path's picks) and through the HTTP route with real backends standing in."""
import json

import pytest

from foundry_router import lanes, persona_list as PL
from foundry_router.brain import agent as A
from foundry_router.brain.agent import (AgentRunner, RequestContext, _filter_model_allowlist,
                                        _filter_required_tags, _mark_user_requested,
                                        _steer_vision_when_images)
from foundry_router.brain.fallback import fallback_candidates, pick_fallback_model
from foundry_router.pool.protocols import ChatResult
from tests.test_strict_routing import HITS, _ask, strict  # noqa: F401 (fixture)
from tests.test_takes_pictures_v387 import BLIND, PICTURE, SEES, TEXT, ctx_for, persona, world

LOCAL = ["local-a", "local-b"]


def run(agen):
    import asyncio

    async def go():
        return [e async for e in agen]
    return asyncio.run(go())


# ------------------------------------------------------------------ what a list is

def test_what_a_fixed_list_is():
    allow = {"model_allowlist": json.dumps(["qwen:27b", "claude"]), "pinned_models": json.dumps(["other"])}
    assert PL.fixed(allow) == ["qwen:27b", "claude"] and PL.has_list(allow)      # the allow-list, when there is one
    assert PL.on_list(allow, "qwen:27b") and PL.on_list(allow, "qwen") and PL.on_list(allow, "qwen:8b")
    assert PL.on_list(allow, "claude:latest") and not PL.on_list(allow, "other") and not PL.on_list(allow, "qwen2")
    pins = {"model_allowlist": "[]", "pinned_models": json.dumps(["sonnet", "gpt"])}
    assert PL.fixed(pins) == ["sonnet", "gpt"] and PL.on_list(pins, "gpt") and not PL.on_list(pins, "gpt:x")
    for none in ({}, None, {"model_allowlist": None, "pinned_models": "[]"}, {"model_allowlist": "not json"}):
        assert PL.fixed(none) == [] and not PL.has_list(none) and PL.on_list(none, "anything")
    assert PL.keep(allow, ["a", "qwen", "claude"]) == ["qwen", "claude"] and PL.keep({}, ["a", "b"]) == ["a", "b"]
    msg = PL.message({"virtual_name": "Foundry-Local", **allow}, "none of them is reachable right now")
    assert msg.startswith("Foundry-Local: none of this persona's own models can answer: none of them is "
                          "reachable right now.") and "(qwen:27b, claude)" in msg and "no other model was used" in msg


# ------------------------------------------------------------------ main-model mode

ONLINE = {"free-online": (None, ["reasoning"]), "paid-eye": (None, ["vision"])}


async def test_a_persona_whose_own_models_are_down_does_not_answer_from_another(tmp_path):
    """Foundry-Local on 2026-12-22: its two local models were not reachable, a free model
    elsewhere was, and that one answered. Now nothing answers, and the message says why."""
    runner, reg, db = world(tmp_path, ONLINE)                    # the local backend is down
    p = persona(allow=LOCAL, pins=LOCAL)
    ctx = ctx_for(db, p, TEXT)
    assert await runner._main_ladder(ctx, p) == ([], [])
    evs = [e async for e in runner.run_main(ctx)]
    assert [e.kind for e in evs if e.kind in ("answer", "error")] == ["error"]
    said = evs[-1].text
    assert said.startswith("Foundry-Local: none of this persona's own models can answer: none of them is "
                           "reachable right now.") and "(local-a, local-b)" in said
    [row] = db.query("SELECT level, source, message, detail FROM event_log WHERE source='routing'")
    assert row["level"] == "warning" and row["message"] == said[:500]
    assert json.loads(row["detail"])["code"] == "list_unavailable"


async def test_a_route_set_by_pins_alone_is_a_list_too(tmp_path):
    runner, reg, db = world(tmp_path, {**ONLINE, "local-a": (SEES, [])})
    p = persona("Foundry-Pins", pins=["local-b", "local-a"])
    assert (await runner._main_ladder(ctx_for(db, p, TEXT), p))[0] == ["local-a"]    # the one that is up
    q = persona("Foundry-Pins", pins=["local-b"])
    assert (await runner._main_ladder(ctx_for(db, q, TEXT), q))[0] == []
    # a persona with no list is routed as before: every reachable model
    free = persona("Foundry-Open")
    assert set((await runner._main_ladder(ctx_for(db, free, TEXT), free))[0]) == {"free-online", "paid-eye", "local-a"}


async def test_a_listed_model_is_never_cut_from_its_own_route_by_the_ranking(tmp_path):
    """Twelve candidates, five to a tier: the cut is made among all reachable models. A
    persona's own model that ranks behind them must still be on its route."""
    many = {f"m{i:02d}": (None, ["reasoning"]) for i in range(30)}
    runner, reg, db = world(tmp_path, {**many, "zz-own": (None, [])})
    p = persona("Foundry-One", allow=["zz-own"], pins=["zz-own"])
    assert (await runner._main_ladder(ctx_for(db, p, TEXT), p))[0] == ["zz-own"]


async def test_a_picture_and_a_persona_whose_models_cannot_see(tmp_path):
    runner, reg, db = world(tmp_path, {**ONLINE, "local-blind": (BLIND, ["tool-calling"])})
    p = persona(allow=["local-blind"], pins=["local-blind"])
    ctx = ctx_for(db, p, PICTURE)
    assert (await runner._main_ladder(ctx, p))[0] == []          # not to paid-eye, which is not its own
    evs = [e async for e in runner.run_main(ctx)]
    assert evs[-1].kind == "error" and "none of the reachable ones can take pictures" in evs[-1].text
    assert (await runner._main_ladder(ctx_for(db, p, TEXT), p))[0] == ["local-blind"]
    # a model whose backend reported nothing is tried, as before: it may well see
    (tmp_path / "u").mkdir()
    runner2, reg2, db2 = world(tmp_path / "u", {**ONLINE, "local-unknown": (None, [])})
    q = persona(allow=["local-unknown"], pins=["local-unknown"])
    assert (await runner2._main_ladder(ctx_for(db2, q, PICTURE), q))[0] == ["local-unknown"]


def test_the_three_filters_and_a_persona_with_a_list():
    ranked = [{"id": "a", "tags": "[]", "capabilities": BLIND}, {"id": "b", "tags": "[]", "capabilities": None}]
    listed = {"model_allowlist": json.dumps(["a", "b"])}
    # no way out of the allow-list
    assert _filter_model_allowlist(ranked, {"model_allowlist": json.dumps(["zz"])}) == []
    assert _filter_model_allowlist(ranked, {"model_allowlist": "[]"}) == ranked
    # a picture: known-blind models are left out for a persona with a list; without one, as before
    assert [r["id"] for r in _steer_vision_when_images(ranked, PICTURE, listed)] == ["b"]
    assert _steer_vision_when_images(ranked, PICTURE, {}) == ranked
    assert _steer_vision_when_images(ranked, PICTURE) == ranked
    # required tags stay inside whatever they are given
    assert _filter_required_tags(ranked, {"required_tags": json.dumps(["vision"]), **listed}) == ranked
    # the user's "use <model>" brings back only one of the persona's own
    assert [r["id"] for r in _mark_user_requested(ranked, ["zz", "b"], None, listed)] == ["b", "a"]
    assert [r["id"] for r in _mark_user_requested(ranked[:1], ["b"], type("R", (), {"get": lambda s, m: {}})(), {})] == ["b", "a"]


# ------------------------------------------------------------------ the router model's path

def _brain_world(tmp_path, persona_row, brain_calls):
    from tests.test_multimodal import PNG_B64, ScriptedBrain, VisionPool, _make
    runner, ctx, brain, pool = _make(tmp_path, brain_calls)
    ctx.persona = persona_row
    return runner, ctx, brain, pool


async def test_the_router_model_is_offered_and_may_call_only_the_personas_own_models(tmp_path):
    p = {"virtual_name": "Foundry-Eye", "benchmark_category": "general_chat",
         "model_allowlist": json.dumps(["llava:13b"])}
    runner, ctx, brain, pool = _brain_world(tmp_path, p, [
        ChatResult(tool_calls=[{"id": "1", "name": "ask_text_model", "arguments": {"prompt": "x"}}]),
        ChatResult(tool_calls=[{"id": "2", "name": "ask_llava_13b", "arguments": {"prompt": "x"}}]),
        ChatResult(tool_calls=[{"id": "3", "name": "return_to_user", "arguments": {"use_last_result": True}}])])
    specs = runner._own_specs(p, runner.tool_registry.specs_for_persona(p))
    assert [s["function"]["name"] for s in specs if s["function"]["name"].startswith("ask_")] == ["ask_llava_13b"]
    every = runner._own_specs({}, runner.tool_registry.specs_for_persona({}))
    assert {s["function"]["name"] for s in every} >= {"ask_llava_13b", "ask_text_model"}
    evs = [e async for e in runner.run(ctx)]
    assert [m for m, _ in pool.messages_seen] == ["llava:13b"]   # text-model was never asked
    thinks = " | ".join(e.text for e in evs if e.kind == "think")
    assert "text-model is not one of this persona's own models" in thinks
    tool_msgs = [m.get("content") for call in brain.calls for m in call if m.get("role") == "tool"]
    assert any("DENIED: text-model is not on this persona's model list (llava:13b)" in str(x) for x in tool_msgs)


async def test_the_router_models_own_words_are_never_a_listed_personas_answer(tmp_path):
    p = {"virtual_name": "Foundry-Eye", "benchmark_category": "general_chat",
         "model_allowlist": json.dumps(["llava:13b"])}
    # (a) it answers itself through return_to_user, with no worker asked: refused
    runner, ctx, brain, pool = _brain_world(tmp_path, p, [
        ChatResult(tool_calls=[{"id": "1", "name": "return_to_user", "arguments": {"answer": "I know this one."}}])])
    evs = [e async for e in runner.run(ctx)]
    assert [e.kind for e in evs if e.kind in ("answer", "error")] == ["error"]
    assert "the router model replied in its own words, and it is not one of them" in evs[-1].text
    assert evs[-1].text.startswith("Foundry-Eye: none of this persona's own models can answer")
    assert pool.messages_seen == []
    # (b) a worker answered, and the router model then writes its own text: the worker's is sent
    (tmp_path / "b").mkdir()
    runner, ctx, brain, pool = _brain_world(tmp_path / "b", p, [
        ChatResult(tool_calls=[{"id": "1", "name": "ask_llava_13b", "arguments": {"prompt": "x"}}]),
        ChatResult(tool_calls=[{"id": "2", "name": "return_to_user", "arguments": {"answer": "My own summary."}}])])
    evs = [e async for e in runner.run(ctx)]
    assert [e.text for e in evs if e.kind == "answer"] == ["It is a cat."]
    # (c) none of its own models is reachable: refused before the router model is asked at all
    (tmp_path / "c").mkdir()
    gone = {**p, "model_allowlist": json.dumps(["not-there"])}
    runner, ctx, brain, pool = _brain_world(tmp_path / "c", gone, [ChatResult(content="hello")])
    evs = [e async for e in runner.run(ctx)]
    assert [e.kind for e in evs] == ["error"] and "none of them is reachable right now" in evs[0].text
    assert brain.calls == [] and pool.messages_seen == []
    # a persona without a list: the router model's own answer goes out, as before
    (tmp_path / "d").mkdir()
    runner, ctx, brain, pool = _brain_world(tmp_path / "d", {"virtual_name": "Foundry-Chat",
                                                               "benchmark_category": "general_chat"}, [
        ChatResult(tool_calls=[{"id": "1", "name": "return_to_user", "arguments": {"answer": "I know this one."}}])])
    assert [e.text for e in [e async for e in runner.run(ctx)] if e.kind == "answer"] == ["I know this one."]


async def test_a_question_of_the_router_models_own_is_not_sent_either(tmp_path):
    p = {"virtual_name": "Foundry-Eye", "benchmark_category": "general_chat",
         "model_allowlist": json.dumps(["llava:13b"])}
    runner, ctx, brain, pool = _brain_world(tmp_path, p, [
        ChatResult(tool_calls=[{"id": "1", "name": "ask_user", "arguments": {"question": "Which one do you mean?"}}])])
    evs = [e async for e in runner.run(ctx)]
    assert [e.kind for e in evs if e.kind in ("answer", "error", "ask_user")] == ["error"]
    (tmp_path / "open").mkdir()
    runner, ctx, brain, pool = _brain_world(tmp_path / "open", {"virtual_name": "Foundry-Chat",
                                                                  "benchmark_category": "general_chat"}, [
        ChatResult(tool_calls=[{"id": "1", "name": "ask_user", "arguments": {"question": "Which one do you mean?"}}])])
    assert [e.text for e in [e async for e in runner.run(ctx)] if e.kind == "ask_user"] == ["Which one do you mean?"]


def test_a_route_of_pins_is_tried_in_pin_order_and_the_refusal_has_a_known_code():
    from foundry_router.errors import denial_category
    pool, reg = _Pool({"gpt": "openai-compatible", "sonnet": "anthropic-compatible", "loc": "ollama"}), _Reg()
    pins = {"pinned_models": json.dumps(["sonnet", "gpt"])}
    assert pick_fallback_model(pool, reg, pins, "hi") == "sonnet"             # not "gpt", which sorts first
    assert pick_fallback_model(pool, reg, {"pinned_models": json.dumps(["gpt", "sonnet"])}, "hi") == "gpt"
    mixed = {"pinned_models": json.dumps(["sonnet", "loc"])}
    assert pick_fallback_model(pool, reg, mixed, "hi") == "loc"               # a local pin first, as always
    assert denial_category(PL.CODE) == "route"
    from foundry_coordinator.adapters.denial import foundry_denial
    d = foundry_denial('{"error": "X: none of this persona\'s own models can answer", "code": "list_unavailable"}')
    assert d and (getattr(d, "category", None) or d.get("category")) == "route"


def test_the_retry_after_a_refusal_stays_on_the_list(tmp_path):
    runner, reg, db = world(tmp_path, {"own": (None, []), "free-spirit": (None, [])})
    db.execute("UPDATE models SET content_policy='permissive' WHERE id='free-spirit'")
    assert runner._best_permissive("general_chat", exclude="own") == "free-spirit"
    listed = {"model_allowlist": json.dumps(["own"])}
    assert runner._best_permissive("general_chat", exclude="own", persona=listed) is None


# ------------------------------------------------------------------ the direct path's picks

class _Pool:
    def __init__(self, models):
        self.m = models                                          # {id: backend type}

    def available_models(self):
        return {k: ["b"] for k in self.m}

    def backend_info(self, mid):
        t = self.m.get(mid)
        return None if t is None else {"name": "b", "type": t, "subscription": t != "ollama"}


class _Reg:
    def get(self, mid):
        return {}

    def ranked_for_category(self, category, ids, limit=20, **kw):
        return [{"id": i} for i in sorted(ids)][:limit]


def test_the_single_pick_and_its_failover_list_stay_on_the_list():
    pool, reg = _Pool({"local-x": "ollama", "paid-y": "anthropic-compatible", "local-own": "ollama"}), _Reg()
    listed = {"model_allowlist": json.dumps(["local-own"])}
    gone = {"model_allowlist": json.dumps(["not-there"])}
    pins = {"pinned_models": json.dumps(["paid-y"])}
    assert pick_fallback_model(pool, reg, listed, "hi") == "local-own"
    assert pick_fallback_model(pool, reg, gone, "hi") is None    # it used to pick another local model
    assert pick_fallback_model(pool, reg, pins, "hi") == "paid-y"
    assert fallback_candidates(pool, reg, listed, "hi", limit=6) == ["local-own"]
    assert fallback_candidates(pool, reg, gone, "hi") == []
    assert fallback_candidates(pool, reg, pins, "hi", limit=6) == ["paid-y"]
    two = {"pinned_models": json.dumps(["paid-y", "local-x", "local-own"])}
    assert fallback_candidates(pool, reg, two, "hi", limit=6) == ["local-x", "paid-y", "local-own"]   # a local pin, then pin order
    # no list: local first, then the rest, as before
    assert fallback_candidates(pool, reg, {}, "hi", limit=6) == ["local-own", "local-x", "paid-y"]


def test_a_conversation_does_not_return_to_a_model_that_is_not_the_personas_own(monkeypatch):
    svc = type("S", (), {"pool": _Pool({"own": "ollama", "old-home": "ollama"}), "registry": _Reg()})()
    facts = lanes.facts_for({"virtual_name": "P"}, [{"role": "user", "content": "hi"}], False)
    monkeypatch.setattr(lanes, "all_models", lambda pool: ["own", "old-home"])
    monkeypatch.setattr(lanes, "pin_get", lambda key: "old-home")
    monkeypatch.setattr(lanes, "_pin_applies", lambda svc, persona, pin: True)
    monkeypatch.setattr(lanes, "lane_cfg", lambda svc, m: None)
    listed = {"virtual_name": "P", "model_allowlist": json.dumps(["own"])}
    assert lanes.divert(svc, listed, "own", facts) == ("own", "")
    assert lanes.divert(svc, {"virtual_name": "P"}, "own", facts)[0] == "old-home"         # no list: as before
    # "divert when busy" does not bring it back to a model that is no lane either
    monkeypatch.setattr(lanes, "is_local", lambda svc, m: True)
    monkeypatch.setattr(lanes, "model_free", lambda svc, m: True)
    assert lanes.divert(svc, {**listed, "divert_when_busy": 1}, "own", facts) == ("own", "")
    # but to a lane it was sent to by that setting, it does return
    monkeypatch.setattr(lanes, "lane_cfg", lambda svc, m: {"lane": True} if m == "old-home" else None)
    monkeypatch.setattr(lanes, "eligible", lambda cfg, facts, pinned=False: (True, ""))
    assert lanes.divert(svc, {**listed, "divert_when_busy": 1}, "own", facts)[0] == "old-home"


def test_escalate_when_local_busy_stays_on_the_list_and_the_page_says_where_the_others_can_go():
    from pathlib import Path
    from foundry_router.facade.ollama_api import _available_paid
    svc = type("S", (), {"pool": _Pool({"loc": "ollama", "sonnet": "anthropic-compatible",
                                        "gpt": "openai-compatible"}), "registry": _Reg()})()
    assert _available_paid(svc, {}) == ["sonnet", "gpt"]                         # no list: every paid model
    assert _available_paid(svc, {"model_allowlist": json.dumps(["gpt", "loc"])}) == ["gpt"]
    assert _available_paid(svc, {"pinned_models": json.dumps(["loc", "sonnet"])}) == ["sonnet"]   # pins are a list
    assert _available_paid(svc, {"pinned_models": json.dumps(["loc"])}) == []    # nothing to escalate to
    page = (Path(A.__file__).resolve().parents[1] / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    for said in ("the paid model is one of that list; with no paid model on it, nothing is escalated",
                 "a request can be answered by a lane model outside 'Only these models' or the pinned models",
                 "need not be on the persona's model list: with review switched on, its corrected text replaces"):
        assert said in page, said
    for old in ("Safety valve: if none are reachable, the full pool is used", "flexible = previous behaviour",
                "before degrading to a local model on exhaustion"):
        assert old not in page, old
    # a help text is one attribute: no double quote inside it cuts it short
    import re
    for m in re.finditer(r'<label title="([^"]*)"', page):
        assert not m.group(1).rstrip().endswith(("own models;", "and")), m.group(1)[-80:]
    assert "'divert when busy' and 'escalate when local busy' apply." in page


# ------------------------------------------------------------------ through the HTTP route

def _events(svc):
    return [(r["level"], r["message"], json.loads(r["detail"] or "{}"))
            for r in svc.db.query("SELECT level, message, detail FROM event_log WHERE source='routing' ORDER BY id")]


@pytest.mark.parametrize("mode", ["direct", "main"])
def test_over_http_a_listed_persona_with_nothing_of_its_own_fails_and_asks_no_backend(strict, client, mode):
    strict.personas.upsert("Own-Only", execution_mode=mode, model_allowlist=["strata-a", "strata-b"],
                           pinned_models=["strata-a", "strata-b"])
    if getattr(strict, "agent", None) is not None:
        strict.agent.pool = strict.pool                          # the ladder is asked of the same backends
    r = _ask(client, "Own-Only")
    assert r.status_code == 503, r.text
    body = r.json()
    assert body["code"] == "list_unavailable" and body["persona"] == "Own-Only"
    assert body["error"].startswith("Own-Only: none of this persona's own models can answer: none of them "
                                    "is reachable right now.") and "(strata-a, strata-b)" in body["error"]
    assert HITS == []                                            # no backend was asked: not the local one, not the paid one
    [(level, message, detail)] = _events(strict)
    assert level == "warning" and detail["code"] == "list_unavailable" and detail["persona"] == "Own-Only"
    assert strict.db.query("SELECT status FROM request_log ORDER BY id DESC LIMIT 1")[0]["status"] == "error"


def test_over_http_a_picture_for_a_listed_persona_whose_models_cannot_see_asks_no_model(strict, client):
    strict.registry.upsert_auto("qwen-local", source="discovery")
    strict.db.execute("UPDATE models SET capabilities=? WHERE id='qwen-local'", (BLIND,))
    strict.personas.upsert("Own-Blind", execution_mode="direct", model_allowlist=["qwen-local"], pinned_models=[])
    r = client.post("/api/chat", json={"model": "Own-Blind", "stream": False, "messages": [
        {"role": "user", "content": "what is this", "images": ["iVBORw0KGgoAAAANSUhEUg_fake"]}]})
    # the plain reply a chat program can show, as before; no model is asked; and the event log
    # has its line, because the persona has a list
    assert r.status_code == 200, r.text
    text = r.json()["message"]["content"]
    assert "Own-Blind can't read the attached image" in text and "qwen-local" in text
    assert HITS == [] and [d["code"] for _, _, d in _events(strict)] == ["list_unavailable"]
    # what a persona says it can do is what its own models can do: another reachable model
    # that sees does not make a persona with a route of pins "see"
    from foundry_router.facade.ollama_api import _persona_capabilities
    strict.registry.upsert_auto("other-local", source="discovery")
    strict.db.execute("UPDATE models SET capabilities=? WHERE id='other-local'", (SEES,))
    strict.personas.upsert("Pins-Blind", execution_mode="direct", model_allowlist=[], pinned_models=["qwen-local"])
    strict.personas.upsert("Open-Eyes", execution_mode="direct", model_allowlist=[], pinned_models=[])
    assert "vision" not in _persona_capabilities(strict, strict.personas.get("Pins-Blind"))
    assert "vision" in _persona_capabilities(strict, strict.personas.get("Open-Eyes"))


def test_over_http_a_refused_model_hands_over_to_another_of_the_personas_own(strict, client, monkeypatch):
    """Its first model is refused by the guardrail and it has no local model of its own: the
    next of its own models that is allowed answers. It fails only when none of them may."""
    from types import SimpleNamespace
    from foundry_router.facade import ollama_api as OA
    strict.personas.upsert("Two-Own", execution_mode="direct", model_allowlist=["gpt-5.5", "qwen-local"],
                           pinned_models=[])
    real = strict.guardrails.check_paid_call

    async def deny_local_first(mid, info, meta, guard, eff, **k):
        v = await real(mid, info, meta, guard, eff, **k)
        if mid == "qwen-local":
            return SimpleNamespace(allowed=False, reason="held for this test", code="",
                                   needs_confirmation=False)
        return v
    monkeypatch.setattr(strict.guardrails, "check_paid_call", deny_local_first)
    monkeypatch.setattr(OA, "_local_fallback", lambda svc, persona: None)        # no local model to land on
    monkeypatch.setattr(OA, "pick_fallback_model", lambda *a, **k: "qwen-local")
    r = _ask(client, "Two-Own")
    assert r.status_code == 200, r.text
    assert HITS == ["cpa-host"] and _events(strict) == []                        # its other own model answered


def test_over_http_a_route_of_pins_alone_does_not_fall_to_another_model(strict, client):
    strict.personas.upsert("Pins-Only", execution_mode="direct", model_allowlist=[], pinned_models=["not-there"])
    r = _ask(client, "Pins-Only")
    assert r.status_code == 503 and r.json()["code"] == "list_unavailable" and HITS == []


def test_over_http_a_listed_persona_answers_from_its_own_model_and_one_without_a_list_as_before(strict, client):
    strict.personas.upsert("Own-Local", execution_mode="direct", model_allowlist=["qwen-local"], pinned_models=[])
    r = _ask(client, "Own-Local")
    assert r.status_code == 200 and HITS == ["llm-host"] and _events(strict) == []
    HITS.clear()
    strict.personas.upsert("Open", execution_mode="direct", model_allowlist=[], pinned_models=[])
    assert _ask(client, "Open").status_code == 200 and len(HITS) == 1


# ------------------------------------------------------------------ the seed and the documents

def test_the_seeded_personas_this_touches_are_the_ones_the_documents_name():
    from pathlib import Path
    from foundry_router import db as D
    root = Path(A.__file__).resolve().parents[2]
    listed = sorted(p["virtual_name"] for p in [*D.STARTER_PERSONAS, D.OWNER_PERSONA,
                                                *([D.KILO_REVIEW_PERSONA] if hasattr(D, "KILO_REVIEW_PERSONA") else [])]
                    if PL.has_list({k: (json.dumps(v) if isinstance(v, list) else v) for k, v in p.items()}))
    assert "Foundry-Owner" in listed
    doc = (root / "docs" / "COMPATIBILITY.md").read_text(encoding="utf-8")
    assert "## A persona's fixed model list" in doc
    for name in ("Foundry-Owner", "Foundry-Local", "Foundry-Max", "Foundry-Kilo-Review"):
        assert name in doc[doc.index("## A persona's fixed model list"):], name
    owner = (root / "docs" / "OWNER.md").read_text(encoding="utf-8")
    assert "goes to the local one" not in owner and "the request fails and says so" in owner
