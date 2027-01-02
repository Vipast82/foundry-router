"""v0.181.432: questions to the history file (history_ask.py), on Monitor, History and in the admin chat."""

import asyncio
import csv
import io
import json
import random
import re
import shutil
import sqlite3
import statistics
import subprocess
import threading
import time
from pathlib import Path

import pytest
from fastapi import FastAPI

from foundry_router import dash_store as store, history as H, history_ask as A
from foundry_router.config import ClientConfig, HistoryConfig
from tests.test_chat_engine import call, chat, reply  # noqa: F401
from tests.test_control_center import COORD_KEY, cc, login  # noqa: F401
from tests.test_dash_page_v402 import JS, open_page, run
from tests.test_history_v428 import Box, box  # noqa: F401
from tests.test_ui_script import _scripts
from tests.test_users_v315 import _admin, _login, _on, env  # noqa: F401

ASK = "/admin/api/history/ask"
DAY = 86400.0
HEAD_KEY, SOME_KEY = "fnd_made_up_admin_0001", "fnd_made_up_admin_0002"


def noon(ago):
    """Noon of a day so many days ago: never another day by a clock change or a run at midnight."""
    return H.day_start(H.day_of(time.time()), -ago) + 43200


@pytest.fixture()
def b(app, client):
    """The router's own database and history file, with helpers to put calls into both tables."""
    svc = app.state.services
    x = object.__new__(Box)
    x.db, x.h, x.folder, x.svc, x.client = svc.db, svc.history, Path(svc.history.path).parent, svc, client

    def one(i, day, **w):
        """One call as the router writes it: its figures and its ledger row."""
        w = {"conn": "cloud", "model": "opus", "persona": "Builder", "sprint": "S-1", "tin": 1000, "hit": 800, "out": 100, "wait": 900.0,
             "decode": 2000.0, "session": "s1", "status": "settled", "label": "", **w}
        ts = noon(day) + i
        x.now = time.time()
        names = {"persona": w["persona"], "project_id": "game", "work_task_id": w["sprint"]}
        if w["status"] == "settled":
            x.sample(f"r{day}-{i}", ago=x.now - ts, model=w["model"], conn=w["conn"], label=w["label"], prompt_tokens=w["tin"], cached_tokens=w["hit"],
                     completion_tokens=w["out"], ttft_ms=w["wait"], decode_ms=w["decode"], **names)
        x.ledger(f"r{day}-{i}", ago=x.now - ts + 4, model=w["model"], conn=w["conn"], status=w["status"], session_id=w["session"],
                 input_tokens=w["tin"] if w["status"] == "settled" else 0, output_tokens=w["out"] if w["status"] == "settled" else 0, **names)
        return {**w, "day": H.day_of(ts), "ts": ts}
    x.one = one

    def ask(status=200, **p):
        r = client.get(ASK, params={k.rstrip("_"): v for k, v in p.items()})
        assert r.status_code == status, r.text
        return r.json()
    x.ask = ask
    return x


def lines(a):
    return {r["name"]: r for r in a["rows"]}


# ---------------------------------------------------------------------------- the same as by hand

@pytest.fixture()
def made(b):
    """Calls of 20 days, as a plain list: what every answer is counted again from."""
    rnd, out = random.Random(7), []
    for i in range(400):
        conn, model = rnd.choice([("cloud", "opus"), ("cloud", "sonnet"), ("box", "local")])
        tin = rnd.randrange(1000, 9000)
        out.append(b.one(i, rnd.randrange(1, 20), conn=conn, model=model, persona=rnd.choice(["Builder", "Chat"]), sprint=rnd.choice(["S-1", "S-2", ""]),
                         tin=tin, hit=int(tin * rnd.random()), out=rnd.randrange(10, 900), wait=float(rnd.randrange(100, 9000)),
                         decode=float(rnd.randrange(500, 9000)), session=f"s{rnd.randrange(30)}", status=rnd.choice(["settled"] * 9 + ["error", "denied"])))
    b.copy(settle=0)
    return out


