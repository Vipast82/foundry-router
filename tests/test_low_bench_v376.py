"""Benchmark scoring and comparing, the judge's check, feedback, advice, backups and the training
data: what each of them says or keeps when something is missing, odd or in the way."""
import asyncio
import gzip
import io
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_router import backup, bench, benchruler, budget_caps, judgeproto, perf_advisor, pricing
from foundry_router import training_mirror, training_prep, training_prep_worker
from foundry_router.db import Database, utcnow
from foundry_router.insights import record_feedback
from foundry_router.pool.protocols import ChatResult
from foundry_training import auto, sessions
from foundry_training.schema import Event
from foundry_training.store import StoreError, TrainingStore

PW = "correct horse battery"


# -- comparing two runs ---------------------------------------------------------------

def _run_row(db, rid, scores):
    db.execute("INSERT INTO bench_runs (id, ts, suite, model, cases, scored, status, score) "
               "VALUES (?, datetime('now'), 's', 'm', ?, ?, 'done', 100)",
               (rid, len(scores), len(scores)))
    for cid, s in scores.items():
        db.execute("INSERT INTO bench_results (run_id, case_id, score) VALUES (?,?,?)", (rid, cid, s))


def test_a_case_without_a_score_is_no_change_between_two_runs(tmp_path):
    db = Database(tmp_path / "f.sqlite")
    _run_row(db, 1, {"a": 100.0, "b": 100.0, "c": 40.0, "d": None})
    _run_row(db, 2, {"a": 100.0, "b": None, "c": 60.0, "d": None})
    c = bench.compare(db, 1, 2)
    assert (c["worse"], c["better"], c["shared"], c["unscored"]) == (0, 1, 2, 2)
    assert {r["case_id"]: r["change"] for r in c["cases"]} == {"a": 0.0, "c": 20.0}
    # a score of 0 is a score
    _run_row(db, 3, {"a": 0.0})
    c = bench.compare(db, 1, 3)
    assert c["worse"] == 1 and c["cases"][0]["change"] == -100.0 and c["unscored"] == 0


class _Pool:
    async def chat(self, model, messages, tools=None, max_tokens=4096, **kw):
        return ChatResult(content="A sensible answer about the spin script.")

    def backend_info(self, model):
        return {"name": "b", "type": "openai-compatible"}


def _bench_svc(tmp_path):
    from foundry_router.config import CodeChecksConfig
    folder = tmp_path / "bench"
    folder.mkdir()
    with open(folder / "s.jsonl", "w", encoding="utf-8", newline="\n") as f:
        for i in range(3):
            f.write(json.dumps({"id": f"C{i}", "task_id": f"C{i}", "tags": [],
                                "messages": [{"role": "user", "content": "fix the spin script"}],
                                "reference": {"content": "done"}}) + "\n")
    return SimpleNamespace(
        db=Database(tmp_path / "main.sqlite"), pool=_Pool(),
        config_store=SimpleNamespace(config=SimpleNamespace(code_checks=CodeChecksConfig())),
        capture=SimpleNamespace(data_dir=tmp_path))


def test_a_run_that_breaks_while_scoring_can_be_resumed(tmp_path, monkeypatch):
    svc = _bench_svc(tmp_path)
    real, seen = bench.score_one, []

    async def breaks(svc_, case, got):
        seen.append(case["id"])
        if len(seen) == 2:
            raise RuntimeError("the checker fell over")
        return await real(svc_, case, got)
    monkeypatch.setattr(bench, "score_one", breaks)
    with pytest.raises(RuntimeError):
        asyncio.run(bench._run(svc, "s", "m", "", 0))
    row = bench.runs(svc.db)[0]
    assert row["status"] == "interrupted"
    assert "after case 1 of 3" in row["note"] and "the checker fell over" in row["note"]
    got, why = bench.resumable(svc, row["id"])
    assert got is not None and why == ""
    out = asyncio.run(bench._run(svc, "s", "m", "", 0, resume=row["id"]))
    assert out["status"] == "done" and seen == ["C0", "C1", "C1", "C2"]
    assert bench.runs(svc.db)[0]["status"] == "done"


# -- reading an answer ----------------------------------------------------------------

