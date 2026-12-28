"""v0.181.368: a regression suite's PASS was carried to a commit that changed a module the suite
uses through another one. The suite's own text names WaveService; that WaveService requires
Util/Rng was not looked at, so a change of Rng left the old PASS standing."""

import json
import subprocess

import pytest

from foundry_coordinator.projects.roblox import studio_gate as G

OK = "SUITE {} pass=12 fail=0 expect=12 VERDICT PASS"
INDEX = """local entries = {
 { id = "S45", file = "S45_check", mounts = { ["tests/S45_check.lua"] = "ServerScriptService.S45_check" } },
 { id = "S46", file = "S46_check" },
 { id = "S47", file = "S47_check", steps = { "require(game.ServerScriptService.Server.Services.LootService).Roll()" } },
 { id = "UI1", file = "UI1_check" },
 { id = "ART", file = "ART_check" },
}
local subsets = { ui = { "UI1" } }
return { entries = entries, subsets = subsets }
"""
FILES = {
    "tests/RegressionIndex.lua": INDEX,
    "tests/GateRunner.lua": 'local l = require(Server:WaitForChild("ServiceLoader"))\n',
    "tests/S45_check.lua": 'local WaveService = require(Services:WaitForChild("WaveService"))\n',
    "tests/S46_check.lua": 'local s = svc("SaveService") -- not about WaveService\n',
    "tests/S47_check.lua": 'return "a sentence about WaveService and Rng is not a require"\n',
    "tests/UI1_check.lua": "local Hud = require(v3.Screens.Hud)\n",
    "tests/ART_check.lua": "return workspace.Art\n",
    "src/server/ServiceLoader.lua":
        "for _, child in script.Parent.Services:GetChildren() do\n  pcall(require, child)\nend\n",
    "src/server/Services/WaveService.lua":
        'local Config = Shared:WaitForChild("Config")\nlocal Waves = require(Config:WaitForChild("Waves"))\n'
        "local function svc(name)\n  local mod = script.Parent:WaitForChild(name)\n  return require(mod)\nend\n"
        'local Spawn = svc("SpawnService")\n',
    "src/server/Services/SpawnService.lua": "local Rng = require(Shared.Util.Rng)\n",
    "src/server/Services/SaveService.lua": "--[[ require(Shared.Util.Rng) ]]\nreturn {}\n",
    "src/server/Services/LootService.lua": "local rngModule = Shared.Util.Rng\nlocal Rng = require(rngModule)\n",
    "src/shared/Util/Rng.lua": "return {}\n",
    "src/shared/Config/Waves.lua": "return {}\n",
    "src/client/Screens/Hud.lua": "local P = require(script.Parent.Parent.Panels)\n",
    "src/client/Panels/init.lua":
        "for _, child in script:GetChildren() do\n  require(child)\nend\n",
    "src/client/Panels/Shop.lua": "return {}\n",
    "src/client/Unused.lua": "return {}\n",
}
SUITES = ["ART", "S45", "S46", "S47", "UI1"]


def _git(root, *a):
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                          capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture()
def game(tmp_path):
    root = tmp_path / "game"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    for f, text in FILES.items():
        p = root / f
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    return root


def _carried(tmp_path, root, change, remove=()):
    """The suites whose PASS at the base commit still counts after `change` ({path: text})."""
    base = _git(root, "rev-parse", "HEAD")
    for f, text in change.items():
        p = root / f
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    for f in remove:
        (root / f).unlink()
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "change")
    gd = tmp_path / "gate"
    gd.mkdir(exist_ok=True)
    (gd / f"{base[:12]}.sprint.json").write_text(json.dumps({
        "head": base, "finished": 1.0, "captures": [],
        "checks": [{"id": f"regression.{s}", "result": "PASS", "required": True,
                    "detail": OK.format(s)} for s in SUITES]}))

    def run_cmd(argv, cwd, timeout, env=None):
        r = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True)
        return r.returncode, r.stdout + r.stderr
    g = G.Gate.__new__(G.Gate)
    g.head, g.gate_dir, g.repo, g.run_cmd = _git(root, "rev-parse", "HEAD"), str(gd), str(root), run_cmd
    g.index = G.load_index(str(root), "HEAD")
    assert [e["id"] for e in g.index["entries"]] == ["S45", "S46", "S47", "UI1", "ART"]
    return g.carry_plan(",".join(SUITES), "docs/progress/T_gate.json")["suites"]


def test_a_change_two_modules_away_runs_the_suite_again(tmp_path, game):
    """S45 -> WaveService -> svc("SpawnService") -> Rng, and S47's step in the index ->
    LootService -> a variable -> Rng. SaveService only names it in a comment."""
    got = _carried(tmp_path, game, {"src/shared/Util/Rng.lua": "return { changed = true }\n"})
    assert got == ["ART", "S46"]          # the client's folder loop may reach Rng as well


def test_a_module_of_one_suite_leaves_the_others_standing(tmp_path, game):
    got = _carried(tmp_path, game, {"src/server/Services/SaveService.lua": "return { 1 }\n"})
    assert got == ["ART", "S45", "S47", "UI1"]
    # and a suite's own file
    got = _carried(tmp_path, game, {"tests/S45_check.lua": FILES["tests/S45_check.lua"] + "-- x\n"})
    assert got == ["ART", "S46", "S47", "UI1"]


