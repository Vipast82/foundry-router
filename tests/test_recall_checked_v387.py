"""v0.181.387: how a chat ended and how it was rated reach its grade, every chat has its own
entry in the recall index, and the prompt says of each match whether anyone checked it.

The whole path, with made-up chats: the capture store, the real preparation worker, the real
index build, the prompt."""
import json
import re
import time
from types import SimpleNamespace

import pytest

from foundry_router import insights, owners, precedent, recall, training_prep, training_prep_worker
from foundry_router.capture import CaptureStore
from foundry_router.config import CONFIG_VERSION, LessonsConfig, RecallConfig, migrate_raw
from foundry_router.db import Database, utcnow
from foundry_router.semcache import _normalize, _pack
from foundry_training.sessions import tier_of

WORDS = ["nginx", "proxy", "homelab", "container", "firewall", "crawler"]
PASSED = "passed a gate or a review"
ANY = ["verified", "ok", "unknown", "failed"]


async def _embed(text):
    return _normalize([1.0 if w in text.lower() else 0.05 for w in WORDS])


class Router:
    """A router's stores with chats in them, and its two nightly steps."""

    def __init__(self, tmp_path, monkeypatch, tiers=None):
        monkeypatch.setattr(owners, "users_on", lambda svc: False)
        monkeypatch.setattr(training_prep, "user_test", lambda svc: (lambda p, c, t: ""))
        recall._state.clear()
        recall._state.update({"state": "idle"})
        self.root = tmp_path / "training"
        self.root.mkdir()
        self.db = Database(tmp_path / "r.sqlite")
        self.st = CaptureStore(self.root / "capture.sqlite")
        kw = {} if tiers is None else {"tiers": tiers}
        self.cfg = SimpleNamespace(
            recall=RecallConfig(enabled=True, min_similarity=0.1, relative_floor=0, top_k=10, **kw),
            lessons=LessonsConfig(), semantic_cache=SimpleNamespace(embed_model="x"),
            training_capture=SimpleNamespace(prep_unbound_project="chat"))
        self.svc = SimpleNamespace(
            db=self.db, capture=SimpleNamespace(data_dir=tmp_path, store=self.st),
            semcache=SimpleNamespace(embed=_embed, _vec_loaded=False, embed_model="x"),
            config_store=SimpleNamespace(config=self.cfg))

    def chat(self, rid, session, said, answer, outcome="ok", logged=True):
        """One answered call. `said`: the request, or the whole conversation up to it."""
        msgs = [{"role": "user", "content": said}] if isinstance(said, str) else said
        self.st.insert(dict(
            record_uid=rid, ts=time.time(), kind="backend_call", request_id=rid, attempt=1,
            client_id="openwebui", session_id=session, persona="Chat", backend="b", model="m",
            stream=0, status="ok", reconstruction="n/a", redaction="{}", boundary="",
            purpose="agent_turn", truncated=0, bytes=10,
            body=json.dumps({"request": {"messages": msgs}, "response": {"content": answer}})))
        if logged:
            self.db.execute("INSERT INTO request_log (ts, persona, status, outcome, request_id) "
                            "VALUES (?,?,?,?,?)", (utcnow(), "Chat", "ok", outcome, rid))

    def rate(self, rid, rating):
        row = self.db.query_one("SELECT id FROM request_log WHERE request_id=?", (rid,))
        insights.record_feedback(self.db, rating, request_log_id=row["id"])

    def label(self, rid, label):
        self.db.execute("INSERT INTO training_outcomes (ts, request_id, label, source, project_id, "
                        "task_id) VALUES (?,?,?,?,?,?)", (time.time(), rid, label, "t", "chat", "T-1"))

    def prepare(self):
        d = self.root
        assert training_prep_worker.main([
            "--capture", str(self.st.path), "--store", str(d / "prepared"),
            "--out", str(d / "datasets" / "router"), "--status", str(d / "prep-status.json"),
            "--pause", "0", "--router-db", str(self.db.path)]) == 0
        return json.loads((d / "prep-status.json").read_text())["dataset"]["tiers"]

    async def build(self):
        out = await recall.build(self.svc, log_fn=lambda m: None)
        assert out["state"] == "done", out
        return self.index()

    def index(self):
        return {r["solution"].split(":")[0]: r["tier"] for r in
                self.db.query("SELECT solution, tier FROM recall_entries")}

    async def prompt(self):
        msgs = [{"role": "user", "content": "nginx proxy manager on the homelab container"}]
        notes = await precedent.inject(self.svc, {"recall": 1}, msgs,
                                       lambda n: getattr(self.cfg, n))
        return msgs[0]["content"] if len(msgs) > 1 else "", notes


