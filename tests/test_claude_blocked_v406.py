"""v0.181.406: a Claude model at a connection that is paid by the token stays out while there is a
Claude subscription, under whatever name and on every path that picks a model. The next model of
the persona's own list answers, or the refusal says why. The owner's switch lets it in."""
import json
import types
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml

from foundry_router import benchjudge, connections, frontier_assist, openrouter
from foundry_router import usage_stop as us
from foundry_router.brain.client import BrainClient, BrainUnreachable
from foundry_router.config import AgentBrainConfig, BackendConfig, BackendPoolConfig, ConfigStore
from foundry_router.db import Database
from foundry_router.guardrails import RequestGuardState
from foundry_router.main import create_app
from foundry_router.pool.base import AllBackendsFailed
from foundry_router.pool.internal import InternalPool
from tests.test_caching_v406 import ASK, CLAUDE, PAID, SUB, answer_of, headers, net  # noqa: F401

ORC, ORG, LOCAL = "anthropic/claude-opus-5.6", "google/gemini-helium", "qwen-local"
OR = BackendConfig(name="router", type="openai-compatible", url="https://openrouter.ai/api/v1",
                   priority=100, models=[ORC, ORG])
CPA = BackendConfig(name="cpa", type="openai-compatible", flavor="cliproxyapi",
                    url="http://192.0.2.8:8317/v1", priority=60)
LLM = BackendConfig(name="llm", type="openai-compatible", flavor="llamacpp",
                    url="http://192.0.2.9:8080/v1", priority=10)


def down(pool, name="plan"):
    s = pool.backends[name]
    s.healthy, s.models, s.cooldown_until = False, [], float("inf")


# ------------------------------------------------------------------ what is a Claude model

@pytest.mark.parametrize("model, is_one", [
    (ORC, True), (ORC + ":beta", True), (ORC + ":batch", True), ("anthropic/claude-3-haiku-20240307", True),
    ("~anthropic/claude-opus-latest", True), ("Anthropic/Claude-Sonnet-5.6", True),
    ("anthropic/some-new-name", True), ("openrouter/auto", True), ("openrouter/auto-beta", True),
    ("openrouter/fusion", True), ("@preset/mine", True), ("openai/gpt-5.6@preset/mine", True),
    (ORG, False), ("openai/gpt-5.6", False), ("openrouter/free", False), ("qwen/qwen3-opus-mix", False),
    ("~openai/gpt-sol-latest", False)])
def test_what_openrouter_has_of_claude(model, is_one):
    assert bool(connections.claude_at(OR, model)) is is_one
    # its other door, saved as another kind of server
    assert bool(connections.claude_at(SUB.model_copy(update={"url": "https://openrouter.ai/api"}), model)) is is_one


def test_at_any_other_server_the_name_tells():
    b = BackendConfig(name="g", type="openai-compatible", url="https://gateway.example.com/v1")
    for m in ("us.anthropic.claude-opus-5-6-v1:0", "claude-sonnet-5-6@20260101", "vertex/claude-haiku-5-5"):
        assert connections.claude_at(b, m)
    assert not connections.claude_at(b, "gpt-5.6") and connections.claude_at(PAID, "whatever-it-is")
    for m in ("someone/Qwen3-14B-Claude-Opus-Distill", "opus-mt-en-de", "llama-claude-8b"):     # local ones
        assert not connections.claude_at(b, m) and not connections.is_claude(m), m