def test_a_folder_required_child_by_child_counts_as_its_whole_side(tmp_path, game):
    """Panels/init requires its children without naming them; the server's suites stay."""
    got = _carried(tmp_path, game, {"src/client/Panels/init.lua": FILES["src/client/Panels/init.lua"]
                                    + "-- x\n",
                                    "src/client/Screens/Hud.lua": FILES["src/client/Screens/Hud.lua"]
                                    + "local S = require(script.Parent.Parent.Panels.Shop)\n",
                                    "src/client/Panels/Shop.lua": "return { 1 }\n"})
    assert got == ["ART", "S45", "S46", "S47"]


def test_a_module_no_suite_names_counts_for_its_side(tmp_path, game):
    """The game boots it all the same: what it does to a suite of that side is not known, nor to
    one that names no code. A shared one, or code in no known folder, carries nothing."""
    assert _carried(tmp_path, game, {"src/client/Unused.lua": "return { 1 }\n"}) == [
        "S45", "S46", "S47"]
    assert _carried(tmp_path, game, {"src/shared/Unused.lua": "return { 1 }\n"}) == []
    assert _carried(tmp_path, game, {"src/other/Thing.lua": "return { 1 }\n"}) == []


WAVES = "src/server/Services/WaveService.lua"
OTHER_WAYS = {
    "a path string": 'local Rng = require("../../shared/Util/Rng")\n',
    "an alias string": 'local Rng = require("@game/ReplicatedStorage/Shared/Util/Rng")\n',
    "a condition": "local Rng = require(if game:GetService('RunService'):IsStudio() then "
                   "Shared.Util.Rng else Shared.Util.Waves)\n",
    "a registry": 'local Rng = Registry.get("Rng")\n',
    "a wrapper": 'local Rng = SafeRequire(Shared.Util:WaitForChild("Rng"))\n',
    "a wrapper's name": 'local Rng = SafeRequire("Rng")\n',
    "a pcall": 'local ok, Rng = pcall(svc, "Rng")\n',
    "a backtick name": "local Rng = require(Shared.Util:WaitForChild(`Rng`))\n",
    "a name put together": 'local n = "R" .. "ng"\nlocal Rng = require(Shared.Util[n])\n',
    "a name in a template": "for i = 1, 3 do require(Shared.Util[`R{i}`]) end\n",
    "getfenv": 'local r = getfenv()["req" .. "uire"]\nlocal Rng = r(Shared.Util[x])\n',
    "a field called require": "local Rng = Loader.require(Shared.Util[name])\n",
    "a loop over the folder": "for _, m in Shared.Util:GetChildren() do require(m) end\n",
    "the first definition is not the one": "local m = Shared.Config.Waves\nm = Shared.Util.Rng\n"
                                           "local Rng = require(m)\n",
}


@pytest.mark.parametrize("how", list(OTHER_WAYS))
def test_every_way_to_reach_a_module_counts(tmp_path, game, how):
    (game / WAVES).write_text(OTHER_WAYS[how], encoding="utf-8")
    _git(game, "commit", "-qam", "another way")
    got = _carried(tmp_path, game, {"src/shared/Util/Rng.lua": "return { changed = true }\n"})
    assert "S45" not in got, how
    assert "ART" in got


def test_a_file_name_that_is_not_ascii_counts(tmp_path, game):
    """git writes such a name in quotes: the change was looked up under a name nobody has."""
    for folder in ("Säge", "日本"):
        (game / "src" / "shared" / folder).mkdir(parents=True)
        (game / "src" / "shared" / folder / "Rng2.lua").write_text("return {}\n", encoding="utf-8")
    (game / WAVES).write_text('require(Shared["Säge"].Rng2)\n', encoding="utf-8")
    _git(game, "add", "-A")
    _git(game, "commit", "-qm", "names")
    got = _carried(tmp_path, game, {"src/shared/Säge/Rng2.lua": "return { 1 }\n"})
    assert "S45" not in got and "S46" in got


def test_a_deleted_module_still_counts_for_who_names_it(tmp_path, game):
    got = _carried(tmp_path, game, {}, remove=["src/shared/Config/Waves.lua"])
    assert "S45" not in got and "S46" in got


def test_a_changed_package_carries_nothing_and_a_document_everything(tmp_path, game):
    assert _carried(tmp_path, game, {"docs/x.md": "x"}) == SUITES
    assert _carried(tmp_path, game, {"Packages/React.lua": "return {}\n"}) == []


def test_code_that_cannot_be_read_carries_nothing(tmp_path, game, monkeypatch):
    monkeypatch.setattr(G, "_tree_texts", lambda *a: None)
    assert _carried(tmp_path, game, {"src/server/Services/SaveService.lua": "return { 1 }\n"}) == []


def test_which_requires_are_read():
    t = G._LUA_TOKEN.sub(lambda m: " " if m.group(0).startswith("--") else m.group(0), """
local a = {require(x.One), require(x:WaitForChild("Two"))}
-- require(x.Gone)
local ok, b = pcall(require, script.Parent.Three)
print("require(x.InAString)", M.require(9))
local fs = require("@lune/fs")
local run = require
""")
    assert G._require_args(t) == ["x.One", 'x:WaitForChild("Two")', "script.Parent.Three",
                                  '"@lune/fs"', ""]


def test_a_renamed_module_counts_under_its_old_name(tmp_path, game):
    """git shows a rename as the new name only; the suites that name the old one break."""
    old = "src/shared/Util/Rng.lua"
    text = (game / old).read_text(encoding="utf-8")
    got = _carried(tmp_path, game, {"src/shared/Util/Dice.lua": text}, remove=[old])
    assert "S45" not in got and "S47" not in got