def test_every_question_gives_the_same_as_a_hand_count(b, made):
    ok = [c for c in made if c["status"] == "settled"]
    new = lambda cs: sum(c["tin"] - c["hit"] + c["out"] for c in cs)                       # noqa: E731
    a = b.ask(q="cache", days=30)
    for conn in ("cloud", "box"):
        mine = [c for c in ok if c["conn"] == conn]
        r = lines(a)[conn]
        assert (r["read"], r["cached"]) == (sum(c["tin"] for c in mine), sum(c["hit"] for c in mine))
        assert r["share"] == pytest.approx(100 * r["cached"] / r["read"], abs=.01)
        s = next(x for x in a["charts"][0]["series"] if x["name"] == conn)
        for d, v in zip(a["days"], s["values"]):
            at = [c for c in mine if c["day"] == d]
            assert v == (pytest.approx(100 * sum(c["hit"] for c in at) / sum(c["tin"] for c in at), abs=.01) if at else None), d
    a = b.ask(q="tokens", days=30, by="persona")
    for who in ("Builder", "Chat"):
        mine = [c for c in ok if c["persona"] == who]
        assert lines(a)[who]["new"] == new(mine)
        assert lines(a)[who]["part"] == pytest.approx(100 * new(mine) / new(ok), abs=.01)
    assert a["total"]["new"] == new(ok)
    a = b.ask(q="sprint", days=30)
    assert set(lines(a)) == {"game / S-1", "game / S-2"}
    for s in ("S-1", "S-2"):
        mine, r = [c for c in made if c["sprint"] == s], lines(a)[f"game / {s}"]
        sent = [c for c in mine if c["status"] != "denied"]
        assert r["calls"] == len(sent) and r["new"] == new([c for c in mine if c["status"] == "settled"])
        assert r["sessions"] == len({c["session"] for c in mine}) and r["first"] == pytest.approx(min(c["ts"] for c in mine), abs=5)
    none = sum(c["sprint"] == "" and c["status"] != "denied" for c in made)
    assert any(n.startswith(f"{none} calls belong to no sprint") for n in a["notes"])
    a = b.ask(q="speed", days=30, by="model")
    for m in ("opus", "sonnet", "local"):
        w = sorted(c["wait"] for c in ok if c["model"] == m)
        v = sorted(c["out"] * 1000 / c["decode"] for c in ok if c["model"] == m)
        r = lines(a)[m]
        assert r["wait_mid"] == statistics.median_low(w) and r["wait_slow"] == w[-(-len(w) * 9 // 10) - 1]
        assert r["speed_mid"] == pytest.approx(statistics.median_low(v), abs=.01) and r["speed_slow"] == pytest.approx(v[-(-len(v) // 10) - 1], abs=.01)
    a = b.ask(q="errors", days=30)
    for m, conn in (("opus", "cloud"), ("sonnet", "cloud"), ("local", "box")):
        mine, r = [c for c in made if c["model"] == m], lines(a)[f"{m} on {conn}"]
        bad = sum(c["status"] == "error" for c in mine)
        assert (r["failed"], r["refused"]) == (bad, sum(c["status"] == "denied" for c in mine))
        assert r["calls"] == len(mine) - r["refused"] and r["failed_pct"] == pytest.approx(100 * bad / r["calls"], abs=.01)


def test_two_periods_beside_each_other(b, made):
    a = b.ask(q="tokens", by="persona", from_=H.day_of(noon(7)), to=H.day_of(noon(1)), compare="before")
    assert a["before"] == [H.day_of(noon(14)), H.day_of(noon(8))] and a["compared"] == ["new", "calls"]
    for who, r in lines(a).items():
        mine = [c for c in made if c["status"] == "settled" and c["persona"] == who and a["before"][0] <= c["day"] <= a["before"][1]]
        assert r["before"]["new"] == sum(c["tin"] - c["hit"] + c["out"] for c in mine)
    own = b.ask(q="tokens", by="persona", from_=a["from"], to=a["to"], before_from=a["before"][0], before_to=a["before"][1])
    assert own["rows"] == a["rows"]
    short = b.ask(q="tokens", by="persona", from_=a["from"], to=a["to"], before_from=a["before"][0], before_to=a["before"][0])
    assert any("not equally long (7 and 1 days)" in n for n in short["notes"])
    # a group of only one of the two: the router worked in the other and it made no call there, which is a real 0
    b.one(900, 3, persona="New one")
    b.copy(settle=0)
    r = lines(b.ask(q="tokens", by="persona", from_=a["from"], to=a["to"], compare="before"))["New one"]
    assert r["new"] == 300 and r["before"] == {"new": 0, "calls": 0}


def test_filters_are_exact_and_never_sql(b, made):
    a = b.ask(q="tokens", days=30, by="model", conn="cloud")
    assert set(lines(a)) == {"opus", "sonnet"}
    assert b.ask(q="tokens", days=30, by="model", conn="clou")["rows"] == []
    assert b.ask(q="tokens", days=30, by="model", conn="x' OR '1'='1")["rows"] == []
    one = b.ask(q="sprint", days=30, project="game", sprint="S-2")
    assert list(lines(one)) == ["game / S-2"] and one["rows"][0] == lines(b.ask(q="sprint", days=30))["game / S-2"]


@pytest.mark.parametrize("bad", [{"q": "other"}, {"by": "person"}, {"days": "x"}, {"days": "-1"}, {"days": "99999"}, {"days": "nan"}, {"days": "inf"}, {"from": "2027-13-01"},
                                 {"from": "2027-1-1"}, {"from": "2027-02-02", "to": "2027-02-01"}, {"to": "0001-01-01"}, {"compare": "maybe"}, {"sql": "1"},
                                 {"days": "0", "compare": "before"}, {"before_from": "2027-01-01"}, {"from": "2001-01-01", "to": "2026-01-01"}])
def test_a_question_that_cannot_be_asked_is_refused(b, made, bad):
    r = b.client.get(ASK, params=bad)
    assert r.status_code == 400 and r.json()["code"] == "bad_question" and r.json()["error"], bad


# --------------------------------------------------------------------------- what is missing

def test_what_is_missing_is_never_a_zero(b):
    for d in (1, 2, 4, 6):                                    # (no call at all three and five days ago)
        b.one(1, d)
        b.one(2, d, conn="silent", model="mute", hit=0)        # never says what came from a cache
        b.one(3, d, conn="blind", model="blind", tin=0, hit=0, out=0, wait=None, decode=None)
    b.one(9, 1, label="bench7 opus")
    b.copy(settle=0)
    a = b.ask(q="cache", days=7)
    by = lines(a)
    assert by["cloud"]["share"] == 80 and by["silent"]["share"] is None and by["silent"]["cached"] is None and by["silent"]["read"] == 4000
    assert by["blind"]["read"] is None and by["blind"]["share"] is None and by["blind"]["calls"] == 4
    assert [s["name"] for s in a["charts"][0]["series"]] == ["cloud"]
    gap = dict(zip(a["days"], a["charts"][0]["series"][0]["values"]))
    assert gap[H.day_of(noon(3))] is None and gap[H.day_of(noon(2))] == 80 and a["days"][0] == H.day_of(noon(6)) == a["first_day"]
    text = " ".join(a["notes"])
    assert "silent never reported a cache" in text and "33.3% of the answered calls have no token figures" in text
    assert "1 calls of benchmarks are left out" in text and "Today is not over" in text
    assert a["total"]["share"] == 80                          # (only of those that say so)
    t = b.ask(q="tokens", days=7, by="conn")
    line = dict(zip(t["days"], next(s for s in t["charts"][0]["series"] if s["name"] == "cloud")["values"]))
    assert line[H.day_of(noon(3))] is None and lines(t)["blind"]["new"] is None and lines(t)["silent"]["new"] == 4400
    assert b.ask(q="speed", days=7, by="conn")["rows"][-1]["wait_mid"] is None or lines(b.ask(q="speed", days=7, by="conn"))["blind"]["wait_mid"] is None
    assert lines(b.ask(q="cache", days=7, bench=1))["cloud"]["calls"] == 5
    early = b.ask(q="cache", days=90)
    assert early["days"][0] == a["first_day"] and any(n.startswith("The history begins on") for n in early["notes"])


def test_a_known_day_without_a_groups_calls_is_a_real_zero(b):
    b.one(1, 3)
    b.one(1, 2, conn="box", model="local")
    b.one(1, 1)
    b.copy(settle=0)
    a = b.ask(q="tokens", days=7, by="conn")
    cloud = next(s for s in a["charts"][0]["series"] if s["name"] == "cloud")["values"]
    assert cloud == [300, 0, 300, None] and a["days"][-1] == H.day_of(time.time())       # (nothing yet today)


def test_a_cache_counts_from_the_first_day_it_was_reported(b):
    b.one(1, 5, hit=0)
    for d in (4, 2):
        b.one(1, d)
    b.one(1, 3, hit=0)                                        # after that, 0 is a 0: the cache did not work
    b.copy(settle=0)
    a = b.ask(q="cache", days=7)
    assert a["charts"][0]["series"][0]["values"] == [None, 80, 0, 80, None, None]
    assert a["rows"][0]["share"] == pytest.approx(100 * 1600 / 3000, abs=.01)


def test_a_day_far_below_the_usual_stands_out(b):
    for d in range(1, 12):
        b.one(1, d, tin=50_000, hit=5_000 if d == 4 else 45_000)
    b.one(2, 6, conn="small", tin=100, hit=0)                 # too little to say anything
    b.copy(settle=0)
    assert b.ask(q="cache", days=30)["low"] == [{"day": H.day_of(noon(4)), "name": "cloud", "share": 10.0, "usual": 90.0}]


def test_marks_say_what_changed(b):
    b.one(1, 3)
    b.copy(settle=0)
    with b.h._lock:
        c = b.h._open()
        for k, (kind, what, before, sprint) in enumerate((("config", "pool, server", "", ""), ("stop", "week", "", ""), ("sprint", "DONE", "RUNNING", "S-1"), ("go_on", "owner", "", ""))):
            c.execute("INSERT INTO marks (ts,kind,source,what,before,provider,project,sprint) VALUES (?,?,?,?,?,?,?,?)",
                      (noon(2) + k, kind, f"t{k}", what, before, "claude" if kind in ("stop", "go_on") else "", "game" if sprint else "", sprint))
    got = [m["text"] for m in b.ask(q="cache", days=7)["marks"] if not m["text"].startswith("Foundry ")]
    taken = [t for t in got if "config_version" in t]           # the config file as this version took it over at the start
    assert taken and all(t.startswith("Settings taken over by the new version: ") for t in taken)
    assert [t for t in got if t not in taken] == ["Usage stop over: claude (owner)", "Usage stop: claude (week)", "Setting changed: pool, server"]
    assert "S-1: RUNNING to DONE" in [m["text"] for m in b.ask(q="sprint", days=7, project="game", sprint="S-1")["marks"]]
    assert "S-1: RUNNING to DONE" not in [m["text"] for m in b.ask(q="sprint", days=7, project="game", sprint="S-2")["marks"]]


def test_the_weeks_percent_and_the_list_price(b):
    b.client.get("/admin/api/pricing")
    b.svc.db.execute("UPDATE service_pricing SET input_per_1m=10, output_per_1m=100, cached_input_per_1m=1 WHERE name='Claude Opus 4.8'")
    b.one(1, 1, model="claude-opus-4-8", tin=1_000_000, hit=800_000, out=10_000)
    b.one(2, 1, model="claude-opus-4-8-20260101", tin=1_000_000, hit=800_000, out=10_000)
    b.one(3, 1, model="nobody-knows", tin=980_000, hit=800_000, out=10_000, sprint="S-2")
    b.copy(settle=0)
    with b.h._lock:
        b.h._open().executemany("INSERT INTO usage (account,ts,provider,week_pct) VALUES ('claude',?,'claude',?)", [(noon(1), 20), (noon(1) + 60, 31.5), (noon(2), None)])
    a = b.ask(q="tokens", days=3, by="sprint")
    assert lines(a)["game / S-1"]["price"] == pytest.approx(2 * (.2 * 10 + .8 * 1 + .01 * 100)) and lines(a)["game / S-1"]["price_of"] == 100
    assert lines(a)["game / S-2"]["price"] is None and a["total"]["price_of"] == pytest.approx(100 * 2_020_000 / 3_010_000, abs=.01)
    assert any("The list price is an estimate" in n for n in a["notes"])
    week = a["charts"][1]
    assert week["series"] == [{"name": "claude", "values": [31.5, None]}] and a["charts"][0]["series"][0]["name"] == "all"


def test_deleted_calls_leave_their_sums_and_say_so(b):
    b.one(1, 50)
    b.one(1, 2)
    b.copy(settle=0)
    b.svc.config_store.save(lambda raw: raw.update(history={"enabled": True, "keep_days": 30}))
    b.h._trimmed = 0.0
    b.copy(settle=0)
    a = b.ask(q="speed", days=0)
    assert a["rows"][0]["calls"] == 2 and any("are deleted" in n for n in a["notes"])
    assert b.ask(q="sprint", from_=H.day_of(noon(51)), to=H.day_of(noon(49)))["rows"][0]["sessions"] is None


# ------------------------------------------------- what a figure rests on goes with it, in both periods

def days_ago(a, z=None):
    return {"from_": H.day_of(noon(a)), "to": H.day_of(noon(z if z is not None else 1))}


def test_the_notes_are_about_both_periods(b, monkeypatch):
    for i in range(300):
        b.one(i, 8 + i % 6, tin=0 if i % 10 == 0 else 1000, hit=0, out=0 if i % 10 == 0 else 9)
    for i in range(20):
        b.one(i, 3)
    b.copy(settle=0)
    monkeypatch.setattr(A, "SAMPLE", 100)
    notes = b.ask(q="speed", compare="before", **days_ago(7))["notes"]
    assert [n for n in notes if n.startswith("The middle values of the period before come from a sample of")] and not [n for n in notes if "values come" in n]
    monkeypatch.setattr(A, "SAMPLE", 80_000)
    notes = b.ask(q="tokens", compare="before", **days_ago(7))["notes"]
    assert "In the period before, 10.0% of the answered calls have no token figures. They count as calls, and their tokens are missing in the sums." in notes
    assert sum("no token figures" in n for n in notes) == 1


def _keep(b, days):
    b.svc.config_store.save(lambda raw: raw.update(history={"enabled": True, "keep_days": days}))
    b.h._trimmed = 0.0
    b.copy(settle=0)


def test_deleted_calls_of_the_period_before_are_said(b):
    for day in (1, *range(22, 36)):
        b.one(1, day, wait=1000.0 * day)
    b.copy(settle=0)
    assert not [n for n in b.ask(q="speed", compare="before", **days_ago(28, 22))["notes"] if "deleted" in n]
    _keep(b, 32)
    a = b.ask(q="speed", compare="before", **days_ago(28, 22))
    (said,) = [n for n in a["notes"] if "are deleted" in n]
    assert said.endswith("The middle values of the period before come only from the days since then.") and a["rows"][0]["before"]["wait_mid"] is not None
    (said,) = [n for n in b.ask(q="speed", before_from=H.day_of(noon(35)), before_to=H.day_of(noon(33)), **days_ago(24, 22))["notes"] if "are deleted" in n]
    assert said.endswith("There are no middle values of the period before.")
    assert not [n for n in b.ask(q="speed", **days_ago(26, 22))["notes"] if "deleted" in n]


def test_a_sprint_that_began_earlier_or_lost_calls_says_so(b):
    for i, day in enumerate((40, 20, 20, 3, 2)):
        b.one(i, day, session=f"s{i}")
    b.one(9, 2, sprint="S-2", session="t")
    b.copy(settle=0)
    a = b.ask(q="sprint", days=7)
    (said,) = [n for n in a["notes"] if "only the part in this period" in n]
    assert said.startswith("game / S-1 made calls before") and "S-2" not in said
    a = b.ask(q="sprint", days=60)
    assert not [n for n in a["notes"] if "only the part" in n] and lines(a)["game / S-1"]["sessions"] == 5
    _keep(b, 30)
    a = b.ask(q="sprint", days=60)
    one, two = lines(a)["game / S-1"], lines(a)["game / S-2"]
    assert (one["sessions"], one["first"], one["first_day"], one["calls"]) == (None, None, H.day_of(noon(40)), 5) and one["last"] == pytest.approx(noon(2) + 4, abs=5)
    assert two["sessions"] == 1 and two["first"] and "first_day" not in two
    assert any("How many sessions a sprint had is not known" in n for n in a["notes"])
    got = list(csv.DictReader(io.StringIO(b.client.get(ASK + ".csv", params={"q": "sprint", "days": 60}).text)))
    assert {x["sprint"]: x["first"] for x in got}["game / S-1"] == H.day_of(noon(40))


def _priced(b):
    b.client.get("/admin/api/pricing")
    b.svc.db.execute("UPDATE service_pricing SET input_per_1m=10, output_per_1m=100, cached_input_per_1m=1 WHERE name='Claude Opus 4.8'")
    for i, (day, model) in enumerate([(1, "claude-opus-4-8"), (1, "nobody-knows"), (1, "nobody-knows"), (1, "nobody-knows"), (9, "claude-opus-4-8")]):
        b.one(i, day, model=model)
    b.copy(settle=0)


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_a_price_for_a_part_says_so_everywhere(b, tmp_path):
    _priced(b)
    one, two = b.ask(q="sprint", **days_ago(7)), b.ask(q="sprint", compare="before", **days_ago(7))
    assert one["rows"][0]["price_of"] == two["rows"][0]["price_of"] == two["total"]["price_of"] == 25 and two["rows"][0]["before"]["price_of"] == 100
    chat = A.short(one), A.short(two)
    assert chat[0]["rows"][0]["price_covers_pct_of_tokens"] == chat[0]["total"]["price_covers_pct_of_tokens"] == 25
    assert chat[1]["rows"][0]["price_covers_pct_of_tokens"] == 25 and chat[1]["rows"][0]["price_covers_pct_of_tokens_before"] == 100
    got = list(csv.DictReader(io.StringIO(b.client.get(ASK + ".csv", params={"q": "sprint", "compare": "before", "from": days_ago(7)["from_"], "to": days_ago(7)["to"]}).text)))
    assert (float(got[0]["price_covers_pct_before"]), float(got[0]["price_covers_pct"])) == (100, 25)
    html = _js(tmp_path, f"console.log(JSON.stringify([{json.dumps(one)}, {json.dumps(two)}].map(a => histAnswer(a, {{q: 'sprint'}}))));")
    for h in html:
        together = re.search(r"All together:.*?</p>", h)[0]
        assert "for 25% of the tokens" in together and h.count("for 25% of the tokens") == 2
    assert "other tokens priced" in html[1] and "other tokens priced" not in html[0]


def test_a_group_without_calls_in_a_known_period_has_a_zero(b):
    b.one(1, 1, sprint="S-new", model="m", persona="A")
    b.one(1, 9, sprint="S-old", persona="B")
    b.copy(settle=0)
    a = lines(b.ask(q="sprint", compare="before", **days_ago(7)))
    assert (a["game / S-new"]["before"]["new"], a["game / S-new"]["before"]["hours"], a["game / S-old"]["new"]) == (0, 0, 0)
    a = lines(b.ask(q="errors", by="persona", compare="before", **days_ago(7)))
    assert a["A"]["before"] == {"failed_pct": None, "failed": 0}                       # a part of nothing is not known
    assert lines(b.ask(q="speed", by="persona", compare="before", **days_ago(7)))["A"]["before"] == {"wait_mid": None, "speed_mid": None}
    a = b.ask(q="errors", by="persona", from_=H.day_of(noon(1)), to=H.day_of(noon(1)), before_from=H.day_of(noon(5)), before_to=H.day_of(noon(4)))
    assert lines(a)["A"]["before"] == {"failed_pct": None, "failed": None}              # nothing at all is known of those days


def test_a_middle_value_out_of_few_calls_is_marked(b, monkeypatch, tmp_path):
    for i in range(300):
        b.one(i, 2)
    for i in range(300, 310):
        b.one(i, 2, model="small")
    b.copy(settle=0)
    assert not [r for r in b.ask(q="speed", by="model", days=7)["rows"] if "few" in r]
    monkeypatch.setattr(A, "SAMPLE", 150)
    a = b.ask(q="speed", by="model", days=7)
    assert lines(a)["small"]["few"] < A.FEW and "few" not in lines(a)["opus"] and lines(a)["small"]["calls"] == 10
    small = next(r for r in A.short(a)["rows"] if r["name"] == "small")
    assert small["middle_values_from_only_so_many_calls"] == lines(a)["small"]["few"]
    got = {x["model"]: x["middle_from_only_calls"] for x in csv.DictReader(io.StringIO(b.client.get(ASK + ".csv", params={"q": "speed", "by": "model", "days": 7}).text))}
    assert got == {"opus": "", "small": str(lines(a)["small"]["few"])}
    if shutil.which("node"):
        html = _js(tmp_path, f"console.log(JSON.stringify([histAnswer({json.dumps(a)}, {{q: 'speed'}})]));")[0]
        rows = {n: r for n, r in re.findall(r"<tr><td[^>]*><a[^>]*>(\w+)</a></td>(.*?)</tr>", html)}
        assert "few calls" in rows["small"] and "few calls" not in rows["opus"]


def test_the_chat_says_what_was_left_out(b):
    for i in range(20):
        b.one(i, 2, sprint=f"S-{i}-with-a-rather-long-name-of-its-own")
    b.copy(settle=0)
    with b.h._lock:
        b.h._open().executemany("INSERT INTO marks (ts, kind, what) VALUES (?,'config',?)", [(noon(2) + i, f"setting {i} " + "x" * 60) for i in range(18)])
    a = b.ask(q="sprint", days=10)
    got = A.short(a)
    assert len(repr(got)) <= 2700 and sum("setting " in m["text"] for m in a["marks"]) == 18   # (the start writes marks too)
    assert got["left_out"].startswith(f"{20 - len(got['rows'])} more lines, {len(a['marks']) - len(got['marks'])} more marks")
    assert "left_out" not in A.short(b.ask(q="cache", days=1))


@pytest.mark.parametrize("p", [{"before_from": "9995-01-01", "before_to": "9999-12-31"}, {"from": "9998-01-01", "to": "9999-12-31"}, {"conn": "\ud800"}])
def test_odd_values_get_a_clear_sentence(b, made, p):
    with pytest.raises(A.Bad, match="period|name"):
        A.ask(b.h, {"q": "speed", **p})
    today = H.day_of(time.time())
    a = A.ask(b.h, {"q": "speed", "from": H.day_of(noon(3)), "to": "2999-01-01", "before_from": H.day_of(noon(3)), "before_to": "2999-01-01"} if "conn" not in p
              else {"q": "speed"})
    assert a["to"] == today and "conn" in p or a["before"] == (H.day_of(noon(3)), today) and not any("equally" in n for n in a["notes"])


# ------------------------------------------------------------------------------ large files

def test_many_calls_are_a_sample_and_it_says_so(b, made, monkeypatch):
    whole = {q: b.ask(q=q, days=30) for q in A.QUESTIONS}
    monkeypatch.setattr(A, "SAMPLE", 100)
    for q in A.QUESTIONS:
        a = b.ask(q=q, days=30)
        said = [n for n in a["notes"] if "from a sample of" in n]
        assert len(said) == (q != "errors"), q
        assert [{k: v for k, v in r.items() if "_mid" not in k and "_slow" not in k and k != "few"} for r in a["rows"]] == \
            [{k: v for k, v in r.items() if "_mid" not in k and "_slow" not in k and k != "few"} for r in whole[q]["rows"]], q


def test_the_table_ends_and_the_rest_is_one_line(b, monkeypatch):
    for i in range(8):
        b.one(i, 1, persona=f"P{i}", tin=1000 * (9 - i), hit=0)
    b.copy(settle=0)
    monkeypatch.setattr(A, "ROWS", 5)
    a = b.ask(q="tokens", days=3, by="persona")
    assert len(a["rows"]) == 5 and a["groups"] == 8 and a["rest"]["name"] == "3 more" and a["rest"]["calls"] == 3
    assert sum(r["new"] for r in a["rows"]) + a["rest"]["new"] == a["total"]["new"] and len(a["charts"][0]["series"]) == A.LINES


def test_a_question_that_takes_too_long_ends_and_the_next_one_works(b, made, monkeypatch):
    real = sqlite3.connect

    def often(*a, **k):                                       # the limit is looked at every 20,000 steps: here every one
        con = real(*a, **k, factory=type("C", (sqlite3.Connection,), {"set_progress_handler": lambda s, f, n: sqlite3.Connection.set_progress_handler(s, f, 1)}))
        return con
    with monkeypatch.context() as m:
        m.setattr(A, "LIMIT_S", -1.0)
        m.setattr(A, "_one", type("L", (), {"acquire": lambda s, timeout: True, "release": lambda s: None})())
        m.setattr(A.sqlite3, "connect", often)
        got = b.ask(503, q="speed", days=30)
    assert "choose a shorter period" in got["error"] and got["code"] == "too_long"
    assert b.ask(q="speed", days=30)["rows"]


def test_one_question_at_a_time(b, made, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(A, "LIMIT_S", 0.05)
        with A._one:
            assert "try again" in b.ask(503)["error"]
            for _ in range(A.WAITING_MAX):
                assert A._queue.acquire(blocking=False)            # (as many as may wait do so already)
            assert "others" in b.ask(503)["error"].replace("other questions", "others")
        for _ in range(A.WAITING_MAX):
            A._queue.release()
    assert b.ask()["rows"]


def test_a_question_nobody_waits_for_ends_at_once(b, made, monkeypatch):
    stop = threading.Event()
    with A._one:                                              # it waits for another one
        threading.Timer(.15, stop.set).start()
        t = time.monotonic()
        with pytest.raises(A.Ended):
            A.ask(b.h, {}, stop=stop)
        assert time.monotonic() - t < 3
    real = A._Period

    def slow(c, *a):                                          # it reads: the file's next step finds the flag
        threading.Timer(.15, stop.set).start()
        c.execute("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT COUNT(*) FROM n").fetchone()
    monkeypatch.setattr(A, "_Period", slow)
    stop.clear()
    t = time.monotonic()
    with pytest.raises(A.Ended):
        A.ask(b.h, {}, stop=stop)
    assert time.monotonic() - t < 5
    monkeypatch.setattr(A, "_Period", real)
    assert b.ask()["rows"] and A._queue.acquire(blocking=False)
    A._queue.release()


def test_the_router_looks_whether_the_page_is_still_there(b, made, monkeypatch):
    """The route itself: a caller that goes away while it is answered."""
    monkeypatch.setattr(A, "LOOK_S", .02)
    seen = []

    def answer(svc, given, stop=None, **more):
        seen.append(stop.wait(5))
        raise A.Ended("nobody")
    monkeypatch.setattr(A, "answer", answer)
    sent, asked = [], []

    async def receive():
        asked.append(1)
        return {"type": "http.request", "body": b"", "more_body": False} if len(asked) == 1 else {"type": "http.disconnect"}

    async def send(m):
        sent.append(m)
    scope = {"type": "http", "http_version": "1.1", "method": "GET", "path": ASK, "raw_path": ASK.encode(), "query_string": b"q=cache", "root_path": "",
             "scheme": "http", "headers": [], "client": ("testclient", 1), "server": ("testserver", 80), "app": b.client.app}
    app = FastAPI()
    app.state.services = b.svc
    app.include_router(A.router)
    asyncio.run(app({**scope, "app": app}, receive, send))
    assert seen == [True] and sent[0]["status"] == 503


def test_it_can_only_read(box):                               # noqa: F811
    box.sample()
    box.copy()
    with A._reader(box.h.path) as c, pytest.raises(sqlite3.OperationalError, match="readonly"):
        c.execute("DELETE FROM calls")
    before = (len(box.calls()), box.rows("SELECT * FROM days"))
    for q in A.QUESTIONS:
        assert A.ask(box.h, {"q": q})["state"] == "ok"
    assert (len(box.calls()), box.rows("SELECT * FROM days")) == before
    box.sample("r2", ago=30)                                  # ... and while a question is open, the copy goes on
    with A._reader(box.h.path) as c:
        c.execute("SELECT COUNT(*) FROM calls").fetchone()
        box.copy()
    assert len(box.calls()) == 2


# ----------------------------------------------------------------------- off, empty, damaged

def test_without_a_file_or_switched_off_it_says_so(box):      # noqa: F811
    box.cfg = HistoryConfig(enabled=False)
    a = A.ask(box.h, {})
    assert (a["state"], a["enabled"], a["rows"]) == ("none", False, []) and not (box.folder / H.NAME).exists()
    box.cfg = HistoryConfig()
    box.copy()
    assert A.ask(box.h, {})["state"] == "empty"
    box.sample()
    box.copy()
    box.h.close()                                             # (switched off and started again: nobody else has it open)
    box.cfg = HistoryConfig(enabled=False)
    a = A.ask(box.h, {})
    assert a["state"] == "ok" and len(a["rows"]) == 1 and a["notes"][0].startswith("The history is switched off")


def test_a_damaged_file_is_said(box):                         # noqa: F811
    (box.folder / H.NAME).write_bytes(b"this is no database " * 500)
    with pytest.raises(A.NotNow, match="docs/HISTORY.md"):
        A.ask(box.h, {})


# ---------------------------------------------------------------------------------- download

def test_the_download_holds_the_same_lines(b, made):
    b.one(950, 2, persona="=1+1")
    b.copy(settle=0)
    a = b.ask(q="tokens", days=30, by="persona")
    r = b.client.get(ASK + ".csv", params={"q": "tokens", "days": 30, "by": "persona"})
    assert r.headers["content-type"].startswith("text/csv") and "foundry-history-tokens.csv" in r.headers["content-disposition"]
    got = list(csv.DictReader(io.StringIO(r.text)))
    assert [int(x["new"]) for x in got] == [x["new"] for x in a["rows"]]
    assert "'=1+1" in [x["persona"] for x in got] and got[0]["price"] == ""            # not known = empty, never 0
    days = list(csv.DictReader(io.StringIO(b.client.get(ASK + ".csv", params={"q": "tokens", "days": 30, "by": "persona", "what": "days"}).text)))
    assert sum(int(x["new"] or 0) for x in days) == a["total"]["new"]
    two = list(csv.DictReader(io.StringIO(b.client.get(ASK + ".csv", params={"q": "sprint", "days": 7, "compare": "before"}).text)))
    assert set(two[0]) == {"sprint", "new_before", "new", "hours_before", "hours", "price_before", "price", "price_covers_pct_before", "price_covers_pct"}
    assert b.client.get(ASK + ".csv", params={"what": "all"}).status_code == 400
    sprint = list(csv.DictReader(io.StringIO(b.client.get(ASK + ".csv", params={"q": "sprint", "days": 30, "what": "days"}).text)))
    assert {x["sprint"] for x in sprint} <= {"game / S-1", "game / S-2"} and sprint


# ------------------------------------------------------------------------------------ for whom

def _refused(r):
    assert r.status_code in (401, 403), r.text
    return r.text


def test_only_an_admin_gets_an_answer(b, made, cc):           # noqa: F811
    svc, c = b.svc, b.client
    svc.config_store.save(lambda raw: raw.update(clients=list(raw.get("clients") or []) + [
        k.model_dump(exclude_defaults=True) for k in (ClientConfig(name="head", key=HEAD_KEY, scopes=["admin"]),
                                                      ClientConfig(name="some", key=SOME_KEY, scopes=["admin"], projects=["game"]))]))
    key = lambda k: {"authorization": f"Bearer {k}"}                                       # noqa: E731
    for protect in (False, True):
        svc.config_store.save(lambda raw: raw.setdefault("client_auth", {}).update(protect_admin=protect))
        assert c.get(ASK, headers=key(HEAD_KEY)).status_code == 200
        for path in (ASK, ASK + ".csv", ASK + "?q=nonsense"):
            for k in (COORD_KEY, SOME_KEY, "fnd_nobody_has_this_one"):
                text = _refused(c.get(path, headers=key(k)))
                assert "opus" not in text and "game" not in text and "history" not in text.lower(), text
    assert c.get(ASK, headers=key(COORD_KEY)).status_code == 403
    _refused(c.get(ASK))                                       # (protected: nobody without a key)


def test_a_user_who_is_no_admin_gets_nothing(env):             # noqa: F811
    c = env["c"]
    _admin(env)
    _admin(env, "jane", "user")
    _on(env, allow_http_login=True)
    assert _login(c, "jane").status_code == 200
    assert "admin" in _refused(c.get(ASK)) and _refused(c.get(ASK + ".csv"))
    c.cookies.clear()
    assert _login(c).status_code == 200
    assert c.get(ASK).status_code == 200


# --------------------------------------------------------------------------------- the chat

def test_the_admins_chat_answers_the_same_and_an_operators_does_not(b, made, chat):       # noqa: F811
    eng, seen = chat.eng, []
    real = eng._execute

    async def watch(c, ctx, uid):
        seen.append(await real(c, ctx, uid))
        return seen[-1]
    eng._execute = watch
    chat("what used up the week?", reply("", [call("history", question="tokens", days=30, by="persona"),
                                              call("admin_get", "c2", path=ASK), call("admin_get", "c3", path=ASK + "?q=cache")]), reply("no"))
    assert not [r for r in seen if r["ok"] and (r["tool"] == "history" or "ask" in json.dumps(r["call"]))]
    assert "opus" not in json.dumps(seen)
    b.svc.config_store.save(lambda raw: raw.update(clients=list(raw.get("clients") or []) + [
        ClientConfig(name="head", key=HEAD_KEY, scopes=["admin"]).model_dump(exclude_defaults=True)]))
    chat.h.update(login(b.client, HEAD_KEY))
    seen.clear()
    for q in A.QUESTIONS:
        chat("go on", reply("", [call("history", question=q, days=30, compare=True)]), reply("there"))
    assert [r["ok"] for r in seen] == [True] * 5 and all(len(json.dumps(r["result"])) < 3000 for r in seen)
    page = b.ask(q="tokens", days=30, compare="before")
    got = seen[1]["result"]
    assert [(r["name"], r["new"]) for r in got["rows"]] == [(r["name"], r["new"]) for r in page["rows"]]
    assert got["notes"] and got["null"] == "not known, never 0"
    seen.clear()
    chat("wrong", reply("", [call("history", question="tokens", **{"from": "never"})]), reply("no"))
    assert not seen


def test_it_is_not_offered_at_the_owners_door(b):
    from foundry_router import owner_door
    assert "history" in b.svc.chat.tools and "history" not in [t.name for t in owner_door.offered(b.svc.chat)]


# --------------------------------------------------------------------------------- the page

node = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")


def _js(tmp_path, body):
    s = _scripts()[0]
    cut = lambda a, z: s[s.index(a):s.index(z, s.index(a))]                                # noqa: E731
    code = ('const ESC = {"&": "&amp;", "<": "&lt;", ">": "&gt;", \'"\': "&quot;"};\nconst esc = v => String(v ?? "").replace(/[&<>"]/g, c => ESC[c]);\n'
            'const document = {documentElement: {dataset: {theme: "dark"}}, body: {}, getElementById: () => null}; const getComputedStyle = () => ({getPropertyValue: () => ""});\n'
            'const HEARS = [], window = {addEventListener: (t, f) => HEARS.push(f)}; const location = {hash: ""}; const _hashTab = () => location.hash.slice(1).split("/")[0]; let current = "";\n'
            + cut("function _css(", "// Scatter") + cut("const _money = ", "// Turn-assist") + cut("function fleetAgo(", "const FLEET_TUNNEL")
            + cut("/*history-page-start*/", "/*history-page-end*/") + body)
    f = tmp_path / "h.js"
    f.write_text(code, encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:3000]
    return json.loads(r.stdout.strip().splitlines()[-1])


@node
def test_the_page_draws_every_answer(b, made, tmp_path):
    b.one(970, 2, persona='<img src=x>"', conn="silent", model="mute", hit=0)
    b.copy(settle=0)
    asks = [{"q": q, "days": "30"} for q in A.QUESTIONS] + [{"q": q, "days": "7", "compare": "before"} for q in A.QUESTIONS] + [{"q": "cache", "by": "persona", "days": "30"}]
    got = _js(tmp_path, "const A = %s;\nconsole.log(JSON.stringify(A.map(([a, s]) => histAnswer(a, {by: a.by, ...s}) + histControls({by: a.by, ...s}))));" % json.dumps(
        [[b.client.get(ASK, params=s).json(), s] for s in asks]))
    for html, s in zip(got, asks):
        assert "undefined" not in html and "NaN" not in html and "<img" not in html and "null" not in html, s
        assert "What to know about these figures" in html and "<svg" in html and 'href="#History/q=' in html, s
        assert ("change</th>" in html) == ("compare" in s)
    assert "not known" in got[0] and "never reported a cache" in got[0] and "List price (estimate)" in got[1]
    assert "&lt;img src=x&gt;" in got[-1]


@node
def test_the_address_holds_the_question(tmp_path):
    got = _js(tmp_path, r"""
const s = histParse("#History/q=tokens&by=model&from=2027-01-01&to=2027-01-07&model=a%2Fb+c%3A1&evil=1");
console.log(JSON.stringify([s, histParse(histPath(s)), histParse("#History"), histParse("#History/q=nope&by=nope"), histParse(histOther({q: "cache", by: "conn", days: "30", conn: "x"}, "tokens")),
  histParse(histOther({q: "cache", by: "conn", days: "90"}, "tokens")).days, histChange(80, 60, "pct"), histChange(200, 300, "tok"), histChange(null, 3, "n"), histText(null, "tok"), histText(0, "tok")]));""")
    assert got[0] == got[1] == {"q": "tokens", "by": "model", "from": "2027-01-01", "to": "2027-01-07", "model": "a/b c:1"}
    assert got[2] == got[3] == {"q": "cache", "by": "conn", "days": "30"}
    assert got[4] == {"q": "tokens", "by": "sprint", "days": "7", "conn": "x"} and got[5] == "90"
    assert got[6:] == ["−20 points", "+50%", "", "not known", "0"]


@node
def test_switched_off_the_page_says_how_to_switch_it_on(box, tmp_path):                  # noqa: F811
    box.cfg = HistoryConfig(enabled=False)
    off = A.ask(box.h, {})
    box.cfg = HistoryConfig()
    html = _js(tmp_path, f"console.log(JSON.stringify([{json.dumps(off)}, {json.dumps(A.ask(box.h, {}))}].map(a => histAnswer(a, {{q: 'cache'}}))));")
    assert "switched off" in html[0] and "Keep a history" in html[0] and "goTab('Data')" in html[0]
    assert "switched on, and nothing is in it yet" in html[1]


@node
def test_the_other_charts_draw_as_before(tmp_path):
    got = _js(tmp_path, r"""
const rows = [{ts: "2027-01-01T00:00:00Z", v: 5}, {ts: "2027-01-02T00:00:00Z", v: null}, {ts: "2027-01-03T00:00:00Z", v: 1500}], defs = [{key: "v", color: "#111", label: "v"}];
const plain = lineChart(rows, defs, {yUnit: "ms"}), marked = lineChart(rows, defs, {yUnit: "ms", marks: {1: ["a <change>"]}});
console.log(JSON.stringify([plain === lineChart(rows, defs, {yUnit: "ms", label: _tsLabel, num: v => _num(v, "ms")}), plain.includes("stroke-dasharray"), marked.includes('stroke-dasharray="2 4"'),
  marked.includes("a &lt;change&gt;"), plain.includes("1.5s"), plain.includes("not reported")]));""")
    assert got == [True, False, True, True, True, True]


# the page in a stand-in: the elements by their id, an address that tells its listeners, a router that answers when it is told to
PAGE = r"""
const ELS = {}, TIMERS = [], ASKED = [], turn = () => new Promise(r => setImmediate(r));
const $ = s => { if (/^#hist-(from|to|bf|bt)$/.test(s) && !histParse(location.hash)[{from: "from", to: "to", bf: "before_from", bt: "before_to"}[s.slice(6)]]) return null;
  return ELS[s] = ELS[s] || {id: s.slice(1), value: "", textContent: "", innerHTML: "", isConnected: true, style: {}, contains: () => false, setAttribute() {}, removeAttribute() {}, querySelectorAll: () => [],
    querySelector(q) { return q === "[data-hagain]" && this.innerHTML.includes("data-hagain") ? this.again = this.again || {} : null; }}; };
const wrapTables = () => {}, _downloadAdmin = () => {};
globalThis.setTimeout = (f, ms) => { TIMERS.push({f, ms}); return TIMERS.length; }; globalThis.clearTimeout = n => { if (TIMERS[n - 1]) TIMERS[n - 1].f = () => {}; };
const later = ms => { for (const t of TIMERS.splice(0)) if (t.ms <= ms) t.f(); else TIMERS.push(t); };
const api = (path, o) => new Promise((yes, no) => { const x = {path, signal: o.signal, yes, no}; ASKED.push(x); o.signal.addEventListener("abort", () => no(new Error("aborted"))); });
const tell = async () => { if (current !== _hashTab()) { current = _hashTab(); histEnd(); if (current === "History") tabHistory(); } HEARS.forEach(f => f()); await turn(); await turn(); };
let HASH = ""; Object.defineProperty(location, "hash", {get: () => HASH, set: v => { HASH = v; GOES.push(v); }}); const GOES = [];
const go = async v => { location.hash = v; await tell(); };
const out = () => $("#hist-out").innerHTML, busy = () => $("#hist-busy").textContent;
const NONE = {state: "none", enabled: false};
(async () => {
%s
})().catch(e => { console.error(e.stack); process.exit(1); });
"""


@node
def test_one_question_at_a_time_runs_for_the_page_and_it_ends_with_it(tmp_path):
    got = _js(tmp_path, PAGE % r"""
await go("#History/q=cache"); const first = ASKED.length;                // from another page: asked once, not twice
await go("#History/q=speed"); const second = [ASKED.length, ASKED[0].signal.aborted, ASKED[1].signal.aborted];
ASKED[1].yes(NONE); await turn(); await turn(); const shown = out().includes("No history yet"), after = ASKED[1].signal.aborted;
await go("#History/q=errors"); await go("#Cost"); const left = [ASKED[2].signal.aborted, out().includes("aborted")];
await go("#History/q=errors"); console.log(JSON.stringify({first, second, shown, after, left, again: ASKED.length}));""")
    assert got == {"first": 1, "second": [2, True, False], "shown": True, "after": False, "left": [True, False], "again": 4}


@node
def test_a_slow_answer_says_so_and_a_time_limit_offers_a_shorter_period(tmp_path):
    got = _js(tmp_path, PAGE % r"""
const fail = (code, text) => Object.assign(new Error(text), {status: 503, body: {code}}), end = async e => { ASKED.at(-1).no(e); await turn(); await turn(); };
await go("#History/q=speed&days=90&model=m"); later(2900); const early = busy(); later(3100); const slow = busy();
await end(fail("too_long", "this took <longer>")); const long = out(), quiet = busy();
$("#hist-out").again.onclick(); await turn(); const again = ASKED.length;
await end(fail("not_now", "another question")); const other = out();
await go("#History/q=speed&days=7"); const fresh = busy(); await end(fail("too_long", "x")); const week = out();
await go("#History/q=speed&from=2027-01-01&to=2027-01-20&before_from=2026-12-01&before_to=2026-12-20"); await end(fail("too_long", "x")); const own = out();
await go("#History/q=speed&days=-1"); await end(fail("bad_question", "wrong")); const bad = out();
console.log(JSON.stringify({early, slow, long, quiet, again, other, fresh, week, own, bad}));""")
    assert got["early"] == got["quiet"] == got["fresh"] == "" and "Still working" in got["slow"] and "leave this page" in got["slow"]
    links = lambda h: re.findall(r'href="([^"]*)"', h)                                     # noqa: E731
    assert links(got["long"]) == [f"#History/q=speed&amp;by=route&amp;days={d}&amp;model=m" for d in (30, 14, 7)]
    assert "longer" in got["long"] and "<longer>" not in got["long"] and "Try again" in got["long"] and got["again"] == 2
    assert "Try again" in got["other"] and not links(got["other"]) and "Try again" in got["week"] and not links(got["week"])
    assert links(got["own"]) == [f"#History/q=speed&amp;by=route&amp;days={d}&amp;compare=before" for d in (14, 7)]
    assert '<p style="margin:0 0 8px">Wrong.</p>' in got["bad"] and "Try again" not in got["bad"]


@node
def test_a_day_can_be_typed(tmp_path):
    got = _js(tmp_path, PAGE % r"""
const START = "#History/q=cache&by=conn&from=2027-01-15&to=2027-01-20"; await go(START); GOES.length = 0;
const from = $("#hist-from"), type = (...days) => { for (const d of days) { from.onkeydown({key: "2"}); from.value = d; from.onchange(); } }, seen = [];
type("2027-12-15", "0002-12-20", "0020-12-20", "0202-12-20", "2026-12-20"); seen.push(GOES.length);
from.onkeydown({key: "Enter"}); seen.push(GOES.splice(0)); HASH = START;
type("2026-12-21"); from.onblur(); seen.push(GOES.length); later(300); seen.push(GOES.splice(0)); HASH = START;
from.value = "2026-12-22"; from.onchange(); seen.push(GOES.splice(0)); HASH = START;       // picked in the calendar
type("0002-12-20"); from.onkeydown({key: "Enter"}); from.value = ""; from.onchange(); seen.push(GOES.length, from.value);
await go(START); GOES.length = 0; type("2026-12-23"); $("#hist-by").value = "model"; $("#hist-by").onchange(); seen.push(GOES);      // another control takes the typed day along
console.log(JSON.stringify(seen));""")
    day = lambda d, by="conn": [f"#History/q=cache&by={by}&from={d}&to=2027-01-20"]        # noqa: E731
    assert got[0] == 0 and got[1] == day("2026-12-20")
    assert got[2] == 0 and got[3] == day("2026-12-21") and got[4] == day("2026-12-22")
    assert got[5:7] == [0, "2027-01-15"]
    assert got[7] == day("2026-12-23", "model")


def test_the_page_is_in_the_menu():
    s = _scripts()[0]
    assert '"Cost", "History", "Scoreboard"' in s and "tabHistory," in s and "  History: \"Ready questions" in s


# ---------------------------------------------------------------------------- the dashboard's card

CARD = {"state": "ok", "enabled": True, "days": ["2027-01-01", "2027-01-02", "2027-01-03", "2027-01-04", "2027-01-05"], "groups": 3,
        "rows": [{"name": "cloud <1>", "share": 81.4}, {"name": "second", "share": 0}, {"name": "box", "share": None}],
        "low": [{"day": "2027-01-04", "name": "cloud <1>", "share": 30, "usual": 82}],
        "charts": [{"series": [{"name": "cloud <1>", "values": [80, 90, None, 30, None]}, {"name": "second", "values": [None, 0, 0, 0, 0]}]}]}


def _card(tmp_path, *answers):
    return run(tmp_path, "const A = %s; out(A.map(x => D.bodyHtml('cache', d, D.state(), [], x === 0 ? {} : {cache: x})));" % json.dumps(
        [a if a == 0 or "err" in a else {"d": a, "at": 5000, "err": ""} for a in answers]))


@node
def test_the_card_draws_a_gap_as_a_gap_and_a_zero_as_a_zero(tmp_path):
    (html,) = _card(tmp_path, CARD)
    one, two = html.split("<svg")[1:]
    assert one.count("<path") == 1 and one.count("<polyline") == 2        # two days in a row, and one that stands alone
    assert 'points="0.0,10.0 75.0,6.5"' in one and 'points="225.0,27.5 225.1,27.5"' in one
    assert two.count("<polyline") == 1 and 'points="75.0,38.0 150.0,38.0 225.0,38.0 300.0,38.0"' in two
    text = re.sub(r"<[^>]+>", " ", html)
    assert "81%" in text and "30% on 2027-01-04" in text and "0% today" in text and "1 low day" in text
    assert "No cache figure from box." in text and "cloud &lt;1&gt;" in html and "<1>" not in html
    assert "days that have no figure" in one.split(">")[0] and "no figure" not in two.split(">")[0]


@node
def test_the_card_says_what_is_missing(tmp_path):
    none = {"state": "none", "enabled": False}
    rows = [{"name": f"c{i}", "share": 50} for i in range(9)]
    many = {**CARD, "groups": 109, "rows": rows, "low": [], "charts": [{"series": [{"name": f"c{i}", "values": [50] * 5} for i in range(6)]}]}
    first, off, fresh, stopped, mute, quiet, lost, old, more = _card(
        tmp_path, 0, none, {**none, "state": "empty", "enabled": True}, {**CARD, "enabled": False},
        {**CARD, "rows": CARD["rows"][2:], "charts": [{"series": []}]}, {**CARD, "rows": [], "charts": [{"series": []}]},
        {"d": None, "at": 5000, "err": "too <slow>"}, {"d": CARD, "at": 5000, "err": "too slow"}, many)
    assert "Asking the history" in first
    assert "switched off" in off and "Logs, Data, History file" in off and 'href="#Data"' in off and "<svg" not in off
    assert "nothing is in it yet" in fresh and "nothing new is added" in stopped and "<svg" in stopped
    assert "No connection reported a cache" in mute and "No calls in these days" in quiet
    assert "Could not be read: too &lt;slow&gt;" in lost and "<svg" not in lost
    assert "Not read since" in old and "<svg" in old
    assert 'data-more="103">and 103 more connections' in more
    assert not [x for x in (first, off, fresh, stopped, mute, quiet, lost, old, more) if "undefined" in x or "NaN" in x or "cannot show" in x]


@node
def test_the_card_draws_the_real_answer(b, made, tmp_path):
    (html,) = _card(tmp_path, b.ask(q="cache", days=30))
    assert html.count("<svg") == 2 and ">cloud</span>" in html and ">box</span>" in html and "NaN" not in html


@node
def test_the_card_is_in_no_layout_until_it_is_added(tmp_path):
    looks = json.dumps(str(JS.with_name("dash_looks.js")))
    out = run(tmp_path, f"require({looks});" + """
const S = D.state(), has = l => [l, D.tallOf(l)].some(x => x.panels.some(p => p[0] === "cache")), on = D.act(S, "panel:cache"), T = D.act({...S, tall: true}, "panel:cache");
out({ready: Object.keys(D.LOOKS).flatMap(k => Object.keys(D.READY).filter(r => has(D.READY[r](k)))), all: has(D.act(S, "all").lay), old: D.known({panels: [["log", 3, 2]]}).panels,
  listed: D.customHtml(D.act(S, "edit"), [], d, {}).includes('data-do="panel:cache"'), on: on.lay.panels.at(-1), tall: T.lay.tall.panels.at(-1), wide: has(T.lay),
  sized: D.act(on, "size:cache:8:5").lay.panels.at(-1), stays: D.known(D.act(on, "all").lay).panels.at(-1), narrow: D.widthAt("cache", 3, 700, 12), more: D.moreHtml("cache", 4),
  asks: [S, on, D.act(on, "mini:cache")].map(x => D.HOME.asks(x).length)});
""")
    assert out["ready"] == [] and not out["all"] and not out["wide"] and out["old"] == [["log", 3, 0]] and out["listed"]
    assert out["on"] == ["cache", 4, 0] and out["tall"] == ["cache", 6, 0] and out["sized"] == ["cache", 8, 5] and out["stays"] == ["cache", 4, 0]
    assert out["narrow"] >= 4 and 'href="#History/q=cache"' in out["more"] and "4 more" in out["more"]
    assert out["asks"] == [0, 1, 0]                       # nobody is asked for a card that is not to be seen


@node
def test_the_dashboard_asks_the_history_seldom_and_ends_it_when_it_is_left(tmp_path):
    out = open_page(tmp_path, """
let give; const was = P.answer, seen = []; P.answer = (p, o) => p.startsWith("history/") ? (seen.push(o), give(p)) : was(p, o);
const asked = () => P.calls.filter(c => c[0].startsWith("history/")).map(c => c[0]), text = () => P.main.querySelector(".p-cache").textContent, res = [asked().length];
await P.tick(10000); res.push(asked().length);
give = () => { throw new Error("too slow"); };
await P.press("edit"); if (!P.btn("panel:cache")) await P.press("fold:panels"); await P.press("panel:cache"); await P.tick(4000); res.push(asked(), text().includes("Could not be read: too slow"));
await P.tick(200000); res.push(asked().length); give = () => (CARD); await P.tick(110000); res.push(asked().length, text().includes("81%"));
await P.tick(1200000); res.push(asked().length); give = () => new Promise(() => {}); await P.tick(620000); res.push(asked().length);
const ends = seen.map(o => o.signal.aborted); D.unmount(); res.push(ends.some(x => x), seen.at(-1).signal.aborted); out(res);
""".replace("CARD", json.dumps(CARD)))
    assert out[:4] == [0, 0, ["history/ask?q=cache&days=30"], True]
    assert out[4:7] == [1, 2, True] and out[7:9] == [2, 3] and out[9:] == [False, True]


def test_a_layout_with_the_card_is_kept_and_an_older_release_can_still_read_it(client):
    url = "/admin/api/dash/layouts"
    lay = {"panels": [["cache", 5, 4], ["log", 3, 0]], "mini": ["cache"], "tall": {"panels": [["cache", 6, 0]], "mini": []}, "gone": [], "off": [],
           "compact": False, "wall": False}
    assert client.post(url, json={"name": "Mine", "layout": lay}).status_code == 200
    assert client.get(url).json()["layouts"][0]["layout"] == lay
    was = json.loads(client.app.state.services.db.kv_get(store.LAYOUTS_KEY))["Mine"]["layout"]
    assert was["panels"] == [["log", 3, 2]] and was["mini"] == []