def test_who_is_paid_by_the_token():
    paid, plan = connections.per_use, connections.is_plan
    assert paid(OR) and paid(PAID) and not plan(OR) and not plan(PAID)
    assert plan(SUB) and plan(CPA) and not paid(SUB) and not paid(CPA) and not paid(LLM) and not plan(LLM)
    # the address decides, whatever it was saved as
    for b in (SUB.model_copy(update={"url": "https://api.anthropic.com"}),
              SUB.model_copy(update={"url": "https://openrouter.ai/api"}),
              OR.model_copy(update={"subscription": True}), OR.model_copy(update={"flavor": "vllm"})):
        assert paid(b) and not plan(b), b
    assert not paid(LLM.model_copy(update={"url": "http://openrouter.ai.example.com/v1"}))
    for url in ("https://ai-gateway.vercel.sh", "https://bedrock-runtime.eu-west-1.amazonaws.com",
                "https://eu-aiplatform.googleapis.com/v1", "https://x.openai.azure.com"):
        for b in (SUB, LLM, OR):
            b = b.model_copy(update={"url": url})
            assert paid(b) and not plan(b), url
    # somebody's own server at Amazon is not Bedrock
    for url in ("http://ec2-192-0-2-9.eu-west-1.compute.amazonaws.com:3456", "https://x.eu-west-1.elb.amazonaws.com"):
        assert plan(SUB.model_copy(update={"url": url})) and not paid(LLM.model_copy(update={"url": url})), url
    # a server of one's own with "no subscription behind it": for Claude's real models
    b = LLM.model_copy(update={"no_plan": True})
    assert connections.billed(b, CLAUDE) and not connections.billed(b, LOCAL)
    for m in ("databricks-claude-sonnet-4", "gemini-claude-opus-4-5", "claude-instant-1.2"):
        assert connections.billed(b, m), m
    assert not connections.billed(b, "Qwen3-14B-Claude-Opus-Distill") and not connections.billed(LLM, CLAUDE)
    assert not plan(SUB.model_copy(update={"no_plan": True}))


# ------------------------------------------------------------------ the pool

@pytest.mark.parametrize("state", ["healthy", "down", "off"])
async def test_a_claude_model_stays_out_and_another_answers(net, tmp_path, state):  # noqa: F811
    sub = SUB.model_copy(update={"enabled": state != "off"})
    n = net((sub, [CLAUDE]), (OR, [ORC, ORG, "openrouter/auto"]))
    if state == "down":
        down(n.pool)
    for m in (ORC, "openrouter/auto"):
        for call in (n.pool.chat(m, ASK), anext(n.pool.chat_stream(m, ASK)), n.pool.embed(m, ["x"])):
            with pytest.raises(AllBackendsFailed, match="is blocked: it .* Claude model and router is paid per use"):
                await call
        assert n.pool.backend_info(m) is None and n.pool.backend_infos(m) == []
    assert n.sent == []
    assert (await n.pool.chat(ORG, ASK))[1] == "router"
    assert set(n.pool.available_models()) == {ORG} | ({CLAUDE} if state == "healthy" else set())
    [row] = [b for b in n.pool.backend_status() if b["name"] == "router"]
    assert set(row["blocked"]) == {ORC, "openrouter/auto"} and "the subscription plan" in row["blocked"][ORC]
    assert "blocked" not in next(b for b in n.pool.backend_status() if b["name"] == "plan")


async def test_only_the_owners_switch_lets_it_in(net):  # noqa: F811
    n = net((SUB, [CLAUDE]), (OR, [ORC, ORG]), paid_may_take_over=True)
    assert (await n.pool.chat(ORC, ASK))[1] == "router"
    assert n.pool.held_back(ORC) == "" and all("blocked" not in b for b in n.pool.backend_status())


@pytest.mark.parametrize("others, blocked", [
    ([], False),                                   # no subscription at all
    ([(CPA, ["gpt-5.6"])], False),                 # one that is for ChatGPT
    ([(CPA, ["gpt-5.6", CLAUDE])], True),          # one with a Claude sign-in too
    ([(CPA, [])], True)])                          # one that never said what it has
async def test_which_subscription_keeps_it_out(net, others, blocked):  # noqa: F811
    n = net(*others, (OR, [ORC]))
    assert bool(n.pool.held_back(ORC)) is blocked
    if not blocked:
        assert (await n.pool.chat(ORC, ASK))[1] == "router"


async def test_a_server_that_the_owner_says_is_no_plan(net):  # noqa: F811
    own, distill = LLM.model_copy(update={"no_plan": True}), "Qwen3-14B-Claude-Opus-Distill"
    n = net((SUB, [CLAUDE]), (own, ["claude-opus-5-1", LOCAL, distill]))
    with pytest.raises(AllBackendsFailed, match="is blocked"):
        await n.pool.chat("claude-opus-5-1", ASK)
    for m in (LOCAL, distill):
        assert (await n.pool.chat(m, ASK))[1] == "llm"
    assert set(n.pool.available_models()) == {CLAUDE, LOCAL, distill}


