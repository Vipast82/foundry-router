"""v0.181.370: in the kit's Lune tests the game's own code sees Roblox's globals and the test
library's shims, and nothing of Lune: a module that asks for the standard library's way out of
that gets an error. The tests print types only."""

import shutil
import subprocess
from pathlib import Path

import pytest

from foundry_platform import is_windows

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "kits" / "roblox" / "template"
WAYS = {"getfenv": "return typeof(getfenv(0).require)",
        "getfenv of a level": "return typeof(getfenv(1).require)",
        "setfenv": "return typeof(setfenv(1, {}))",
        "loadstring": "return typeof((loadstring('return require') :: any)())",
        "debug.info": "return typeof(debug.info(1, 'f'))",
        "debug.info of a thread": "return typeof(debug.info(coroutine.running(), 1, 'f'))"}


def lune():
    exe = shutil.which("lune")
    if not exe:
        pytest.skip("no lune on this machine")
    return exe


@pytest.mark.parametrize("way", list(WAYS))
@pytest.mark.parametrize("harness", [False, True], ids=["Loader", "ServiceHarness"])
def test_a_module_cannot_reach_lunes_own_require(tmp_path, way, harness):
    exe = lune()
    game = tmp_path / "g"
    shutil.copytree(TEMPLATE, game)
    (game / "src" / "shared" / "Way.lua").write_text(WAYS[way] + "\n", encoding="utf-8")
    load = ('local H = require("@lune/luau").load(L.readFile('
            '"tests/lune/lib/ServiceHarness.luau"))().new(L, {})\n'
            'local ok, got = pcall(function() return H:_run("src/shared/Way.lua", '
            '"ReplicatedStorage/Shared/Way") end)\n') if harness else (
        'local ok, got = pcall(function() return L.require("src/shared/Way.lua") end)\n')
    (game / "way.luau").write_text(
        'local L = require("./tests/lune/lib/Loader")\n' + load +
        'print("WAY", ok, typeof(got) == "string" and got or typeof(got))\n', encoding="utf-8")
    r = subprocess.run([exe, "run", "way.luau"], cwd=game, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=120,
                       shell=False, creationflags=0x08000000 if is_windows() else 0)
    line = [x for x in r.stdout.splitlines() if x.startswith("WAY")]
    assert line and line[0].startswith("WAY false") and "not available" in line[0], (
        r.stdout[-800:], r.stderr[-800:])


def test_the_games_own_debug_and_globals_still_work(tmp_path):
    exe = lune()
    game = tmp_path / "g"
    shutil.copytree(TEMPLATE, game)
    (game / "src" / "shared" / "Way.lua").write_text(
        "_G.mine = 1\nlocal function here() return debug.info(1, 'n') end\n"
        "local n = 0 for _ in _G do n += 1 end\n"
        "return table.concat({here(), tostring(shared.mine), tostring(n), "
        "typeof(debug.traceback())}, ' ')\n", encoding="utf-8")
    (game / "way.luau").write_text(
        'local L = require("./tests/lune/lib/Loader")\n'
        'print("WAY", L.require("src/shared/Way.lua"))\n', encoding="utf-8")
    r = subprocess.run([exe, "run", "way.luau"], cwd=game, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=120,
                       creationflags=0x08000000 if is_windows() else 0)
    assert "WAY here 1 1 string" in " ".join(r.stdout.split()), (r.stdout[-800:], r.stderr[-800:])
