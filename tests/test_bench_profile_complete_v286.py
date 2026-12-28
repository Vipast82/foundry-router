"""v0.181.286: a report card says whether it is the whole benchmark.

qwen3.8-flash's profile 15 ran the 13 suites built when it started; tally and
the seven usefulness suites were built while it ran, and four of its suites
were rebuilt, so its card was neither complete nor current - and said nothing.
A card now lists the built suites it never ran and the ones it ran on an older
version, offers to run just those into itself, and two cards whose composites
average different versions of a suite are not ranked.
"""
import json
from pathlib import Path

import foundry_router
from foundry_router import bench, benchprofile as bp
from tests.test_bench_ladder_v245 import FLASH, SONNET, _suite, _svc


def _profile(svc, model, suites, status="done"):
    """A profile of `model` with one finished run of each suite, at the
    version built now."""
    db = svc.db
    db.execute("INSERT INTO bench_profiles (ts, model, label, suites, repeats, status) "
               "VALUES (datetime('now'),?,'',?,1,?)", (model, json.dumps(list(suites)), status))
    pid = db.query_one("SELECT MAX(id) AS id FROM bench_profiles")["id"]
    for s in suites:
        db.execute("INSERT INTO bench_runs (ts, suite, model, label, cases, scored, score, "
                   "seconds, status, profile_id, suite_hash) VALUES "
                   "(datetime('now'),?,?,'',10,10,80.0,1.0,'done',?,?)",
                   (s, model, pid, bench.suite_hash(svc, s)))
    return pid


def test_a_card_with_every_suite_at_its_current_version_is_complete(tmp_path):
    svc = _svc(tmp_path)
    for s in ("grounded", "tally", "guard"):
        _suite(svc, s)
    c = bp.build_card(svc, _profile(svc, FLASH, ["grounded", "tally", "guard"]))
    assert c["complete"] is True and c["not_run"] == [] and c["old"] == []
    assert all(p["current"] is True for p in c["parts"])
    assert "not the whole benchmark" not in c["note"]


def test_a_suite_built_after_the_profile_started_is_named(tmp_path):
    svc = _svc(tmp_path)
    for s in ("grounded", "guard"):
        _suite(svc, s)
    pid = _profile(svc, FLASH, ["grounded", "guard"])
    _suite(svc, "tally")                    # built while the profile ran
    _suite(svc, "agent")
    c = bp.build_card(svc, pid)
    assert c["complete"] is False
    # scored suites first, the unscored agent tasks last, as a profile runs them
    assert c["not_run"] == ["tally", "agent"]
    assert c["to_complete"] == ["tally", "agent"]
    assert "never ran tally, agent" in c["note"]
    assert "Complete this card" in c["note"]


def test_a_suite_rebuilt_since_is_old_and_rerun_by_completing(tmp_path):
    svc = _svc(tmp_path)
    for s in ("grounded", "codereason", "guard"):
        _suite(svc, s)
    pid = _profile(svc, FLASH, ["grounded", "codereason", "guard"])
    _suite(svc, "codereason", "v2")         # 44 cases became 119
    c = bp.build_card(svc, pid)
    assert c["old"] == ["codereason"] and c["not_run"] == []
    part = next(p for p in c["parts"] if p["suite"] == "codereason")
    assert part["current"] is False
    assert c["to_complete"] == ["codereason"]
    assert "ran codereason on an older version of the suite" in c["note"]


def test_a_suite_no_longer_built_is_neither_missing_nor_old(tmp_path):
    svc = _svc(tmp_path)
    _suite(svc, "guard")
    pid = _profile(svc, FLASH, ["guard"])
    svc.db.execute("INSERT INTO bench_runs (ts, suite, model, label, cases, scored, score, "
                   "seconds, status, profile_id, suite_hash) VALUES "
                   "(datetime('now'),'retired',?,'',10,10,50.0,1.0,'done',?,'abc')", (FLASH, pid))
    c = bp.build_card(svc, pid)
    assert c["complete"] is True
    assert next(p for p in c["parts"] if p["suite"] == "retired")["current"] is None


def test_without_a_suite_folder_the_card_claims_nothing(tmp_path):
    svc = _svc(tmp_path)
    pid = _profile(svc, FLASH, [])
    svc.capture = None                      # bench._dir cannot be read
    c = bp.build_card(svc, pid)
    assert c["complete"] is None and c["to_complete"] == []


def test_composites_over_different_versions_of_a_suite_are_not_ranked(tmp_path):
    svc = _svc(tmp_path)
    for s in ("grounded", "guard"):
        _suite(svc, s)
    a = _profile(svc, FLASH, ["grounded", "guard"])
    _suite(svc, "grounded", "v2")
    b = _profile(svc, SONNET, ["grounded", "guard"])
    out = bp.compare(svc, [a, b])
    assert out["same_suites"] is True and out["same_versions"] is False
    assert "grounded at different versions" in out["note"]
    # after completing the first card, the two are the same test again
    svc.db.execute("UPDATE bench_runs SET suite_hash=? WHERE profile_id=? AND suite='grounded'",
                   (bench.suite_hash(svc, "grounded"), a))
    out = bp.compare(svc, [a, b])
    assert out["same_versions"] is True and "different versions" not in out["note"]


def test_the_card_offers_to_complete_itself():
    page = (Path(foundry_router.__file__).parent / "ui" / "static" / "index.html"
            ).read_text(encoding="utf-8")
    card = page[page.index("function pfCard("):page.index("function pfRedo(")]
    assert "${pfWhole(c)}" in card and "rc-whole" in card
    whole = page[page.index("function pfWhole("):page.index("function pfRedo(")]
    assert "c.to_complete" in whole and 'class="act primary pf-complete"' in whole
    wire = page[page.index("function pfWireCards("):page.index("function pfCompare(")]
    assert '.querySelectorAll(".pf-complete")' in wire
    assert 'api("bench/profile/run"' in wire and "into: +b.dataset.id" in wire