async def test_a_plan_of_another_maker_is_none_for_claude(net):  # noqa: F811
    glm = SUB.model_copy(update={"name": "glm"})
    n = net((glm, []), (OR, [ORC]))
    assert n.pool.held_back(ORC) and n.pool.plan_models.had == ""           # nothing known yet
    assert not net((OR, [ORC])).pool.held_back(ORC)          # and nothing was there, once it is removed
    n = net((glm, ["glm-5"]), (OR, [ORC]))
    assert (await n.pool.chat(ORC, ASK))[1] == "router" and n.pool.plan_models.had == ""
    assert net((OR, [ORC])).pool.plan_models.had == ""
    net((SUB, [CLAUDE]))                                    # and it does not take the place of a real one
    n = net((glm, ["glm-5"]), (OR, [ORC]))
    assert n.pool.plan_models.had == "plan" and "subscription plan" in n.pool.held_back(ORC)


def test_the_reason_is_found_by_another_tag_and_without_a_name(net):  # noqa: F811
    n = net((SUB, [CLAUDE]), (OR.model_copy(update={"models": []}), [ORC + ":beta", ORG]))
    for name in (ORC, ORC + ":beta", ORC + ":batch", ""):
        assert ORC + ":beta at router is blocked" in n.pool.held_back(name), name
    assert n.pool.held_back(ORG) == "" and n.pool.held_back("nobody-has-it") == ""


def test_a_claude_sign_in_that_ran_out_is_remembered(net):  # noqa: F811
    n = net((CPA, ["gpt-5.6", CLAUDE]), (OR, [ORC]))
    n.pool.backends["cpa"].models = ["gpt-5.6"]
    n.pool.plan_models.note(CPA, ["gpt-5.6"])
    assert "the subscription cpa" in n.pool.held_back(ORC)
    again = net((CPA, ["gpt-5.6"]), (OR, [ORC]))            # and after a restart
    assert again.pool.held_back(ORC)


# ------------------------------------------------------------------ the subscription goes, the block stays

CPA_NOW = CPA.model_copy(update={"models": ["gpt-5.6"]})


@pytest.mark.parametrize("first, after, name", [
    ([(SUB, [CLAUDE])], [], "plan"),                                                     # taken out of the list
    ([(CPA, ["gpt-5.6", CLAUDE])], [], "cpa"),                                     # known by what it listed
    ([(SUB, [CLAUDE])], [(SUB.model_copy(update={"enabled": False}), [])], "plan"),      # switched off
    ([(SUB, [CLAUDE])], [(SUB.model_copy(update={"name": "mine"}), [])], "mine"),        # renamed
    ([(SUB, [CLAUDE])], [(SUB.model_copy(update={"type": "openai-compatible", "flavor": "vllm"}), [])], "plan"),
    ([(SUB, [CLAUDE])], [(SUB.model_copy(update={"url": "https://api.anthropic.com"}), [])], "plan"),
    ([(SUB, [CLAUDE])], [(CPA_NOW, ["gpt-5.6"])], "plan")])                              # only ChatGPT's is left
async def test_the_block_outlives_the_subscription(net, first, after, name):  # noqa: F811
    net(*first, (OR, [ORC, ORG]))
    for _ in range(2):                                       # the save, and a start after it
        n = net(*after, (OR, [ORC, ORG]))
        with pytest.raises(AllBackendsFailed, match=f"is blocked.* the .*subscription {name}"):
            await n.pool.chat(ORC, ASK)
        assert n.sent == [] and "'paid connections may take over' is off" in n.pool.held_back(ORC)
        assert (await n.pool.chat(ORG, ASK))[1] == "router"
    n = net(*after, (OR, [ORC]), paid_may_take_over=True)
    assert (await n.pool.chat(ORC, ASK))[1] == "router"
    assert net(*after, (OR, [ORC])).pool.held_back(ORC)      # and switched off again