@pytest.mark.parametrize("want,answer,score", [
    # a bare value with more to it is another value
    ("'ab'", "ab ab cd", 0.0),
    ("'a2 b4 c6'", "a2 b4 c6 d8", 0.0),
    ("'a2 b4 c6'", "d8 a2 b4 c6", 0.0),
    # the right one, alone or in a sentence, as before
    ("'ab'", "ab", 1.0), ("'ab'", "ab.", 1.0), ("'ab'", "`ab`", 1.0), ("'ab'", "'ab'", 1.0),
    ("'ab'", "The result is ab", 1.0), ("'ab'", "It is ab, since the loop ends", 1.0),
    ("'ab'", "result = ab", 1.0), ("'ab'", "So ab", 1.0),
    ("'a2 b4 c6'", "a2 b4 c6", 1.0), ("'a2 b4 c6'", "The value is a2 b4 c6.", 1.0),
    ("'o2/g2'", "o2/g2", 1.0), ("'o2/g2'", "It returns o2/g2", 1.0),
    # a thousands comma is a way to write a number, not another number
    ("1234", "1,234", 1.0), ("1234", "The value is 1,234.", 1.0), ("1001566", "`1,001,566`", 1.0),
    ("-1234", "-1,234", 1.0), ("1234.5", "1,234.5", 1.0),
    ("1234", "1,235", 0.0), ("1234", "12,34", 0.0), ("1234", "(1, 234)", 0.0),
    ("1234", "1234", 1.0), ("1", "1,000", 0.0), ("(1, 234)", "(1, 234)", 1.0),
    ("(1, 234)", "1,234", 1.0), ("True", "1", 0.0),
    ("7", "**7**", 1.0), ("7", "The value is **7**.", 1.0), ("7", "**8**", 0.0),
    ("'ab'", "x -> ab", 1.0), ("'ab'", "f(1) \u2192 ab", 1.0), ("'ab'", "1. ab", 1.0),
    ("'ab'", "2) ab", 1.0), ("'ab'", "ab (2 a b)", 1.0), ("'ab'", "12 ab", 0.0), ("'ab'", "ab cd", 0.0),
])
def test_a_value_is_read_as_the_value_it_is(want, answer, score):
    assert bench.value_score(answer, want) == score, (want, answer)


@pytest.mark.parametrize("answer,score", [
    ("KeyError or IndexError or TypeError", 0.0), ("IndexError or KeyError", 0.0),
    ("`KeyError` / `IndexError`", 0.0), ("KeyError, IndexError", 0.0),
    ("KeyError, or a TypeError", 0.0),
    ("KeyError", 1.0), ("`KeyError`", 1.0), ("KeyError.", 1.0), ("KeyError: 'b'", 1.0),
    ("It raises a KeyError because 'b' is missing", 1.0),
    ("KeyError, not IndexError", 1.0), ("KeyError (a subclass of LookupError)", 1.0),
    ("KeyError or, in words, a missing key", 1.0), ("IndexError", 0.0),
    ("KeyError, a LookupError", 1.0), ("Is it KeyError or IndexError?\n\n**KeyError**", 1.0),
    ("KeyError or IndexError?\nIndexError", 0.0), ("First: KeyError\nKeyError or IndexError", 0.0),
])
def test_a_list_of_exceptions_names_none(answer, score):
    assert bench.exact_score(answer, ["KeyError"]) == score, answer


def test_only_exceptions_are_read_that_way():
    assert bench.exact_score("482910 or something", ["482910"]) == 1.0
    assert bench.exact_score("read_file / write_file", ["read_file"]) == 1.0
    assert bench.exact_score("KeyError or IndexError", ["KeyError", "IndexError"]) == 1.0


