"""Checks first in a Roblox game (docs/plans/CHECKS_FIRST_PLAN.md, part 2): what the kit's adapter
says a sprint's checks are, the acceptance lines as its duties read them, the sprint's row of the
test index, and the run of the new Lune specs that must fail before the build."""
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_coordinator import checks_first as CF
from foundry_coordinator.adapters.base import UNKNOWN
from foundry_coordinator.profile import Profile
from foundry_coordinator.projects.roblox import adapter as RA
from tests.coordinator.helpers import git

ROOT = Path(__file__).resolve().parents[2]
SPEC, NEG = "tests/lune/specs/Shop.spec.luau", "tests/lune/negative/ShopBroken.luau"
PLAN = f"""# CORE-2 — The shop — PLAN

**Tier:** B · **Depends on:** CORE-1

## Goal
Players buy things.

## Files this sprint may change
- `src/server/Services/ShopService.lua`
- `tests/checks/CORE_2_check.lua`
- `{SPEC}`
- `{NEG}`
- `tests/lune/specs/*.spec.luau`

## Acceptance lines (each = one `PASS:`/`FAIL:` line in tests/checks/CORE_2_check.lua)
1. C1 a sale takes the price once
2. C2 a sale with too little money is refused
- the shop closes with Escape

## Steps (tick)
- [ ] build it

## Stop conditions
- none
"""
ROW = """    {
        id = "ShopSale",
        file = "checks/CORE_2_check",
        vm = "server",
        steps = {
            "server.S.sale()",
        },
        designedFails = 1,
        notes = "a sale takes the price once",
        loader = "mounted",
    },
}

-- Named subsets"""