def _read(db, name, **r):
    db.execute("INSERT OR REPLACE INTO ug_state (key, value) VALUES (?,?)", (f"reading:claude:{name}", json.dumps(r)))


def test_an_update_finds_the_one_that_was_there(net):  # noqa: F811
    """It is switched off or down since before the update: its usage was read once."""
    off = SUB.model_copy(update={"enabled": False})
    n = net((off, []), (OR, [ORC]))
    _read(n.db, "plan", error="no answer", tried=5)
    assert net((off, [])).pool.plan_models.had == ""
    _read(n.db, "plan", ts=5, used=12)
    assert net((off, []), (OR, [ORC])).pool.plan_models.subs == {("plan", SUB.url): None}
    assert "You had the Claude subscription plan" in net((OR, [ORC])).pool.held_back(ORC)


def test_one_that_has_no_list_of_its_own(net):  # noqa: F811
    """Its models stand in the settings, and it tells no usage."""
    net((SUB.model_copy(update={"models": [CLAUDE]}), []))
    assert "You had the Claude subscription plan" in net((OR, [ORC])).pool.held_back(ORC)


def test_a_reading_after_the_start_counts_too(net):  # noqa: F811
    n = net((SUB, ["model-1"]))
    _read(n.db, "plan", ts=5, used=12)
    assert n.pool.plan_models.had == ""
    n.pool.plan_models.note(SUB, ["model-1"])                # the next look at its list
    assert n.pool.plan_models.had == "plan"


def test_the_examples_of_a_new_router_are_no_subscription(net):  # noqa: F811
    raw = yaml.safe_load((Path(us.__file__).parent.parent / "config.example.yaml").read_text(encoding="utf-8"))
    example = [BackendConfig(**b) for b in raw["backend_pool"]["internal"]["backends"]]
    mer = next(b for b in example if b.type == "anthropic-compatible" and b.enabled)
    n = net(*((b, []) for b in example), (PAID, [CLAUDE]), (OR, [ORC]))
    assert n.pool.held_back(CLAUDE) == n.pool.held_back(ORC) == "" and n.pool.plan_models.had == ""
    assert net((PAID, [CLAUDE])).pool.held_back(CLAUDE) == ""
    n = net((mer, [CLAUDE]), (OR, [ORC]))                    # somebody's real server has that address
    assert n.pool.held_back(ORC) and n.pool.plan_models.had == mer.name
    n.pool.backends[mer.name].models = []
    assert n.pool.held_back(ORC)


async def test_the_owner_says_that_it_was_never_one(net):  # noqa: F811
    net((SUB, [CLAUDE]), (CPA, [CLAUDE]))
    said = CPA.model_copy(update={"no_plan": True})
    assert list(net((SUB, []), (said, [CLAUDE])).pool.plan_models.subs) == [("plan", SUB.url)]
    elsewhere = SUB.model_copy(update={"no_plan": True, "url": "http://192.0.2.77:3456"})
    assert net((elsewhere, [])).pool.plan_models.had == "plan"             # of another server: that says nothing
    # its address changed, and only then said to be none: the server it was before still counts
    moved = elsewhere.model_copy(update={"no_plan": False})
    assert len(net((moved, [CLAUDE])).pool.plan_models.subs) == 2
    assert list(net((elsewhere, [CLAUDE])).pool.plan_models.subs) == [("plan", SUB.url)]
    n = net((SUB.model_copy(update={"no_plan": True}), [CLAUDE]))
    assert n.pool.plan_models.subs == {} == net((LLM, [])).pool.plan_models.subs
    assert (await n.pool.chat(CLAUDE, ASK))[1] == "plan"


def test_litellm_as_the_pool_counts_as_paid(tmp_path, net):  # noqa: F811
    lite = BackendConfig(name="litellm", type="openai-compatible", url="http://192.0.2.5:4000", priority=100)
    assert net((lite, [CLAUDE])).pool.held_back(CLAUDE) == ""
    net((SUB, [CLAUDE]))
    assert "litellm is paid per use" in net((lite, [CLAUDE, "gpt-5.6"])).pool.held_back(CLAUDE)
    assert net((lite, ["gpt-5.6"])).pool.held_back("gpt-5.6") == ""


