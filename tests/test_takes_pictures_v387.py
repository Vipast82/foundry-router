"""v0.181.387: one test for "this model takes pictures", asked everywhere a picture is routed.

A model takes pictures when its own backend reported it (`capabilities`, the probe's word) or
when it carries the `vision` tag. The steer for a request with a picture, the Foundry-Vision
filter and the worker's attachment used to read the tag alone. (What a persona with a fixed
model list does when none of its models can see: tests/test_fixed_list_v387.py.)

The ladder tests go through `AgentRunner._main_ladder`, the function a main-mode request
asks for its models."""
import json

import pytest

from foundry_router.brain import agent as A
from foundry_router.brain.agent import (AgentRunner, RequestContext,
                                        _filter_required_tags, _model_has_vision,
                                        _steer_vision_when_images, takes_pictures)
from foundry_router.config import AgentBrainConfig, GuardrailsConfig, MeridianConfig
from foundry_router.db import Database
from foundry_router.guardrails import GuardrailEngine, RequestGuardState
from foundry_router.pool.protocols import ChatResult
from foundry_router.registry.models_db import ModelRegistry
from foundry_router.tools.mcp_client import MCPManager
from foundry_router.tools.sync import ToolRegistry
from foundry_router.usage import MeridianUsage, RequestLogger

PNG = "iVBORw0KGgoAAAANSUhEUg_fake_png_payload"
PICTURE = [{"role": "user", "content": "what is in this picture?", "images": [PNG]}]
TEXT = [{"role": "user", "content": "what is two and two?"}]
SEES = json.dumps(["completion", "tools", "vision"])      # what a backend's own probe reports
BLIND = json.dumps(["completion", "tools"])


class Pool:
    def __init__(self, ids):
        self.ids = list(ids)

    def available_models(self):
        return {m: ["b"] for m in self.ids}

    def backend_info(self, m):
        return {"name": "b", "type": "ollama", "url": "http://x", "api_key": None}

    async def loaded_models(self):
        return []

    async def chat(self, *a, **k):
        return ChatResult(content="ok", prompt_tokens=1, completion_tokens=1), "b"


class Brain:
    cfg = AgentBrainConfig()


def world(tmp_path, models):
    """models: {id: (capabilities json or None, tags list)}"""
    db = Database(tmp_path / "v.sqlite")
    reg = ModelRegistry(db)
    for mid, (caps, tags) in models.items():
        reg.upsert_auto(mid, source="discovery", relative_cost_tier="free", tags=json.dumps(tags),
                        context_length=32000)
        if caps is not None:
            db.execute("UPDATE models SET capabilities=? WHERE id=?", (caps, mid))
    pool = Pool(models)
    meridian = MeridianUsage(MeridianConfig(), client=None, db=db)
    runner = AgentRunner(Brain(), pool, ToolRegistry(db, reg, MCPManager([], db)), reg,
                         GuardrailEngine(GuardrailsConfig(), db, meridian), meridian)
    return runner, reg, db


def ctx_for(db, persona, messages):
    return RequestContext(persona=persona, messages=messages, guard=RequestGuardState(),
                          logger=RequestLogger(db, persona["virtual_name"], persona["virtual_name"],
                                               "agent", "x"))


def persona(name="Foundry-Local", allow=(), pins=(), **more):
    return {"virtual_name": name, "benchmark_category": "general_chat", "execution_mode": "main",
            "model_allowlist": json.dumps(list(allow)), "pinned_models": json.dumps(list(pins)), **more}


# ------------------------------------------------------------------ the one test