@pytest.mark.parametrize("task", ["multikey", "multivalue", "multiquery", "common", "frequent"])
def test_repeating_the_long_text_finds_nothing_in_it(task):
    c = benchruler.make(task, 4000, 0)
    want = c["want"]
    assert benchruler.ruler_score(c["prompt"], c)["score"] == 0.0
    # right answers: bare, in a sentence, in a list
    for right in (", ".join(want), "The answer is " + " and ".join(want) + ".",
                  "\n".join(f"- {w}" for w in want)):
        assert benchruler.ruler_score(right, c)["score"] == 100.0, right
    # what was looked at on the way does not count against the answer that closes it
    worked = f"From the text:\n{c['prompt'][-6000:]}\n\nSo: {', '.join(want)}\n\nThat is all."
    assert benchruler.ruler_score(c["prompt"] + "\n\n" + worked, c)["score"] == 100.0
    # one wrong number or word beside the right ones is no list
    other = "7000001" if want[0].isdigit() else "zozozo"
    assert benchruler.ruler_score(", ".join(want + [other]), c)["score"] == 100.0
    # a tally before it, or a closing word that names another one, neither
    seen = benchruler._named(c["prompt"], want) - {w.lower() for w in want}
    tally = "I counted: " + ", ".join(sorted(seen)[:6])
    closing = f"(I also saw {sorted(seen)[0] if seen else other}.)"
    assert benchruler.ruler_score(f"{tally}\n\nAnswer: {', '.join(want)}\n\n{closing}", c)["score"] == 100.0
    half = want[: max(1, len(want) // 2)]
    assert benchruler.ruler_score(" ".join(half), c)["score"] == \
        round(100 * len(half) / len(want), 1)


# -- the judge ------------------------------------------------------------------------

def test_ordinary_words_reach_the_judge_whole():
    text = ("The philosophy of a foundry: 64 kilobytes, a stratagem, an opuscule, a haiku, two "
            "sonnets and phi = 1.618 in kilograms.")
    assert judgeproto.blind(text, ["Foundry-Chat", "alpha-7b"]) == text


@pytest.mark.parametrize("text", [
    "I am Claude Opus.", "I am claude opus", "I am Claude, a Sonnet model", "Phi-4 here", "phi4 says",
    "phi-3.5-mini", "Foundry says", "foundry-chat", "FoundryRouter", "KiloCode", "kilo_local",
    "strata-iq3", "Opus 4.8", "opus-4", "claude-opus-4-8", "Qwen3.6-27B", "OPUS", "As Haiku, I",
    "claude 3.5 sonnet", "sonnet 5.5 here", "opus 4.8", "phi 4 mini says", "kilo code", "foundry router",
    "GPT 5.2 mini", "I am opus 4.",
])
def test_a_signature_never_reaches_the_judge(text):
    out = judgeproto.blind(text, []).lower()
    for name in ("claude", "opus", "sonnet", "haiku", "phi", "foundry", "kilo", "strata", "qwen"):
        assert name not in out, (text, out)
    assert not any(x in out for x in ("5.5", "4.8", "3.5", "5.2", "mini")), out


def test_the_names_of_the_run_are_words_of_their_own():
    out = judgeproto.blind("Cody-7B wrote this; cody7b too. Melancody is a tune.", ["cody-7b"])
    assert out == "the author wrote this; the author too. Melancody is a tune."
    assert judgeproto.blind("the author's melancody", ["cody"]) == "the author's melancody"


def test_a_judge_that_flips_does_not_read_as_right_every_time(monkeypatch):
    rows = [{"task_id": f"T{i}", "kind": k, "task": f"q{i}", "right": f"yes{i}", "wrong": f"no{i}"}
            for i, k in enumerate(["other"] * 10 + ["near"] * 10)]
    monkeypatch.setattr(judgeproto, "calibration_pairs", lambda *a, **k: rows)

    def judge(steady):
        async def ask(model, body):
            a = body.split("ANSWER A:")[1].split("ANSWER B:")[0].strip()
            n = int("".join(ch for ch in a if ch.isdigit()))
            if n % 10 in steady:
                return '{"winner": "%s"}' % ("A" if a.startswith("yes") else "B")
            return '{"winner": "A"}'                     # whatever it reads first
        return ask
    out = asyncio.run(judgeproto.calibrate(None, "judge-x", ask=judge({0})))
    near = out["by_kind"]["near"]
    assert (near["agreed"], near["decided"], near["flips"], near["rate"]) == (1, 1, 9, 0.1)
    assert out["verdict"].startswith("NOT usable") and "100%" not in out["verdict"]
    assert "1 of 10 decided or flipped" in out["verdict"]
    # one that reads the answers is as usable as before
    out = asyncio.run(judgeproto.calibrate(None, "judge-x", ask=judge(set(range(10)))))
    assert out["by_kind"]["near"]["rate"] == 1.0 and out["verdict"].startswith("usable")
    assert "10 of 10 decided" in out["verdict"]
    # and one that decided nothing still has no rate
    out = asyncio.run(judgeproto.calibrate(None, "judge-x", ask=judge(set())))
    assert out["by_kind"]["other"]["rate"] is None and "cannot be calibrated" in out["verdict"]


# -- feedback -------------------------------------------------------------------------

def _logged(db, rid, client_id, addr="", summary="what is a monad", persona="Foundry-Chat"):
    db.execute("INSERT INTO request_log (ts, persona, client_model, mode, summary, models_used, "
               "status, request_id, client_id, client_addr) VALUES (?,?,?,?,?,'[]','ok',?,?,?)",
               (utcnow(), persona, persona, "agent", summary, rid, client_id, addr))
    return db.query_one("SELECT MAX(id) AS id FROM request_log")["id"]


def test_a_client_rates_its_own_requests_only(tmp_path):
    db = Database(tmp_path / "f.sqlite")
    mine = _logged(db, "r-mine", "anna")
    theirs = _logged(db, "r-theirs", "ben")
    anna = {"client_id": "anna"}
    for how in ({"persona": "Foundry-Chat"}, {"message": "what is a monad"},
                {"message": "what is a monad", "persona": "Foundry-Chat"}, {"request_id": "r-mine"}):
        assert record_feedback(db, 1, caller=anna, **how)["request_log_id"] == mine, how
    for how in ({"request_id": "r-theirs", "persona": "Foundry-Chat"}, {"request_log_id": theirs},
                {"request_id": "r-unknown", "message": "what is a monad"}):
        out = record_feedback(db, -1, caller=anna, **how)
        assert out["request_log_id"] is None, how                  # kept, on no request
    assert not db.query("SELECT 1 FROM response_feedback WHERE request_log_id=?", (theirs,))
    # without a key the address is the caller
    here = _logged(db, "r-here", "anonymous", "10.0.0.5")
    _logged(db, "r-there", "anonymous", "10.0.0.9")
    who = {"client_id": "anonymous", "client_addr": "10.0.0.5"}
    assert record_feedback(db, 1, caller=who, persona="Foundry-Chat")["request_log_id"] == here
    # an address that only a header names proves nothing; the request's own id does
    said = {**who, "peer": "10.0.0.77"}
    for how in ({"persona": "Foundry-Chat"}, {"message": "what is a monad"}, {"request_log_id": here}):
        assert record_feedback(db, 1, caller=said, **how)["request_log_id"] is None, how
    assert record_feedback(db, 1, caller=said, request_id="r-here")["request_log_id"] == here
    assert record_feedback(db, 1, caller={**who, "peer": "10.0.0.5"}, message="what is a monad")["request_log_id"] == here
    # the router's own page names a row by its id, whoever made it
    assert record_feedback(db, 1, request_log_id=theirs, source="gui")["request_log_id"] == theirs


def test_the_feedback_route_knows_its_caller(client, app):
    from foundry_router.config import ClientConfig
    svc = app.state.services
    svc.config_store.config.clients += [
        ClientConfig(name="anna", key="anna-key-123456", scopes=["inference"]),
        ClientConfig(name="ben", key="ben-key-1234567", scopes=["inference"])]
    mine = _logged(svc.db, "r-1", "anna")
    _logged(svc.db, "r-2", "ben")

    def rate(key, **body):
        r = client.post("/v1/feedback", json={"rating": "up", **body},
                        headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 200, r.text
        return r.json()
    out = rate("anna-key-123456", persona="Foundry-Chat")
    assert out["ok"] is True and out["request_log_id"] == mine and out["rating"] == 1
    assert rate("anna-key-123456", request_id="r-1")["request_log_id"] == mine
    assert rate("anna-key-123456", request_id="r-2")["request_log_id"] is None


# -- advice, costs, cutoffs -----------------------------------------------------------

def _slow(**kw):
    return dict({"timing_src": "server", "ttft_ms": 30000, "prefill_ms": 1000, "wall_ms": 40000,
                 "tcp_retrans": 5, "tcp_rwnd_ms": 0}, **kw)


def test_packet_loss_is_reported_without_the_doubling_steps():
    # waits spread out, so nothing lands on the steps of TCP's timer
    rows = [_slow(ttft_ms=11000 + i * 1370) for i in range(12)]
    assert perf_advisor.backoff_ladder([r["ttft_ms"] - r["prefill_ms"] for r in rows]) is None
    f = next(x for x in perf_advisor._model_rules("m", "b", rows, None, "llamacpp")
             if x["id"] == "network_retransmit")
    assert "100% of the slow ones had packets resent" in json.dumps(f)
    # with the steps, the sentence about them stays
    rows = [_slow(ttft_ms=1000 + 205 * 2 ** 7) for _ in range(12)]
    f = next(x for x in perf_advisor._model_rules("m", "b", rows, None, "llamacpp")
             if x["id"] == "network_retransmit")
    assert "each step double the last" in json.dumps(f)


def _sample(db, model, backend, ended, wall_ms):
    db.execute("INSERT INTO perf_samples (ts, model, backend, prompt_tokens, completion_tokens, "
               "wall_ms) VALUES (?,?,?,10,10,?)", (ended, model, backend, wall_ms))


def test_power_is_counted_for_local_calls_and_once_while_they_overlap(tmp_path):
    import datetime as dt
    db = Database(tmp_path / "f.sqlite")
    t0 = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=5)

    def at(h):
        return (t0 + dt.timedelta(hours=h)).isoformat()
    hour = 3_600_000
    _sample(db, "qwen", "strata", at(1), hour)                   # 0:00-1:00
    _sample(db, "gemma", "llama", at(1.5), hour)                 # 0:30-1:30, half of it beside qwen
    _sample(db, "qwen", "strata", at(1.25), hour // 4)           # inside that
    _sample(db, "old-local", "strata", at(4), hour // 2)         # no longer served, a local backend
    _sample(db, "claude", "meridian", at(3), hour)               # somebody else's power
    _sample(db, "gone-api", "openrouter", at(3), hour)           # not known to be local
    kinds = {"qwen": "ollama", "gemma": "openai-compatible-local", "claude": "anthropic-compatible"}
    r = pricing.compute_costs(db, hours=72, watts=1000, kwh_rate=1.0,
                              backend_type=lambda m: kinds.get(m, ""))
    assert r["local"]["active_hours"] == 2.0 and r["local"]["cost"] == pytest.approx(2.0, abs=1e-3)
    assert r["tokens"]["calls"] == 6                             # the tokens are everyone's
    # a local backend that is down, or serves another model now, still used this machine's power
    down = pricing.compute_costs(db, hours=72, watts=1000, kwh_rate=1.0, backend_type=lambda m: "",
                                 backends={"strata": "ollama", "llama": "openai-compatible-local",
                                           "meridian": "anthropic-compatible"})
    assert down["local"]["active_hours"] == 2.0
    assert {x["model"] for x in down["by_model"] if x["kind"] == "local"} == {"qwen", "gemma", "old-local"}
    only = pricing.compute_costs(db, hours=72, model="claude", backend_type=lambda m: kinds.get(m, ""))
    assert only["local"]["cost"] == 0


def test_a_budget_mode_that_cannot_be_read_is_said(app):
    svc = app.state.services
    before = {b.name: b.usage_limit_pct for b in svc.config_store.config.backend_pool.internal.backends}

    class Store:
        def projects(self):
            return [{"project": "game", "deployed_rev": 1}, {"project": "other", "deployed_rev": 1}]

        def deployed(self, p):
            if p == "game":
                raise ValueError("a damaged document")
            return {"doc": {"settings": {"automation": {"budget_mode": "save_claude"}}}}
    real, svc.automation = svc.automation, Store()
    try:
        notes = asyncio.run(budget_caps.apply(svc, {"settings": {"backends": {}}}))
        assert budget_caps.caps(Store())["by"] == {"other": "save_claude"}     # the rest still count
        assert any("game" in n and "a damaged document" in n for n in notes)

        class Broken(Store):
            def projects(self):
                raise sqlite3.OperationalError("disk I/O error")
        svc.automation = Broken()
        assert any("disk I/O error" in n for n in asyncio.run(budget_caps.apply(svc, {})))
    finally:
        svc.automation = real
    said = [r["message"] for r in svc.db.query(
        "SELECT message FROM event_log WHERE source='budget' AND level='warning'")]
    assert len(said) == 2 and "game" in said[0] and "disk I/O error" in said[1]
    assert before == {b.name: b.usage_limit_pct
                      for b in svc.config_store.config.backend_pool.internal.backends}


# -- backups --------------------------------------------------------------------------

def test_a_backup_nobody_fetched_does_not_stay(app, client):
    svc = app.state.services
    data = Path(svc.db.path).parent
    own = data / "backups" / "manual.fbak"                       # made by a person, never touched
    own.parent.mkdir(exist_ok=True)
    own.write_bytes(b"x")
    os.utime(own, (1, 1))
    a = client.post("/admin/api/backup", json={"passphrase": PW}).json()
    path = backup.download_dir(data) / a["name"]
    os.utime(path, (1, 1))
    client.get("/admin/api/backup")
    assert path.exists()                                         # its link still works
    token = a["download"].rsplit("/", 1)[1]
    backup._downloads[token] = (path, time.time() - 1)           # ten minutes later
    client.get("/admin/api/backup")
    assert not path.exists() and client.get(a["download"]).status_code == 404

    # the links are gone after a restart; the next start clears what they pointed at
    b = client.post("/admin/api/backup", json={"passphrase": PW}).json()
    path = backup.download_dir(data) / b["name"]
    backup._downloads.clear()
    os.utime(path, (time.time() - 5, time.time() - 5))
    client.get("/admin/api/backup")
    assert path.exists()                                         # too new: it may be on its way
    making = path.with_name("being-made.fbak")
    making.write_bytes(b"y")
    os.utime(making, (1, 1))
    backup._making.add(making)
    try:
        assert backup.apply_pending(data, Path(svc.config_store.path).parent) is None
        assert not path.exists() and making.exists() and own.exists()
    finally:
        backup._making.discard(making)


def _data(tmp_path):
    data, config = tmp_path / "data", tmp_path / "config"
    (data / "media").mkdir(parents=True)
    config.mkdir()
    c = sqlite3.connect(data / "foundry.sqlite")
    c.execute("CREATE TABLE t (x)")
    c.commit()
    c.close()
    (config / "config.yaml").write_text("a: 1\n", encoding="utf-8")
    return data, config


def test_files_that_change_during_a_backup_do_not_spoil_it(tmp_path, monkeypatch):
    data, config = _data(tmp_path)
    big = bytes(range(256)) * 4096                               # 1 MiB
    for n in ("deleted", "grows", "shrinks", "steady"):
        (data / "media" / f"{n}.bin").write_bytes(big)
    real_collect, real_read = backup._collect, backup._Hashing.readinto

    def collect(d, include):
        out = real_collect(d, include)
        (data / "media" / "deleted.bin").unlink()
        return out

    def readinto(self, b):
        name = Path(getattr(self.f, "name", "")).name
        if self.got == 0 and name == "grows.bin":
            with open(self.f.name, "ab") as f:
                f.write(b"more" * 5000)
        if 0 < self.got < 300_000 and name == "shrinks.bin":
            with open(self.f.name, "r+b") as f:
                f.truncate(100_000)
        return real_read(self, b)
    monkeypatch.setattr(backup, "_collect", collect)
    monkeypatch.setattr(backup._Hashing, "readinto", readinto)
    out = io.BytesIO()
    m = backup.create(out, PW, data, config, include_files=True)
    assert m["gone"] == ["data/media/deleted.bin"]
    kept = {x["path"]: x["kept"] for x in m["files"] if "kept" in x}
    assert list(kept) == ["data/media/shrinks.bin"] and 100_000 <= kept["data/media/shrinks.bin"] < len(big)
    s = backup.summary(m)
    assert s["gone"] == 1 and s["cut_short"] == 1
    # it restores: whole files whole, the short one at the length that was read
    out.seek(0)
    other = tmp_path / "other"
    other.mkdir()
    backup.stage(out, PW, other)
    media = backup.pending_dir(other) / "data" / "media"
    assert (media / "steady.bin").read_bytes() == big and (media / "grows.bin").read_bytes() == big
    assert (media / "shrinks.bin").read_bytes() == big[:kept["data/media/shrinks.bin"]]
    assert not (media / "deleted.bin").exists()


def test_a_backup_without_the_main_database_is_none(tmp_path, monkeypatch):
    data, config = _data(tmp_path)
    real = backup._collect

    def collect(d, include):
        out = real(d, include)
        (data / "foundry.sqlite").unlink()
        return out
    monkeypatch.setattr(backup, "_collect", collect)
    with pytest.raises((OSError, sqlite3.Error)):
        backup.create(io.BytesIO(), PW, data, config, include_files=True)


# -- the training data ----------------------------------------------------------------

def _call(store, sid, ts, msgs, reply="done", tool_calls=None, tools=()):
    store.put_events([Event(
        "foundry", f"capture:{sid}-{ts}", "model_call", project_id="au", timestamp=float(ts),
        session_id=sid, task_id="UI-1", request_id=f"r-{sid}-{ts}", actor_role="assistant",
        actor_model="qwen", actual_model="qwen", actual_backend="b", requested_persona="P",
        capture_status="complete",
        facts={"status": "ok", "messages": msgs, "tools": list(tools), "content": reply,
               "tool_calls": tool_calls or [], "purpose": "agent_turn",
               "quality": {"outcome": "ok", "labels": []}})])


def _lines(m, name="train.jsonl"):
    with open(os.path.join(m["path"], name), encoding="utf-8") as f:
        return [json.loads(x) for x in f]


ASK = [{"role": "system", "content": "You are a Roblox developer."},
       {"role": "user", "content": "Write the shop."}]


def test_a_very_large_write_is_shortened_not_dropped(tmp_path):
    st = TrainingStore(str(tmp_path / "s"), allow_in_repo=True)
    code = "local a = 1\n" * 4000
    write = [{"id": "c1", "name": "write", "arguments": {"path": "src/Shop.luau", "edits": [
        {"text": code}, {"text": "return shop"}]}}]
    _call(st, "A", 1, ASK, reply="", tool_calls=write)
    m = sessions.export(st, ["au"], name="x", max_tokens=1500, validation_fraction=0.0,
                        log=lambda s: None)
    args = [json.loads(tc["function"]["arguments"]) for ln in _lines(m) for x in ln["messages"]
            for tc in x.get("tool_calls") or []]
    assert len(args) == 1 and args[0]["path"] == "src/Shop.luau"
    first, second = args[0]["edits"]
    assert first["text"].startswith("local a = 1\n") and first["text"].endswith("local a = 1\n")
    assert "characters left out of this message" in first["text"] and second["text"] == "return shop"
    assert m["examples_with_a_shortened_turn"] == 1 and "turn_too_large" not in m["skipped"]
    assert all(ln["meta"]["tokens"] <= 1500 for ln in _lines(m))


def test_a_long_message_is_still_shortened_as_before():
    text = "x" * 30000
    unit = [{"role": "assistant", "content": "ok", "tool_calls": [
        {"id": "1", "name": "read", "arguments": {"path": "a"}}]},
        {"role": "tool", "tool_call_id": "1", "content": text}]
    out = sessions._shorten(unit, 5000)
    assert out[0] == unit[0] and unit[1]["content"] == text      # only the long one, on a copy
    n = 30000 - (5000 * 3.2 + 400)
    assert out[1]["content"].count("x") == pytest.approx(n, abs=3)


def test_many_long_texts_are_cut_together_and_no_more_than_needed():
    """Escaped line ends count twice in the example: the cut is measured as it is written there."""
    def edits(unit):
        return [e["text"] for e in unit[0]["tool_calls"][0]["arguments"]["edits"]]
    unit = [{"role": "assistant", "content": "", "tool_calls": [{"id": "1", "name": "edit", "arguments": {
        "edits": [{"text": f"{i:03}" + "\n\"" * 600} for i in range(200)]}}]}]
    out = edits(sessions._shorten(unit, 10_000))
    cut = sum(len(json.dumps(a)) - len(json.dumps(b)) for a, b in zip(edits(unit), out))
    assert 32_000 * 0.9 < cut < 32_000 * 1.2
    assert sum(a != b for a, b in zip(edits(unit), out)) < 40        # the others are whole
    small = [{"role": "user", "content": "x" * 299}]
    assert sessions._shorten(small, 500) is small                    # nothing left to cut


def test_a_turn_that_cannot_fit_is_counted(tmp_path):
    st = TrainingStore(str(tmp_path / "s"), allow_in_repo=True)
    many = [{"id": f"c{i}", "name": "write", "arguments": {"path": f"src/ui/Shop{i:03}.luau"}}
            for i in range(400)]
    msgs = ASK + [{"role": "assistant", "content": "I start."}, {"role": "user", "content": "Go on."}]
    _call(st, "A", 1, msgs, reply="", tool_calls=many)
    m = sessions.export(st, ["au"], name="x", max_tokens=1500, validation_fraction=0.0,
                        log=lambda s: None)
    assert m["skipped"] == {"turn_too_large": 1} and m["examples"]["train"] == 1
    assert "turn_too_large" in Path(m["path"], "README.md").read_text(encoding="utf-8")


def test_calls_that_name_no_session_are_counted(tmp_path):
    st = TrainingStore(str(tmp_path / "s"), allow_in_repo=True)
    _call(st, "A", 1, ASK)
    _call(st, None, 2, ASK, reply="one")
    _call(st, None, 3, ASK, reply="two")
    m = sessions.export(st, ["au"], name="x", validation_fraction=0.0, log=lambda s: None)
    assert m["skipped"] == {"calls_without_a_session": 2} and m["examples"]["train"] == 1
    assert st.norm.q("SELECT COUNT(*) AS n FROM events")[0]["n"] == 3        # they stay in the store


def test_the_dataset_is_blanked_with_the_secrets_known_now(tmp_path, monkeypatch):
    from tests.test_training_prep import _args, _call as row, _capture
    st = _capture(tmp_path)
    r = row("k1", "s9", 1, "delta")
    r["body"] = r["body"].replace("delta answer", "delta horse-staple-77 answer")
    st.insert(r)
    svc = SimpleNamespace(capture=SimpleNamespace(secrets_fn=lambda: {"horse-staple-77"}))

    def build():
        rd, wr = os.pipe()
        training_prep._tell_secrets(svc, os.fdopen(wr, "wb"))
        with os.fdopen(rd, "r", encoding="utf-8") as inp:
            monkeypatch.setattr(sys, "stdin", inp)
            assert training_prep_worker.main(_args(tmp_path, st) + ["--secrets-stdin"]) == 0
        run = json.loads((tmp_path / "training" / "prep-status.json").read_text(encoding="utf-8"))
        folder = Path(run["dataset"]["path"])
        return "".join(p.read_text(encoding="utf-8") for p in sorted(folder.glob("*.jsonl"))), run
    text, run = build()
    assert "horse-staple-77" not in text and "delta " in text and "answer after 1" in text
    n = sum(run["dataset"]["examples"].values())
    # a list that could not be made blanks nothing more, and loses nothing
    svc.capture.secrets_fn = lambda: 1 / 0
    text, run = build()
    assert "horse-staple-77" in text and sum(run["dataset"]["examples"].values()) == n


def test_the_router_hands_its_secrets_to_the_worker_and_nowhere_else(tmp_path, monkeypatch):
    from tests.test_training_prep import _capture, _svc
    st = _capture(tmp_path)
    svc = _svc(tmp_path, st)
    svc.capture.secrets_fn = lambda: {"horse-staple-77"}
    monkeypatch.setattr(training_prep, "leave_out",
                        lambda svc: {"users": [], "projects": [], "clients": []})
    got = {}

    class Pipe(io.BytesIO):
        def close(self):
            got["said"] = self.getvalue()
            super().close()

    class P:
        def __init__(self, args, **kw):
            got["args"], self.stdin = args, Pipe()

        def poll(self):
            return 0
    monkeypatch.setattr(training_prep.subprocess, "Popen", P)
    training_prep.start(svc)
    assert json.loads(got["said"]) == ["horse-staple-77"]
    assert "--secrets-stdin" in got["args"] and "horse-staple-77" not in " ".join(got["args"])
    for p in (tmp_path / "training").rglob("*"):
        if p.is_file():
            assert b"horse-staple-77" not in p.read_bytes(), p


def _event(rid):
    return dict(source_adapter="kilo", source_record_id=rid, event_type="assistant_message",
                project_id="p", timestamp=1794800000.0, facts={"text": "hello"},
                actor_role="assistant")


def test_a_batch_waits_while_the_store_cannot_be_written(tmp_path):
    svc = SimpleNamespace(db=Database(tmp_path / "main.sqlite"),
                          capture=SimpleNamespace(data_dir=tmp_path / "data"))
    store = TrainingStore(str(tmp_path / "prepared"), allow_in_repo=True)
    for i in range(5):
        training_mirror.accept(svc, "kilo", [_event(str(i))], str(i))
    real, tries = store.put_events, []

    def locked(events):
        tries.append(1)
        raise sqlite3.OperationalError("database is locked")
    store.put_events = locked
    d = training_mirror.spool_dir(svc)
    out = training_mirror.ingest(store, d)
    assert out["later"] == 3 == len(tries) and out["bad"] == 0           # not every one of them
    assert len(training_mirror.pending(svc)) == 5 and not list(d.glob("*.bad"))
    # a batch the store refuses for what is in it is set aside, whatever class the error has
    calls = []

    def refuses(events):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("too many SQL variables")
        return real(events)
    store.put_events = refuses
    out = training_mirror.ingest(store, d)
    assert (out["bad"], out["new"], out.get("later", 0)) == (1, 4, 0) and len(list(d.glob("*.bad"))) == 1
    for bad in d.glob("*.bad"):
        bad.rename(str(bad)[:-4])
    broken = sqlite3.DatabaseError("database disk image is malformed")
    assert training_mirror._store_fault(broken) and not training_mirror._store_fault(ValueError("full"))
    store.put_events = real
    # a batch that is broken itself is still put aside, beside good ones
    with gzip.open(d / "kilo-bad.json.gz", "wt", encoding="utf-8") as f:
        f.write('{"source": "kilo", "events": [{"nonsense": true}]}')
    out = training_mirror.ingest(store, d)
    assert out["new"] == 1 and out["bad"] == 1 and not training_mirror.pending(svc)


def test_changed_labels_make_a_new_dataset(tmp_path, monkeypatch):
    lib, root = tmp_path / "lib", tmp_path / "store"
    rows = {"lines": [{"messages": ["a"], "meta": {"outcome": "ok"}}, {"messages": ["b"], "meta": {}}]}
    made = []

    def export(store, projects, kind, target, cfgs, known_secrets=()):
        made.append(1)
        ds = f"train-{kind}-{len(made):03}"
        folder = root / "datasets" / ds
        folder.mkdir(parents=True)
        with open(folder / "data.jsonl", "w", encoding="utf-8", newline="\n") as f:
            f.writelines(json.dumps(x) + "\n" for x in rows["lines"])
        m = {"dataset_id": ds, "projects": projects, "kind": kind, "target": target,
             "created": f"2026-01-01T00:00:{len(made):02}Z", "examples": len(rows["lines"]),
             "episodes": ["e1", "e2"], "validation": {"ok": True},
             "lineage": {"episode_ids_hash": "same"}}
        (folder / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
        return m
    monkeypatch.setattr("foundry_training.export.export", export)
    monkeypatch.setattr(auto, "_selected_hash", lambda *a: (2, "h"))
    monkeypatch.setattr(auto, "auto_settings", lambda cfg: {
        "enabled": True, "upload": False, "foundry_url": "", "key_env": [], "kilo_url": "",
        "opencode_url": "", "kinds": ["sft"], "targets": ["canonical"], "library": str(lib)})
    cur = SimpleNamespace(x=lambda *a: 0, q=lambda *a: [])
    pipe = SimpleNamespace(projects={"p": SimpleNamespace(id="p", enabled=True)}, known=[],
                           store=SimpleNamespace(root=root, cur=cur))

    def run():
        rep = auto.auto_run(pipe, str(tmp_path / "spool"), log=lambda m: None)
        assert not rep["errors"], rep["errors"]
        return [x["dataset_id"] for x in rep["exports"]]

    def latest():
        return (lib / "p" / "sft" / "canonical" / "latest.jsonl").read_text(encoding="utf-8")
    assert run() == ["train-sft-001"]
    assert run() == []                                           # nothing changed
    rows["lines"].reverse()
    assert run() == []                                           # the order is not the content
    rows["lines"][-1] = {"messages": ["a"], "meta": {"outcome": "rejected"}}
    assert run() == ["train-sft-004"] and "rejected" in latest()
    assert run() == []
    assert len(json.loads((lib / "INDEX.json").read_text(encoding="utf-8"))["datasets"]) == 2
    # the newest one's files were taken out of the library: the same episodes are the same set
    shutil.rmtree(lib / "p" / "sft" / "canonical" / "train-sft-004")
    assert run() == []


def test_old_records_are_deleted_only_when_a_copy_holds_them(tmp_path, monkeypatch):
    from foundry_training import cli
    st = TrainingStore(str(tmp_path / "s"), allow_in_repo=True)
    _call(st, "A", 1, ASK)
    st.raw.x("INSERT INTO raw_records (source_adapter, source_record_id, project_id, payload_sha, "
             "ingested_ts, payload) VALUES ('kilo','1','au','aa',1,'{}')")
    copy = tmp_path / "copy"
    for db, name in ((st.raw, "raw/raw.sqlite"), (st.norm, "normalized.sqlite"),
                     (st.blobs.db, "blobs.sqlite")):
        (copy / name).parent.mkdir(parents=True, exist_ok=True)
        d = sqlite3.connect(copy / name)
        db.conn.backup(d)
        d.close()
    _call(st, "B", 2, ASK)                                       # came after the copy
    st.raw.x("INSERT INTO raw_records (source_adapter, source_record_id, project_id, payload_sha, "
             "ingested_ts, payload) VALUES ('kilo','2','au','bb',1,'{}')")
    st.norm.x("UPDATE events SET ingested_ts=1")

    def counts():
        return (st.raw.q("SELECT COUNT(*) AS n FROM raw_records")[0]["n"],
                st.norm.q("SELECT COUNT(*) AS n FROM events")[0]["n"])
    out = st.retention(30, 180)
    assert counts() == (2, 2) and out["raw"] == out["normalized"] == 0
    assert out["raw_kept"] == 2 and out["normalized_kept"] == 2
    for bad in (str(tmp_path / "nowhere"), str(st.root)):
        with pytest.raises(StoreError):
            st.retention(30, 180, bad)
    assert counts() == (2, 2)
    # the command alone deletes nothing
    pipe = SimpleNamespace(store=st, projects={"au": SimpleNamespace(retention={})})
    monkeypatch.setattr(cli, "build", lambda a: pipe)
    assert cli.main(["retention"]) == 0 and counts() == (2, 2)
    assert cli.main(["retention", "--archive", str(copy)]) == 0
    assert counts() == (1, 1)
    assert st.raw.q("SELECT source_record_id AS r FROM raw_records") == [{"r": "2"}]
    assert st.norm.q("SELECT session_id AS s FROM events") == [{"s": "B"}]