async def test_without_a_claude_subscription_ever_nothing_changes(net):  # noqa: F811
    for others in ([], [(LLM, [LOCAL])], [(CPA, ["gpt-5.6"])], []):
        n = net(*others, (PAID, [CLAUDE]), (OR, [ORC]))
        assert (await n.pool.chat(CLAUDE, ASK))[1] == "api" and (await n.pool.chat(ORC, ASK))[1] == "router"
        assert n.pool.plan_models.had == ""


def test_a_save_that_takes_it_out_says_so(net):  # noqa: F811
    from tests.test_caching_v406 import conf
    n = net((SUB, [CLAUDE]), (OR, [ORC, ORG]))
    [note] = connections.notes(conf(SUB, OR), conf(OR), n.pool)
    assert "subscription plan is no longer in the list" in note and "'paid connections may take over'" in note
    assert ORC in note and ORG not in note
    n = net((LLM, []))
    [note] = connections.notes(conf(LLM), conf(LLM, OR), n.pool)       # a paid one is added later
    assert "stay blocked" in note
    assert connections.notes(conf(LLM, OR), conf(OR), n.pool) == []    # and is not repeated at every save
    assert connections.notes(conf(LLM), conf(LLM, OR, paid_may_take_over=True), n.pool) == []


def _files(folder, paid, *backends):
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / "config.yaml"
    file.write_text(yaml.safe_dump({"backend_pool": {"mode": "internal", "paid_may_take_over": paid, "internal": {
        "backends": [b.model_dump(include={"name", "type", "url"}) for b in backends]}}}), encoding="utf-8")
    return file


def test_a_restore_of_an_older_backup_keeps_it(tmp_path):
    """Through the start of the router: the backup has a database without the memory, and a
    configuration that lets paid connections in."""
    data, cfg = tmp_path / "data", tmp_path / "config"
    data.mkdir()
    file, dbf = _files(cfg, False, SUB, OR), data / "foundry.sqlite"
    db = Database(dbf)
    connections.Models(db).note(SUB, [CLAUDE])
    db.close()
    old = data / "restore" / "pending"
    _files(old / "config", True, OR)
    (old / "data").mkdir()
    Database(old / "data/foundry.sqlite").close()
    (old / "READY").write_text(json.dumps({"files": [{"path": "config/config.yaml"},
                                                    {"path": "data/foundry.sqlite"}]}), encoding="utf-8")
    s = create_app(config_path=file, database_path=dbf).state.services
    assert s.restored_from is not None and list(s.pool.backends) == ["router"]
    assert s.pool.plan_models.had == "plan" and not s.config_store.config.backend_pool.paid_may_take_over
    assert "is blocked" in s.pool.blocked(OR, ORC)
    s.db.close()


@pytest.mark.parametrize("was, had, kept", [(False, True, True), (True, True, False), (False, False, False)])
def test_an_older_configuration_does_not_switch_it_on(tmp_path, was, had, kept):
    store = ConfigStore(_files(tmp_path, True, OR))
    store.load()
    assert us.keep_paid(store, [("had:claude:plan", "{}")] if had else [("cut:plan", "{}")], was) is kept
    assert store.config.backend_pool.paid_may_take_over is not kept
    assert us.paid_allowed(store.path) is not kept and not us.paid_allowed(tmp_path / "none.yaml")


def test_going_back_to_the_version_before_keeps_it(tmp_path):
    from foundry_router import update_copy as uc
    data, cfg = tmp_path / "data", tmp_path / "config"
    data.mkdir()
    db = Database(data / "foundry.sqlite")
    file = _files(cfg, False, SUB, OR)
    connections.Models(db).note(SUB, [CLAUDE])
    now = uc.limits_of(data, cfg)
    assert now["paid"] is False and [k for k, _ in now["rows"]] == [f"had:claude:{SUB.url} plan"]
    for a, b in ((now, {"rows": [], "paid": True}), ({"rows": [], "paid": True}, now), (now, {"rows": [["x", "1"]]})):
        both = uc.merge(a, b)
        assert both["paid"] is False and f"had:claude:{SUB.url} plan" in dict(both["rows"])
    uc.write_limits(data, now)
    db.execute("DELETE FROM ug_state")
    store = ConfigStore(_files(cfg, True, OR))
    store.load()
    assert us.keep_limits(store, db, data) == ["paid connections do not take over from a subscription, as before"]
    assert connections.Models(db).had == "plan" and not store.config.backend_pool.paid_may_take_over
    assert file.is_file()
    db.close()


