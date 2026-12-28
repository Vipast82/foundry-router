"""v0.181.285: the benchmark lab, readable.

The Benchmark tab was one long scroll whose Local ladder printed every persona
as sentences. Now five views (Standings, Personas, Report cards, Suites, Runs).
Standings ranks every model measured, with a best pick per kind of work, from
benchladder.standings; Personas turns the ladder into one card per distinct
answer. These tests cover the ranking rules and that the page keeps every
control it had.
"""
import re
from pathlib import Path

import foundry_router
from foundry_router import benchladder as bl
from foundry_router.benchcard import SUITE_NAMES
from tests.test_bench_ladder_v245 import BRAIN, FLASH, SONNET, _run, _suite, _svc

SUITES = ("grounded", "tally", "guard", "codereason")


def _board(tmp_path, scores, **cfg):
    """scores: {model: {suite: score}}; every suite in SUITES is built."""
    svc = _svc(tmp_path, **cfg)
    for s in SUITES:
        _suite(svc, s)
    for m, by in scores.items():
        for s, v in by.items():
            _run(svc, s, m, {"easy": [v]})
    return svc, bl.standings(svc, bl.evidence(svc))


def _row(board, model):
    return next(r for r in board["models"] if r["model"] == model)


def test_every_model_ranked_with_the_best_and_the_best_local(tmp_path):
    _, b = _board(tmp_path, {SONNET: dict.fromkeys(SUITES, 90.0),
                             FLASH: dict.fromkeys(SUITES, 80.0)})
    assert [r["model"] for r in b["models"]] == [SONNET, FLASH]
    son, fl = _row(b, SONNET), _row(b, FLASH)
    assert son["local"] is False and fl["local"] is True
    assert son["overall"] == 90.0 and fl["overall"] == 80.0
    assert son["measured"] == son["total"] == 4
    best = b["best"]["overall"]
    assert best["provisional"] is False and best["candidates"] == 2
    assert best["top"]["model"] == SONNET and best["top_local"]["model"] == FLASH
    # ten points apart: more than one run's noise
    assert best["top"]["within_noise"] is False
    assert fl["suites"]["grounded"]["passes"] is True


def test_a_gap_inside_one_runs_noise_is_called_a_tie(tmp_path):
    _, b = _board(tmp_path, {SONNET: dict.fromkeys(SUITES, 90.0),
                             FLASH: dict.fromkeys(SUITES, 87.0)})
    top = b["best"]["overall"]["top"]
    assert top["model"] == SONNET and top["runner_up"] == FLASH
    assert top["within_noise"] is True and b["noise"] == bl.NOISE


def test_one_high_score_on_one_suite_does_not_top_the_board(tmp_path):
    # the brain lane ran one suite and scored 99 on it; it must not rank above
    # models that ran every suite, nor be the best overall
    _, b = _board(tmp_path, {SONNET: dict.fromkeys(SUITES, 85.0),
                             FLASH: dict.fromkeys(SUITES, 80.0),
                             BRAIN: {"grounded": 99.0}})
    assert [r["model"] for r in b["models"]] == [SONNET, FLASH, BRAIN]
    assert _row(b, BRAIN)["measured"] == 1
    assert b["best"]["overall"]["top"]["model"] == SONNET
    assert b["best"]["overall"]["candidates"] == 2


def test_with_nobody_covering_it_the_leader_so_far_is_provisional(tmp_path):
    _, b = _board(tmp_path, {BRAIN: {"grounded": 99.0}, FLASH: {"tally": 60.0}})
    best = b["best"]["overall"]
    assert best["provisional"] is True and best["candidates"] == 0
    assert best["top"]["model"] == BRAIN
    assert (best["top"]["measured"], best["top"]["total"]) == (1, 4)


def test_categories_need_every_suite_of_their_kind(tmp_path):
    # general_chat over the built suites is grounded, tally, guard
    _, b = _board(tmp_path, {FLASH: dict.fromkeys(SUITES, 80.0),
                             SONNET: {"grounded": 95.0, "tally": 95.0}})
    assert b["categories"]["general_chat"]["suites"] == ["grounded", "tally", "guard"]
    fl, son = _row(b, FLASH)["categories"]["general_chat"], _row(b, SONNET)["categories"]["general_chat"]
    assert fl["complete"] is True and son["complete"] is False
    assert (son["measured"], son["total"]) == (2, 3)
    # Sonnet scores higher on what it ran, but only Flash ran all of it
    assert b["best"]["general_chat"]["top"]["model"] == FLASH