def test_a_model_takes_pictures_when_its_backend_says_so_or_it_has_the_tag():
    assert takes_pictures({"capabilities": SEES, "tags": json.dumps(["tool-calling"])}) is True
    assert takes_pictures({"capabilities": BLIND, "tags": json.dumps(["vision"])}) is True
    assert takes_pictures({"capabilities": ["vision"], "tags": None}) is True          # a list as it is
    assert takes_pictures({"capabilities": BLIND, "tags": json.dumps(["tool-calling"])}) is False
    for nothing in ({}, None, {"capabilities": None, "tags": None}, {"capabilities": "not json", "tags": "{}"},
                    {"capabilities": json.dumps(["Vision-ish"]), "tags": json.dumps(["revision"])}):
        assert takes_pictures(nothing) is False, nothing


def test_every_place_that_asks_uses_the_one_test():
    """A second way of asking is how two places came to disagree. The words `"vision" in`
    stand in the router's code once: in takes_pictures (and where a list of capabilities that
    was already put together is read out for a client)."""
    import re
    from pathlib import Path
    root = Path(A.__file__).resolve().parents[1]
    asked = {}
    for f in sorted(root.rglob("*.py")):
        text = f.read_text(encoding="utf-8")
        hits = [ln.strip() for ln in text.splitlines() if re.search(r"""["']vision["'] in """, ln)]
        if hits:
            asked[f.relative_to(root).as_posix()] = hits
    assert set(asked) == {"brain/agent.py", "facade/ollama_api.py", "registry/models_db.py", "ui/routes.py"}, asked
    assert asked["brain/agent.py"] == ['return "vision" in said']          # takes_pictures itself
    # the facade and the page read `vision` out of a persona's list that was built with
    # takes_pictures; the registry merges the tag when a backend reports it
    for line in asked["facade/ollama_api.py"] + asked["ui/routes.py"]:
        assert "mcaps" in line or " caps" in line or 'm["capabilities"]' in line, line
    assert asked["registry/models_db.py"] == ['if "vision" in caps:']


# ------------------------------------------------------------------ the steer

def test_the_steer_keeps_a_model_whose_backend_says_it_sees():
    ranked = [{"id": "paid-eye", "tags": json.dumps(["vision"]), "capabilities": None},
              {"id": "local-a", "tags": json.dumps(["tool-calling"]), "capabilities": SEES},
              {"id": "local-blind", "tags": json.dumps(["tool-calling"]), "capabilities": BLIND}]
    assert [r["id"] for r in _steer_vision_when_images(ranked, PICTURE)] == ["paid-eye", "local-a"]
    assert _steer_vision_when_images(ranked, TEXT) == ranked     # no picture: nothing changes
    blind = [ranked[2]]
    assert _steer_vision_when_images(blind, PICTURE) == blind    # nobody sees, no list: the candidates stand


def test_the_vision_filter_of_a_persona_counts_what_the_backend_says():
    ranked = [{"id": "local-a", "tags": json.dumps(["tool-calling"]), "capabilities": SEES},
              {"id": "local-blind", "tags": json.dumps(["tool-calling"]), "capabilities": BLIND},
              {"id": "coder", "tags": json.dumps(["coding"]), "capabilities": BLIND}]
    eye = {"required_tags": json.dumps(["vision"])}
    assert [r["id"] for r in _filter_required_tags(ranked, eye)] == ["local-a"]
    # another tag is a tag: what a backend reports is not asked for it
    assert [r["id"] for r in _filter_required_tags(ranked, {"required_tags": json.dumps(["coding"])})] == ["coder"]
    assert _filter_required_tags(ranked, {"required_tags": "[]"}) == ranked


# ------------------------------------------------------------------ a persona's own models

LOCALS = {"local-a": (SEES, ["tool-calling"]), "local-b": (SEES, ["tool-calling"]),
          "paid-eye": (None, ["vision", "reasoning"]), "paid-text": (None, ["reasoning"])}


async def test_a_picture_stays_on_a_personas_own_models_when_they_can_see(tmp_path):
    runner, reg, db = world(tmp_path, LOCALS)
    p = persona(allow=["local-a", "local-b"], pins=["local-a", "local-b"])
    ids, _ = await runner._main_ladder(ctx_for(db, p, PICTURE), p)
    assert ids == ["local-a", "local-b"]
    ids, _ = await runner._main_ladder(ctx_for(db, p, TEXT), p)
    assert ids == ["local-a", "local-b"]                         # text: as it always was
    assert _model_has_vision(reg, "local-a") and not _model_has_vision(reg, "paid-text")