# ------------------------------------------------------------------ through the router

HITS: list = []


@pytest.fixture()
def svc(app, client):
    """The app on four connections that are answered here: a Claude subscription, OpenRouter,
    a local server."""
    s = app.state.services
    HITS.clear()

    def answer(request):
        path = request.url.path
        if request.method == "GET":
            return httpx.Response(404, json={})
        HITS.append((request.url.host, json.loads(request.content).get("model")))
        return answer_of(request, "from " + request.url.host)

    def use(**pc):
        pool = InternalPool([SUB, OR, LLM], BackendPoolConfig(**pc),
                            httpx.AsyncClient(transport=httpx.MockTransport(answer)), s.db)
        for name, models in (("plan", [CLAUDE]), ("router", [ORC, ORG]), ("llm", [LOCAL])):
            b = pool.backends[name]
            b.healthy, b.ever_checked, b.models = True, True, list(models)
            pool.plan_models.note(b.config, models)
        s.pool = s.agent.pool = pool
        return pool
    real, s.use = (s.pool, s.agent.pool), use
    s.config_store.config.agent_brain.direct_stream = False
    use()
    yield s
    s.pool, s.agent.pool = real


@pytest.fixture()
def paid_ok(svc, monkeypatch):
    """The usage and cost limits say yes, except for what is named `full`."""
    full: set = set()

    async def check(mid, info, *a, **kw):
        no = (info or {}).get("name") in full
        return SimpleNamespace(allowed=not no, reason="its window is full" if no else "", code="",
                               needs_confirmation=False, retry_after=None)
    monkeypatch.setattr(svc.guardrails, "check_paid_call", check)
    return full


def ask(client, model, **kw):
    return client.post("/api/chat", json={"model": model, "stream": False, "messages": [
        {"role": "user", "content": "hi"}], **kw})


KINDS = [("direct", "strict"), ("direct", ""), ("main", "")]


@pytest.mark.parametrize("state", ["healthy", "full", "down"])
@pytest.mark.parametrize("mode, routing", KINDS)
def test_the_next_model_of_the_list_answers(svc, client, paid_ok, state, mode, routing):
    if state == "full":
        paid_ok.add("plan")
    if state == "down":
        down(svc.pool)
    listed = [ORC, LOCAL] if state == "healthy" else [CLAUDE, ORC, LOCAL]
    svc.personas.upsert("Own", execution_mode=mode, routing=routing, model_allowlist=listed,
                        pinned_models=listed)
    r = ask(client, "Own")
    assert r.status_code == 200, r.text
    assert HITS == [("192.0.2.9", LOCAL)]


@pytest.mark.parametrize("mode, routing", KINDS)
def test_with_nothing_else_on_the_list_it_stops_and_says_why(svc, client, paid_ok, mode, routing):
    svc.personas.upsert("Only", execution_mode=mode, routing=routing, model_allowlist=[ORC],
                        pinned_models=[ORC])
    r = ask(client, "Only")
    assert r.status_code == 503 and HITS == []
    said = r.json()["error"]
    assert f"{ORC} at router is blocked: it is a Claude model" in said and "'paid connections may take over'" in said
    svc.use(paid_may_take_over=True)
    assert ask(client, "Only").status_code == 200 and HITS == [("openrouter.ai", ORC)]


@pytest.mark.parametrize("mode, routing", KINDS)
def test_another_makers_model_there_answers_as_before(svc, client, paid_ok, mode, routing):
    down(svc.pool)
    svc.personas.upsert("Gem", execution_mode=mode, routing=routing, model_allowlist=[ORG],
                        pinned_models=[ORG])
    assert ask(client, "Gem").status_code == 200 and HITS == [("openrouter.ai", ORG)]