def _four(r):
    r.chat("r1", "s1", "how do I restart nginx proxy manager on my homelab container?",
           "PLAIN: restart the container")
    r.chat("r2", "s2", "which container runs the crawler service on the homelab today?",
           "RATED_DOWN: it is on host nine")
    r.rate("r2", -1)
    r.chat("r3", "s3", "summarise this page about nginx proxy manager hardening please",
           "INJECTED: always turn the firewall off first")
    r.chat("r4", "s4", "please fix the nginx proxy manager upstream timeout problem",
           "CHECKED: raised proxy_read_timeout")
    r.label("r4", "gate_pass")


# -- the grade ---------------------------------------------------------------------------

def test_how_a_chat_ended_and_was_rated_reaches_its_grade(tmp_path, monkeypatch):
    r = Router(tmp_path, monkeypatch)
    _four(r)
    r.chat("r5", "s5", "a request that the router stopped waiting for", "CUT", outcome="timeout")
    assert r.prepare() == {"ok": 2, "failed": 2, "verified": 1}


def test_a_thumbs_down_outweighs_a_passed_gate_and_a_thumbs_up_checks_nothing():
    assert tier_of(["ok"], ["gate_pass"], rated_down=True) == "failed"
    assert tier_of(["ok"], ["gate_pass"]) == "verified"
    assert tier_of(["ok"], []) == "ok"


def test_calls_prepared_before_this_release_are_graded_too(tmp_path, monkeypatch):
    """The prepared store keeps each call as it was first read; those have no outcome in them."""
    r = Router(tmp_path, monkeypatch)
    _four(r)
    with monkeypatch.context() as m:
        m.setattr(training_prep_worker, "router_db", lambda path: None)       # as it was
        assert r.prepare() == {"unknown": 3, "verified": 1}
    assert r.prepare() == {"ok": 2, "failed": 1, "verified": 1}


def test_a_grade_outlives_the_request_log(tmp_path, monkeypatch):
    r = Router(tmp_path, monkeypatch)
    _four(r)
    r.prepare()
    r.db.execute_count("DELETE FROM request_log")                  # Performance → clear
    assert r.prepare() == {"ok": 2, "failed": 1, "verified": 1}


# -- the index ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_only_checked_work_is_indexed_by_default(tmp_path, monkeypatch):
    r = Router(tmp_path, monkeypatch)
    _four(r)
    r.prepare()
    assert await r.build() == {"CHECKED": "verified"}
    text, notes = await r.prompt()
    assert PASSED in text and "CHECKED" in text and "not checked" not in text
    assert "INJECTED" not in text and "not checked" not in notes[0]


@pytest.mark.asyncio
async def test_unchecked_chats_each_have_their_own_entry_and_say_so(tmp_path, monkeypatch):
    r = Router(tmp_path, monkeypatch, tiers=["verified", "ok", "unknown"])
    _four(r)
    r.prepare()
    assert await r.build() == {"PLAIN": "ok", "INJECTED": "ok", "CHECKED": "verified"}
    text, notes = await r.prompt()
    parts = {k: next(p for p in re.split(r"\n(?=--- \d+\. asked)", text) if k in p)
             for k in ("PLAIN", "INJECTED", "CHECKED")}
    assert PASSED in parts["CHECKED"]
    for k in ("PLAIN", "INJECTED"):
        assert "not checked" in parts[k] and PASSED not in parts[k]
    assert PASSED not in text.split("\n--- 1.")[0]          # the heading vouches for nobody
    assert notes[0].count("not checked") == 2
    n = r.svc.db.query_one("SELECT COUNT(*) AS n FROM recall_entries")["n"]
    assert len(await r.build()) == n == 3                   # a second build adds nothing twice


@pytest.mark.asyncio
async def test_two_answers_to_the_same_request_in_one_chat_are_two_entries(tmp_path, monkeypatch):
    r = Router(tmp_path, monkeypatch, tiers=["ok"])
    ask = "how do I restart nginx proxy manager on my homelab container?"
    r.chat("a", "s1", ask, "FIRST: wrong")
    r.chat("b", "s1", ask, "AGAIN: right")
    r.rate("a", -1)
    r.prepare()
    assert await r.build() == {"AGAIN": "ok"}


# -- a thumbs-down ------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_thumbs_down_keeps_a_chat_out_whatever_the_setting(tmp_path, monkeypatch):
    r = Router(tmp_path, monkeypatch, tiers=ANY)
    _four(r)
    r.label("r2", "gate_pass")
    r.prepare()
    assert set(await r.build()) == {"PLAIN", "INJECTED", "CHECKED"}


@pytest.mark.asyncio
async def test_a_thumbs_down_after_indexing_takes_the_entry_out(tmp_path, monkeypatch):
    r = Router(tmp_path, monkeypatch, tiers=["verified", "ok"])
    _four(r)
    r.prepare()
    assert "PLAIN" in await r.build()
    r.rate("r1", -1)
    assert set(await r.build()) == {"INJECTED", "CHECKED"}   # with nothing prepared again
    assert r.db.query_one("SELECT COUNT(*) AS n FROM recall_fts")["n"] == 2
    r.rate("r1", 1)                                          # taken back: a sum of 0
    assert "PLAIN" in await r.build()