@pytest.fixture
def game(tmp_path):
    ws = tmp_path / "game"
    shutil.copytree(ROOT / "kits/roblox/template/tools/guard", ws / "tools/guard")
    (ws / "docs/progress").mkdir(parents=True)
    (ws / "tests/lune/specs").mkdir(parents=True)
    git(ws, "init", "-q", "-b", "main")
    (ws / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")       # as the kit's: the adapter imports tools/guard
    (ws / "docs/progress/CORE-2_PLAN.md").write_text(PLAN, encoding="utf-8")
    index = (ROOT / "kits/roblox/template/tests/RegressionIndex.lua").read_text(encoding="utf-8")
    assert index.count("}\n\n-- Named subsets") == 1                 # the kit's own file, one row more
    (ws / "tests/RegressionIndex.lua").write_text(index.replace("}\n\n-- Named subsets", ROW), encoding="utf-8")
    (ws / "tests/lune/specs/Old.spec.luau").write_text("-- was there before\n", encoding="utf-8")
    git(ws, "add", "-A")
    git(ws, "commit", "-q", "-m", "base")
    a = RA.RobloxGameAdapter(Profile(id="g", name="G", version="1", path="x", hash="x", workspace=str(ws),
                                    allowed_dirs=["src", "tests", "docs"], branch="main", remote="origin", raw={},
                                    closeout={"mode": "session"}), str(tmp_path / "state"))
    P = SimpleNamespace(adapter=a, profile=a.p, id="g")
    return ws, a, P


def test_the_acceptance_lines_and_their_labels(game):
    ws, a, P = game
    spec = a.describe("CORE-2")
    assert a.acceptance_lines(spec) == ["C1 a sale takes the price once",
                                        "C2 a sale with too little money is refused",
                                        "the shop closes with Escape"]
    assert CF.lines(P, spec) == [("C1", "C1 a sale takes the price once"),
                                 ("C2", "C2 a sale with too little money is refused"),
                                 ("L3", "the shop closes with Escape")]
    assert CF.plan_text(P, spec) == PLAN
    # a plan that takes itself out
    (ws / "docs/progress/CORE-2_PLAN.md").write_text(PLAN + "\nChecks first: no, a text change\n", encoding="utf-8")
    assert CF.OPT_OUT.search(CF.plan_text(P, a.describe("CORE-2"))).group(1).strip() == ", a text change"


def test_what_the_checks_session_may_edit_in_a_roblox_game(game, monkeypatch):
    ws, a, P = game
    spec = a.describe("CORE-2")
    assert a.checks_files(spec) == ["tests/checks/CORE_2_check.lua", SPEC, NEG, "tests/RegressionIndex.lua"]
    # a name that would be read as an option of the runner, or that climbs out, is no check file
    for bad in ("tests/lune/specs/--log=game.toml.spec.luau", "tests/lune/specs/../../../src/x.luau",
                "tests/lune/specs/a b.spec.luau", "tests/lune/specs/x.spec.luau\n", "tests/lune/negative/-n.luau"):
        assert not a._LUNE_CHECK.match(bad), bad
    from foundry_coordinator import automation
    monkeypatch.setattr(automation, "get", lambda P, key: ["docs/checks/{task}.md"] if key == "checks_first_files" else None)
    got = CF.files(P, spec)
    assert got == ["tests/checks/CORE_2_check.lua", SPEC, NEG, "tests/RegressionIndex.lua", "docs/checks/CORE-2.md"]
    # a pattern over every spec is the build's, not a check's
    assert not CF.is_check("tests/lune/specs/Other.spec.luau", got) and CF.is_check(SPEC, got)
    assert not CF.is_check("src/server/Services/ShopService.lua", got)
    assert "tests/RegressionIndex.lua" in a.checks_prompt(spec) and "must fail" in a.checks_prompt(spec)


def test_the_sprints_row_of_the_test_index(game):
    ws, a, P = game
    spec = a.describe("CORE-2")
    head = git(ws, "rev-parse", "HEAD")
    assert a.checks_index_row(spec, head) == {"id": "ShopSale", "expects": None, "fails": 1,
                                              "steps": ["server.S.sale()"]}
    p = ws / "tests/RegressionIndex.lua"
    p.write_text(p.read_text(encoding="utf-8").replace("        designedFails = 1,\n        notes = \"a sale",
                                                       "        expectPass = 3,\n        designedFails = 1,\n        notes = \"a sale"),
                 encoding="utf-8")
    git(ws, "commit", "-q", "-am", "CORE-2: its row")
    assert a.checks_index_row(spec, git(ws, "rev-parse", "HEAD"))["expects"] == 3
    assert a.checks_index_row(spec, head)["expects"] is None      # read at the commit asked for
    spec.task_id = "CORE-9"
    assert a.checks_index_row(spec, head) is None


def _lune(monkeypatch, a, text, rc=1, raises=None):
    """A stand-in for the Lune program: what its run prints."""
    seen = []
    a.cfg["lune"] = "lune"

    def run(argv, cwd=None, stdout=None, stderr=None, timeout=None, **kw):
        seen.append(list(argv))
        if raises:
            raise raises
        stdout.write(text)
        return subprocess.CompletedProcess(argv, rc, None, None)
    monkeypatch.setattr(RA.procjob, "run", run)
    return seen


def _add_checks(ws):
    for rel, body in ((SPEC, "-- C1 C2 L3\n"), (NEG, "-- negative\n"), ("tests/checks/CORE_2_check.lua", "-- C1 C2 L3 negative\n")):
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(body, encoding="utf-8")
    base = git(ws, "rev-parse", "HEAD")
    git(ws, "add", "-A")
    git(ws, "commit", "-q", "-m", "CORE-2: checks")
    return base, git(ws, "rev-parse", "HEAD")


def test_new_lune_specs_must_fail_before_the_build(game, monkeypatch):
    ws, a, P = game
    spec = a.describe("CORE-2")
    base, head = _add_checks(ws)
    mine = ["tests/checks/CORE_2_check.lua", SPEC, NEG]
    seen = _lune(monkeypatch, a, "FAIL: Shop :: C1 a sale takes the price once — ShopService is nil\n"
                                 "FAIL: Shop :: C2 refused — ShopService is nil\nLUNE 0/2 PASS\n")
    assert a.checks_red_first(spec, base, head, mine) == []                   # red, as it must be
    assert seen == [["lune", "run", "tests/lune/run.luau", "--", "Shop"]]     # only the new spec, by its name
    # a new spec may hold a test of what must stay as it is: one failing test is enough
    _lune(monkeypatch, a, "PASS: Shop :: old saves still load\n"
                          "FAIL: Shop :: C2 refused — nil\nPASS: Old :: was green before\nLUNE 2/3 PASS\n", rc=1)
    assert a.checks_red_first(spec, base, head, mine) == []
    # every test of the new spec passes: it tests nothing of this sprint. The runner's filter
    # also runs every spec whose name holds the word (ShopOffers): those are not blamed
    _lune(monkeypatch, a, "PASS: Shop :: C1 a sale takes the price once\nPASS: Shop :: C2 refused\n"
                          "FAIL: ShopOffers :: an old red one — x\nPASS: ShopOffers :: an old green one\nLUNE 3/4 PASS\n")
    [p] = a.checks_red_first(spec, base, head, mine)
    assert "every test of these new Lune specs passes before anything is built" in p and p.count("Shop") == 1
    assert "ShopOffers" not in p
    # a spec that was there before the checks session is not asked about; with no new spec nothing
    # is run, and the record must not say that something was
    seen = _lune(monkeypatch, a, "PASS: Old :: x\n")
    [row] = a.checks_red_first(spec, base, head, ["tests/lune/specs/Old.spec.luau", NEG])
    assert row.result == UNKNOWN and "added no Lune spec" in row.detail and seen == []


@pytest.mark.parametrize("how", ["no lune", "no line", "broke", "slot"])
def test_a_run_that_cannot_be_made_is_a_row_and_never_a_problem(game, monkeypatch, how):
    ws, a, P = game
    spec = a.describe("CORE-2")
    base, head = _add_checks(ws)
    if how == "no lune":
        a.cfg["lune"] = ""
        monkeypatch.setattr(RA.shutil, "which", lambda name: None)
    elif how == "no line":
        _lune(monkeypatch, a, "error: tests/lune/run.luau: no such file\n")
    elif how == "broke":
        _lune(monkeypatch, a, "", raises=subprocess.TimeoutExpired("lune", 5))
    else:
        _lune(monkeypatch, a, "PASS: Shop :: x\n")
        a.p.__dict__["lane_host"] = "slot-1"
    [row] = a.checks_red_first(spec, base, head, [SPEC])
    assert row.result == UNKNOWN and row.required is False and not isinstance(row, str)