def test_a_persona_without_a_list_says_why_too(svc, client, paid_ok):
    svc.pool.backends["router"].models = [ORC]
    for name in ("plan", "llm"):
        down(svc.pool, name)
    svc.personas.upsert("Free", execution_mode="direct", model_allowlist=[], pinned_models=[])
    r = ask(client, "Free")
    assert r.status_code == 503 and "is blocked: it is a Claude model" in r.json()["error"] and HITS == []


def test_a_persona_tied_to_that_connection(svc, client, paid_ok):
    svc.personas.upsert("Tied", execution_mode="direct", routing="strict", backend="router",
                        model_allowlist=[ORC, ORG], pinned_models=[ORC, ORG])
    assert ask(client, "Tied").status_code == 200 and HITS == [("openrouter.ai", ORG)]
    svc.personas.upsert("Tied", execution_mode="direct", routing="strict", backend="router",
                        model_allowlist=[ORC], pinned_models=[ORC])
    r = ask(client, "Tied")
    assert r.status_code == 503 and "is blocked" in r.json()["error"] and len(HITS) == 1
    from foundry_router.facade.ollama_api import _recovering_backends
    svc.pool.backends["router"].healthy = False              # nobody waits for one that stays out
    assert _recovering_backends(svc, svc.personas.get("Tied")) == []


def test_the_model_asked_for_by_its_own_name(svc, client, paid_ok):
    for path, body in (("/api/chat", {"messages": ASK, "stream": False}), ("/api/embed", {"input": "x"}),
                       ("/api/show", {}), ("/api/generate", {"prompt": "x", "stream": False}),
                       ("/v1/chat/completions", {"messages": ASK})):
        r = client.post(path, json={"model": ORC, **body})
        assert r.status_code == 503 and "is blocked: it is a Claude model" in r.text, (path, r.text)
    assert HITS == []
    assert client.post("/api/show", json={"model": "nobody-has-it"}).status_code == 404


async def test_judges_helpers_and_the_advisor_do_not_get_it_either(svc, paid_ok):
    from foundry_router.evalharness import EvalHarness
    from foundry_router.judgeproto import Pairwise
    text, why, _ = await benchjudge._ask_one(svc, ORC, ASK, 100)
    assert text is None and "is not reachable. " in why and "is blocked" in why
    score, why = await EvalHarness._judge(SimpleNamespace(svc=svc, db=svc.db), ORC, "q", "a")
    assert score is None and why.startswith("judge model unreachable. ") and "is blocked" in why
    verdict, why = await Pairwise._judge_once(SimpleNamespace(svc=svc, _ask=None), ORC, "q", "a", "b")
    assert verdict is None and "is blocked" in why
    told, why = await frontier_assist.call_frontier(
        svc, {"frontier_models": [ORC]}, {}, "c", "s", "u")
    assert told is None and "is blocked" in why
    ctx = SimpleNamespace(guard=RequestGuardState(), logger=None)
    model, skipped = await svc.agent._helper_model(
        ctx, {"role": "deep", "models": [ORC, LOCAL], "what": ""}, "main", {})
    assert model == LOCAL and "is blocked" in skipped[0]
    assert ORC not in {t.model_id for t in (await synced(svc))}
    with pytest.raises(AllBackendsFailed, match="is blocked"):
        await svc.agent._dispatch_worker(ORC, "judge this", max_tokens=10)
    assert HITS == []


async def synced(svc):
    await svc.tool_registry.sync(svc.pool)
    return [t for t in svc.tool_registry.tools.values() if t.kind == "model"]