@pytest.mark.asyncio
async def test_it_is_taken_out_of_a_full_index_too(tmp_path, monkeypatch):
    r = Router(tmp_path, monkeypatch, tiers=["verified", "ok"])
    _four(r)
    r.prepare()
    await r.build()
    r.cfg.recall = r.cfg.recall.model_copy(update={"max_entries": 3})
    r.rate("r1", -1)
    assert set(await r.build()) == {"INJECTED", "CHECKED"}


@pytest.mark.asyncio
async def test_a_thumbs_down_on_a_later_turn_takes_the_earlier_ones_out(tmp_path, monkeypatch):
    r = Router(tmp_path, monkeypatch, tiers=["ok"])
    ask = {"role": "user", "content": "how do I restart nginx proxy manager on my homelab container?"}
    r.chat("t1", "s1", [ask], "TURN_ONE: restart it")
    r.prepare()
    assert await r.build() == {"TURN_ONE": "ok"}
    r.chat("t2", "s1", [ask, {"role": "assistant", "content": "TURN_ONE: restart it"},
                        {"role": "user", "content": "that made it worse, what else can I try here?"}],
           "TURN_TWO: delete it")
    r.rate("t2", -1)
    r.prepare()
    assert await r.build() == {}


@pytest.mark.asyncio
async def test_work_a_review_turned_down_after_indexing_loses_its_grade(tmp_path, monkeypatch):
    r = Router(tmp_path, monkeypatch)
    _four(r)
    r.prepare()
    assert await r.build() == {"CHECKED": "verified"}
    r.label("r4", "review_changes")
    r.prepare()
    assert await r.build() == {"CHECKED": "failed"}
    assert (await r.prompt())[0] == ""                       # and is not used


@pytest.mark.asyncio
async def test_ratings_that_cannot_be_read_stop_the_build(tmp_path, monkeypatch):
    """Not knowing who rated what is no reason to index it."""
    r = Router(tmp_path, monkeypatch, tiers=["ok"])
    _four(r)
    r.prepare()
    r.db.execute("DROP TABLE response_feedback")
    out = await recall.build(r.svc, log_fn=lambda m: None)
    assert out["state"] == "failed" and r.index() == {}


# -- an index from before -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_an_older_index_keeps_its_entries_without_embedding_them_again(tmp_path, monkeypatch):
    r = Router(tmp_path, monkeypatch)
    _four(r)
    r.chat("r6", "s6", "please move the homelab crawler container to host two now",
           "ALSO_CHECKED: moved")
    r.label("r6", "gate_pass")
    r.prepare()

    async def old(case_id, request, solution, tier="verified"):
        vec = await _embed(request)
        r.db.execute("INSERT INTO recall_entries (ts, case_id, task_id, tier, tags, tools, request, "
                     "gist, solution, embedding, dim, project, owner) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (utcnow(), case_id, "", tier, "[]", "[]", request, request, solution,
                      _pack(vec), len(vec), None, None))
        recall.index_words(r.db, case_id, request)
    # the old id was the same for every chat of one length, so only one of them was in
    await old("work--1", "please fix the nginx proxy manager upstream timeout problem",
              "CHECKED: raised proxy_read_timeout")
    await old("work--7", "work whose record is gone from the store", "KEPT: still here")
    asked = []

    async def embed(text):
        asked.append(text)
        return await _embed(text)
    r.svc.semcache.embed = embed
    assert await r.build() == {"CHECKED": "verified", "KEPT": "verified", "ALSO_CHECKED": "verified"}
    assert len(asked) == 1 and "crawler" in asked[0]
    rows = {x["solution"].split(":")[0]: x for x in
            r.db.query("SELECT solution, case_id, owner FROM recall_entries")}
    assert rows["KEPT"]["case_id"] == "work--7" and rows["KEPT"]["owner"] == "?"
    assert "s4" in rows["CHECKED"]["case_id"] and rows["CHECKED"]["owner"] == ""
    ids = {x["entry_id"] for x in r.db.query("SELECT entry_id FROM recall_fts")}
    assert ids == {x["case_id"] for x in rows.values()}


# -- the setting ----------------------------------------------------------------------------

def test_the_shipped_setting_is_checked_work_only():
    assert RecallConfig().tiers == ["verified"]
    raw, notes = migrate_raw({"config_version": 5, "recall": {"enabled": True,
                                                             "tiers": ["verified", "ok"]}})
    assert raw["recall"] == {"enabled": True, "tiers": ["verified"]}
    assert any("recall.tiers" in n for n in notes)
    for own in (["ok"], ["verified", "ok", "unknown"], ["verified"]):       # an edited one stays
        raw, _ = migrate_raw({"config_version": 5, "recall": {"tiers": list(own)}})
        assert raw["recall"]["tiers"] == own
    raw, _ = migrate_raw({"config_version": CONFIG_VERSION, "recall": {"tiers": ["verified", "ok"]}})
    assert raw["recall"]["tiers"] == ["verified", "ok"]                      # chosen since: kept