def test_a_suite_weighted_zero_is_shown_and_not_counted(tmp_path):
    _, b = _board(tmp_path, {FLASH: {"grounded": 90.0, "tally": 10.0, "guard": 90.0,
                                     "codereason": 90.0}},
                  suite_weights={"tally": 0})
    assert "tally" not in b["scored"] and b["weights"]["tally"] == 0
    r = _row(b, FLASH)
    assert r["overall"] == 90.0 and r["total"] == 3
    assert r["suites"]["tally"]["score"] == 10.0


def test_a_run_on_an_older_suite_is_stale_not_a_score(tmp_path):
    svc = _svc(tmp_path)
    old = _suite(svc, "grounded", "v1")
    _run(svc, "grounded", FLASH, {"easy": [80.0]}, h=old)
    _suite(svc, "grounded", "v2")
    b = bl.standings(svc, bl.evidence(svc))
    r = _row(b, FLASH)
    assert r["stale"] == ["grounded"] and "grounded" not in r["suites"]
    assert r["local"] is True and r["backend"] == "strata"


def test_the_ladder_report_carries_the_standings(tmp_path):
    svc, _ = _board(tmp_path, {FLASH: dict.fromkeys(SUITES, 80.0)})
    d = bl.report(svc)
    assert d["standings"]["models"][0]["model"] == FLASH
    assert d["titles"]["tally"] == SUITE_NAMES["tally"]


# ---- the page ---------------------------------------------------------------

def _page():
    return (Path(foundry_router.__file__).parent / "ui" / "static" / "index.html"
            ).read_text(encoding="utf-8")


def _tab(page):
    a = page.index("async function tabBench(")
    return page[a:page.index("\nasync function ", a + 10)]


def test_five_views_in_one_strip_and_each_view_a_section():
    page = _page()
    tab = _tab(page)
    views = ["standings", "personas", "cards", "suites", "runs"]
    strip = tab[tab.index('class="bx-nav"'):tab.index('<section class="bx-view"')]
    assert re.findall(r'data-view="(\w+)"', strip) == views
    assert re.findall(r'<section class="bx-view" data-view="(\w+)"', tab) == views
    # the strip is not a <nav>: the sidebar's nav style would stack it
    assert '<nav class="bx-nav"' not in tab
    order = ['id="sb-out"', 'id="ld-out"', 'id="dp-out"', 'id="pf-go"', 'id="bx-build-missing"',
             'id="suite-msg"', '<h2>Runs</h2>', 'id="bx-run-filter"', 'id="bench-detail"']
    at = [tab.index(x) for x in order]
    assert at == sorted(at)
    assert "bxWire();" in tab and "loadLadder();" in tab


def test_the_view_code_is_defined_before_the_tab():
    page = _page()
    t = page.index("async function tabBench(")
    for fn in ("function sbRender(", "function ldRender(", "function dpRender(",
               "function bxWire(", "function bxShow(", "async function bxOpenCard(",
               "async function loadLadder("):
        assert page.index(fn) < t, fn
    lad = page[page.index("async function loadLadder("):t]
    assert "sbRender(d);" in lad and "ldRender(d);" in lad


def test_every_suite_has_a_group_and_every_build_button_a_plate():
    page = _page()
    groups = page[page.index("const BX_GROUPS = ["):page.index("];", page.index("const BX_GROUPS = ["))]
    grouped = set(re.findall(r'"(\w+)"', groups))
    assert set(SUITE_NAMES) - {"agent"} <= grouped
    plate = page[page.index("const BX_PLATE = {"):page.index("};", page.index("const BX_PLATE = {"))]
    tab = _tab(page)
    ids = re.findall(r'"([\w-]+)": "\w+"', plate)
    assert len(ids) == 15
    for i in ids:
        assert f'id="{i}"' in tab, i


def test_the_lab_styles_exist_for_both_themes():
    page = _page()
    for sel in (".bx-nav", ".sb-best", ".sb-pick.prov", "table.sb", ".heat", ".dp-track",
                ".ld-card", ".ld-rung", ".ld-meter", ".suite p.clamp"):
        assert sel in page, sel
    # v0.181.301: --on-heat moved with the rest of the palette into the shared forge.css,
    # still set for both themes (dark text on the dark theme's status colours, white on light)
    forge = (Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "static"
             / "forge.css").read_text(encoding="utf-8")
    light = forge[forge.index(':root[data-theme="light"] {'):]
    assert re.search(r"--on-heat:\s*#", forge[:forge.index(':root[data-theme="light"] {')])
    assert re.search(r"--on-heat:\s*#", light[:light.index("\n}")])
    assert '<link rel="stylesheet" href="/ui/forge.css' in page