async def test_a_mixed_route_steers_a_picture_to_the_models_that_see(tmp_path):
    runner, reg, db = world(tmp_path, {**LOCALS, "local-blind": (BLIND, ["tool-calling"])})
    route = ["local-blind", "local-a", "paid-eye"]
    p = persona("Foundry-Mixed", allow=route, pins=route)
    ids, _ = await runner._main_ladder(ctx_for(db, p, PICTURE), p)
    assert ids == ["local-a", "paid-eye"]                        # the route's order, without the blind one
    ids, _ = await runner._main_ladder(ctx_for(db, p, TEXT), p)
    assert ids == route


async def test_without_a_picture_nothing_changes_for_any_persona(tmp_path):
    runner, reg, db = world(tmp_path, LOCALS)
    for p in (persona(allow=["local-a", "local-b"], pins=["local-a", "local-b"]),
              persona("Foundry-Open"), persona("Foundry-Paid", allow=["paid-text"], pins=["paid-text"])):
        before = reg.ranked_for_category("general_chat", list(LOCALS), limit=12, blend_tool_calling=True)
        ids, _ = await runner._main_ladder(ctx_for(db, p, TEXT), p)
        allow = json.loads(p["model_allowlist"])
        assert ids == (allow or [r["id"] for r in before]), p["virtual_name"]


# ------------------------------------------------------------------ the worker's attachment, the client's view

async def test_a_worker_whose_backend_says_it_sees_gets_the_picture_without_being_asked(tmp_path):
    from tests.test_multimodal import PNG_B64, ScriptedBrain, VisionPool, _ASK_PARAMS, ToolDef
    db = Database(tmp_path / "w.sqlite")
    reg = ModelRegistry(db)
    reg.upsert_auto("local-a", source="discovery", relative_cost_tier="free", tags=json.dumps(["tool-calling"]))
    db.execute("UPDATE models SET capabilities=? WHERE id='local-a'", (SEES,))
    tools = ToolRegistry(db, reg, MCPManager([], db))
    tools.tools["ask_local_a"] = ToolDef(name="ask_local_a", kind="model", description="",
                                         model_id="local-a", parameters=_ASK_PARAMS)

    class P(VisionPool):
        def available_models(self):
            return {"local-a": ["b"]}
    pool = P()
    meridian = MeridianUsage(MeridianConfig(), client=None, db=db)
    brain = ScriptedBrain([
        ChatResult(tool_calls=[{"id": "1", "name": "ask_local_a", "arguments": {"prompt": "describe it"}}]),
        ChatResult(tool_calls=[{"id": "2", "name": "return_to_user", "arguments": {"use_last_result": True}}])])
    runner = AgentRunner(brain, pool, tools, reg, GuardrailEngine(GuardrailsConfig(), db, meridian), meridian)
    ctx = RequestContext(persona={"virtual_name": "Foundry-Chat", "benchmark_category": "general_chat"},
                         messages=[{"role": "user", "content": "what is this", "images": [PNG_B64]}],
                         guard=RequestGuardState(),
                         logger=RequestLogger(db, "Foundry-Chat", "Foundry-Chat", "agent", "x"))
    [ev async for ev in runner.run(ctx)]
    model, message = pool.messages_seen[0]
    assert model == "local-a" and message.get("images") == [PNG_B64]


def test_the_documents_and_notes_say_it():
    from pathlib import Path
    root = Path(A.__file__).resolve().parents[2]
    notes = (root / "docs" / "RELEASE_NOTES.md").read_text(encoding="utf-8")
    assert "## v0.181.387 - A persona with a model list never leaves it, and a picture stays on its own" in notes