async def test_a_health_check_asks_a_model_that_may_be_asked(svc):
    svc.health.svc = svc
    got = await svc.health.probe("router")
    assert got["ok"], got
    assert got["model"] == ORG and HITS == [("openrouter.ai", ORG)]
    svc.pool.backends["router"].models = [ORC]
    svc.health.probes.clear()
    got = await svc.health.probe("router")
    assert not got["ok"] and "is blocked" in got["detail"] and svc.health.probes == {} and len(HITS) == 1
    got = await svc.health.probe("router", ORC)              # asked for by its name: no fault of the server
    assert not got["ok"] and "is blocked" in got["detail"] and svc.health.probes == {} and len(HITS) == 1


async def test_the_routers_own_model(svc):
    def brain(**kw):
        b = BrainClient(AgentBrainConfig(**kw), None)
        b.held = svc._brain_held
        return b
    there = dict(provider="openrouter", endpoint="https://openrouter.ai/api/v1")
    for kw in ({**there, "model": ORC}, {**there, "model": ORC, "routing_mode": "brain"},
               dict(provider="meridian", endpoint="https://api.anthropic.com", model=CLAUDE),
               dict(provider="openrouter", endpoint="https://gateway.example.com/v1", model=CLAUDE)):
        assert "paid per use" in brain(**kw).skip_reason(aux=True), kw
        with pytest.raises(BrainUnreachable, match="paid per use"):
            await brain(**kw).chat(ASK, aux=True)
    for kw in ({**there, "model": ORG}, dict(provider="ollama", endpoint="http://192.0.2.9:1", model="claude-like"),
               dict(provider="meridian", endpoint=SUB.url, model=CLAUDE),
               # not in the list, in the own network: it can be another way to the subscription
               dict(provider="openrouter", endpoint="http://localhost:8317/v1", model=CLAUDE)):
        assert brain(**kw).skip_reason() is None, kw
    svc.use(paid_may_take_over=True)
    assert brain(**there, model=ORC).skip_reason() is None
    assert svc.brain.held == svc._brain_held
    svc.rebuild_brain()
    assert svc.brain.held == svc._brain_held


# ------------------------------------------------------------------ the page

def test_the_page_says_that_it_is_blocked_and_why(svc, client):
    svc.registry.upsert_auto(ORC, source="discovery")
    rows = {m["id"]: m for m in client.get("/admin/api/models").json()["models"]}
    assert not rows[ORC]["reachable"] and "is blocked: it is a Claude model" in rows[ORC]["blocked"]
    assert rows[ORG]["reachable"] and not rows[ORG].get("blocked") and rows[CLAUDE]["reachable"]
    st = {b["name"]: b for b in client.get("/admin/api/status").json()["backends"]}
    assert list(st["router"]["blocked"]) == [ORC]
    openrouter.store(svc.db, [{"id": m, "name": m, "pricing": {"prompt": "0.1", "completion": "0.1"}}
                              for m in (ORC, ORG)])
    was = {r["id"]: r["blocked"] for r in openrouter.catalog(svc)["models"]}
    assert "is a Claude model" in was[ORC] and was[ORG] == ""       # also before the connection exists
    svc.use(paid_may_take_over=True)
    assert not any(r["blocked"] for r in openrouter.catalog(svc)["models"])
    page = (Path(us.__file__).parent / "ui/static/index.html").read_text(encoding="utf-8")
    for part in ("beServing(st)", "beHeld(b)", "beHeldNote(st.backends)", "blocked: only at a connection paid per use", "Picked, but not served.",
                 "and for every Claude model"):
        assert part in page, part


def test_a_save_and_the_picked_list_tell_it(svc):
    from tests.test_caching_v406 import conf
    pool = types.SimpleNamespace(backends={})
    sub = SUB.model_copy(update={"models": [CLAUDE]})
    [note] = connections.notes(conf(sub), conf(sub, OR), pool)
    assert ORC in note and "stay out while you have plan" in note and ORG not in note
    [note] = connections.notes(conf(sub, OR), conf(sub, OR, paid_may_take_over=True), pool)
    assert "a persona that lists such a name uses it" in note
    status = svc.pool.backend_status()
    fake = SimpleNamespace(pool=SimpleNamespace(backend_status=lambda: status),
                           config_store=SimpleNamespace(config=conf(OR)))
    [b] = openrouter.backends(fake)
    assert b["serving"] == [ORG] and b["blocked"] == [ORC]
