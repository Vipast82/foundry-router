"""v0.181.376: the Roblox kit's tools and harnesses report what happened, not what a line says, and the
skill examples hold when a client, a respawn or an error gets in their way. The Luau runs in Lune
against small fakes."""
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from foundry_coordinator import build_journal as BJ
from tests.test_roblox_kit_template import render
from tests.test_skill_examples_v370 import block, needs_lune, run
from tests.win_ps import SHELLS

REPO = Path(__file__).resolve().parents[1]
KIT = REPO / "kits" / "roblox" / "template"
PWSH = next((x for x in SHELLS if "pwsh" in Path(x).name.lower()), "")       # the kit's gate wants 7


def tool(path: Path):
    spec = importlib.util.spec_from_file_location("kit_" + path.stem, path)
    mod = importlib.util.module_from_spec(spec)
    old = list(sys.path)
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path[:] = old
        sys.modules.pop("guardlib", None)
        sys.modules.pop("game_config", None)
    return mod


# ---------------------------------------------------------------- the command runner
def runner(game, *args):
    return subprocess.run([sys.executable, "tools/guard/run.py", *args], cwd=game, capture_output=True,
                          text=True, encoding="utf-8", timeout=100)


def test_waiting_for_a_run_goes_by_its_own_end_not_by_a_printed_line(tmp_path):
    game = render(tmp_path / "game", "rojo", False)
    code = "import sys, time; print('----'); print('EXIT=0', flush=True); time.sleep(4); sys.exit(5)"
    started = runner(game, "--bg", "--name", "x", "--", sys.executable, "-c", code)
    log = re.search(r"^LOG (\S+)", started.stdout, re.M).group(1)
    for _ in range(100):
        if (game / log).exists() and "\nEXIT=0" in (game / log).read_text(encoding="utf-8"):
            break
        time.sleep(0.1)
    # the journal reads the same log: still running, then its real result
    j = BJ.guard_log(str(game), started.stdout)
    assert j["exit"] is None and j["lines"] == ["----", "EXIT=0"]
    waited = runner(game, "--wait", log)
    assert waited.returncode == 5 and waited.stdout.rstrip().endswith("EXIT=5"), waited.stdout
    j = BJ.guard_log(str(game), started.stdout)
    assert j["exit"] == 5 and j["lines"] == ["----", "EXIT=0"] and j["end"]


def test_a_log_without_a_mark_is_read_as_before(tmp_path):
    game = render(tmp_path / "game", "rojo", False)
    log = game / "tmp" / "guard" / "cmd" / "20261201-000000_old.log"
    log.parent.mkdir(parents=True)
    log.write_text("CMD: x\nSTART: 2026-12-01 10:00:00\nSTATUS RUNNING\n----\nhello\n----\nEXIT=7\n"
                   "END: 2026-12-01 10:00:05\n", encoding="utf-8", newline="\n")
    assert runner(game, "--wait", "last").returncode == 7
    j = BJ.guard_log(str(game), "LOG tmp/guard/cmd/" + log.name)
    assert j["exit"] == 7 and j["lines"] == ["hello"]


def test_the_runners_selftest(tmp_path):
    game = render(tmp_path / "game", "rojo", False)
    r = runner(game, "--selftest")
    assert r.returncode == 0 and "SELFTEST PASS a printed EXIT= line is not the result" in r.stdout, r.stdout


# ---------------------------------------------------------------- the other tools
def test_the_checkpoint_takes_a_list_of_plain_paths(tmp_path):
    C = tool(KIT / "tools" / "guard" / "checkpoint.py")
    C.CHECK_EOL = False
    big = tmp_path / "big.lua"
    big.write_text("x\n" * 400, encoding="utf-8")
    call = {"name": "read_files", "input": {"files": [str(big), 7]}, "result": "", "ts": None, "is_error": False}
    _tok, found = C.audit([call], [], 40)
    assert any("BIG READS: 1 whole reads" in f[1] for f in found), found


def test_a_sound_or_badge_needs_its_ledger_row_too(tmp_path):
    G = tool(KIT / "tools" / "assets" / "gen_assetids.py")
    ui = tmp_path / "ui"
    (ui / "sheets").mkdir(parents=True)
    (ui / "upload_ids.json").write_text(json.dumps({"sounds": {"SFX-A": 3, "MUS-L": 5, "VO-HI": 6}, "badges": {"BDG-A": 4}}),
                                        encoding="utf-8")
    ledger = tmp_path / "ledger.md"

    def build(sound, badge):
        ledger.write_text(f"| SFX-A | SFX | A | {sound} | T | 3 | |\n| BDG-A | Badge | A | {badge} | T | 4 | |\n"
                          "| MUS-L | Music | L | uploaded | T | 5 | |\n| VO-HI | Voice | Hi | uploaded | T | 6 | |\n",
                          encoding="utf-8")
        return G.build(str(tmp_path), str(ui), str(ledger), str(tmp_path / "none.json"))
    assert build("uploaded", "uploaded")[4:6] == ({"SFX-A": 3, "MUS-L": 5, "VO-HI": 6}, {"BDG-A": 4})
    for sound, badge, named in (("concept", "uploaded", "SFX-A"), ("uploaded", "concept", "BDG-A")):
        with pytest.raises(SystemExit, match=named):
            build(sound, badge)


SERVER = '''import json, sys, time
for line in sys.stdin:
    m = json.loads(line)
    if m.get("id") == 1 or (m.get("id") == 2 and "answers" in sys.argv):
        r = {"content": [{"type": "image", "data": "aGk="}]}
        print(json.dumps({"id": m["id"], "result": r}), flush=True)
    elif m.get("id") == 2:
        time.sleep(40)
'''


def test_a_capture_waits_no_longer_than_its_timeout(tmp_path):
    S = tool(KIT / "tools" / "assets" / "slot_capture.py")
    server = tmp_path / "server.py"
    server.write_text(SERVER, encoding="utf-8")
    assert S.capture([sys.executable, str(server), "answers"], timeout=30)[0] == b"hi"
    t0 = time.monotonic()
    data, why = S.capture([sys.executable, str(server)], timeout=3)
    assert data is None and "within 3s" in why and time.monotonic() - t0 < 20


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_a_lock_is_owned_by_the_agent_not_by_its_short_shell(tmp_path):
    agent = tmp_path / "agentx"                      # a process that is no shell by its name
    shutil.copy(shutil.which("bash"), agent)
    inner = (f"{sys.executable} -c \"import sys; sys.path.insert(0, '{KIT}/tools/coord'); import lock; "
             "print(lock.owner_pid())\"; true")
    p = subprocess.run([str(agent), "-c", 'echo $$; sh -c "$1"; true', "agentx", inner],
                       capture_output=True, text=True, timeout=60)
    agent_pid, owner = p.stdout.split()
    assert owner == agent_pid, p.stderr


# ---------------------------------------------------------------- the Luau halves of the gate
def kit_lune(tmp_path, driver: str, **files) -> str:
    for name, rel in files.items():
        shutil.copy(KIT / rel, tmp_path / f"{name}.luau")
    return run(tmp_path, "", driver)


TALLY = '''
local entries = { { id = "Host", vm = "offstudio", steps = { "main" }, expectPass = 1 },
    { id = "Real", vm = "server", steps = { "server.x" }, expectPass = 1 } }
local index = { entries = entries, subsets = {} }
local module = { IsA = function() return true end }
local service = { FindFirstChild = function() return module end }
local env = {
    game = { GetService = function() return service end },
    script = { Parent = { WaitForChild = function(_, n) return n end } },
    require = function(m) return if m == "GateData" then { EXPECTED_BOOT = {}, MOUNTED_TESTS = {} } else index end,
}
local G = luau.load(fs.readFile("gate.luau"), { environment = env })()
local function last(selection, results)
    local lines = string.split(G.tally(selection, results), "\\n")
    print(lines[#lines])
end
last("Host", { [3] = "SKIP offstudio" })
last("Host,Real", { [3] = "SKIP offstudio", [4] = "PASS: one" })
last("Host,Real", { [3] = "SKIP offstudio", [4] = "FAIL: one" })
'''


@needs_lune
def test_a_regression_in_which_nothing_ran_is_not_a_pass(tmp_path):
    out = kit_lune(tmp_path, TALLY, gate="tests/GateRunner.lua").splitlines()
    assert out[0].startswith("SKIP: GATE regression Host") and "nothing ran" in out[0]
    assert out[1].startswith("PASS: GATE regression") and out[2].startswith("FAIL: GATE regression")


@pytest.mark.skipif(not PWSH, reason="no PowerShell 7 on Windows")
@pytest.mark.parametrize("line,says", [("SKIP: GATE suite S1 - MANUAL", True),
                                       ("SUITE S1 pass=1 fail=0 expect=1 VERDICT PASS", False)])
def test_finish_says_when_no_suite_ran(tmp_path, line, says):
    from tests.coordinator.test_studio_gate import commit
    from tests.coordinator.test_studio_gate_calls import host_half
    root = tmp_path / "game"
    (root / "tools").mkdir(parents=True)
    (root / "docs" / "progress").mkdir(parents=True)
    shutil.copy(KIT / "tools" / "gate.ps1", root / "tools" / "gate.ps1")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    commit(root, "init")
    host_half(root, "K1")
    (root / "docs" / "progress" / "K1_studio_lines.txt").write_text(
        "PASS: BOOT counts == EXPECTED_BOOT, 0 errors (server)\n"
        "PASS: BOOT counts == EXPECTED_BOOT, 0 errors (client)\n" + line + "\n", encoding="utf-8")
    subprocess.run([PWSH, "-NoProfile", "-File", "tools/gate.ps1", "-Sprint", "K1", "-Files", "src/a.lua",
                    "-Tier", "A", "-Finish", "-StudioFile", "docs/progress/K1_studio_lines.txt"],
                   cwd=root, capture_output=True, timeout=120)
    raw = (root / "docs" / "progress" / "K1_EVIDENCE_RAW.log").read_text(encoding="utf-8")
    assert "STUDIO LINES:" in raw and ("nothing ran: every suite is SKIP" in raw) is says, raw


PRESS = '''
local roblox = require("@lune/roblox")
local VisDiff = luau.load(fs.readFile("visdiff.luau"), { environment = {} })()
local any = {}
any.__index = function() return function() return nil end end
local gui = { WaitForChild = function(self) return self end, GetChildren = function() return {} end }
function gui:FindFirstChild() return setmetatable({ FindFirstChild = function() return {} end }, any) end
local player = { WaitForChild = function() return gui end, GetAttributes = function() return {} end,
    GetAttribute = function() return nil end }
local services = { Players = { LocalPlayer = player }, Workspace = {}, CollectionService = {} }
local clock = 0
local env = {
    game = { GetService = function(_, n) return services[n] end },
    script = { Parent = { WaitForChild = function() return VisDiff end } },
    require = function(m) return m end,
    os = { clock = function() return clock end },
    task = { wait = function(s) clock += s or 0.03 end },
    Vector2 = roblox.Vector2, UDim2 = roblox.UDim2, Color3 = roblox.Color3,
    DateTime = { now = function() return { UnixTimestampMillis = 0 } end },
}
local H = luau.load(fs.readFile("harness.luau"), { environment = env })()
local function press(name, click, size)
    H.seams.click = click
    H.plant({ id = "r", group = "g", suite = "VIS_1a", sprint = "VIS-1a", feedback = "intended", expect = "x",
        size = size, unreachable = "no such button yet", trigger = { kind = "button", name = "Buy" } })
    local before = H.before("r")
    assert(string.sub(before[1], 1, 5) == "PASS:", before[1])
    print(name, H.press("r")[1])
end
press("refused", function() return false, "button not found" end)
press("error", function() error("attempt to index nil") end)
press("unset", nil)
press("viewport", function() return false, "button not found" end, "390x844")
'''


@needs_lune
def test_an_unreachable_row_passes_only_when_the_game_refuses_the_press(tmp_path):
    out = kit_lune(tmp_path, PRESS, harness="tests/lib/VisHarness.lua", visdiff="tests/lib/VisDiff.lua").splitlines()
    got = {ln.split()[0]: ln for ln in out if ln.strip()}
    assert " PASS: VIS r cannot be triggered" in got["refused"].replace("\t", " ")
    for name, why in (("error", "attempt to index nil"), ("unset", "Harness.seams.click"), ("viewport", "390x844")):
        assert "FAIL: VIS r could not press" in got[name] and why in got[name], got[name]


PIVOT = '''
local roblox = require("@lune/roblox")
local CFrame, Vector3 = roblox.CFrame, roblox.Vector3
local node = {}
node.__index = node
local function new(class, name)
    return setmetatable({ class = class, Name = name or class, kids = {}, attrs = {} }, node)
end
function node:IsA(c) return c == self.class or (c == "BasePart" and self.class == "MeshPart") end
function node:GetChildren() return self.kids end
function node:GetDescendants()
    local all = {}
    for _, k in self.kids do table.insert(all, k) table.move(k:GetDescendants(), 1, 99, #all + 1, all) end
    return all
end
function node:FindFirstChild(n)
    for _, k in self.kids do if k.Name == n then return k end end
    return nil
end
function node:FindFirstChildWhichIsA() return nil end
function node:Destroy() end
function node:GetFullName() return self.Name end
function node:SetAttribute() end
function node:GetJoints() return {} end
function node:ApplyMesh(src) self.CollisionFidelity, self.RenderFidelity = src.c, src.r end
-- one 2 x 4 x 2 part: its box is the model's
function node:GetBoundingBox() return self.PrimaryPart.CFrame, self.PrimaryPart.Size end
function node:GetExtentsSize() return self.PrimaryPart.Size end
function node:GetPivot() return self.PrimaryPart.CFrame * self.PrimaryPart.PivotOffset end
function node:PivotTo(cf)
    self.PrimaryPart.CFrame = cf * self.PrimaryPart.PivotOffset:Inverse()
end
local function measure(file, mode, pivotY, more)
    local body = new("MeshPart", "Body")
    body.CFrame, body.Size, body.MeshId, body.TextureID = CFrame.new(0, 10, 0), Vector3.new(2, 4, 2), "m", "t"
    body.Position = body.CFrame.Position
    body.PivotOffset = CFrame.new(0, pivotY, 0) * CFrame.Angles(math.rad(90), 0, 0)
    local model = new("Model", "PRP-A")
    model.kids = { body }
    local box = new("Model", "container")
    box.kids = { model }
    local services = {
        InsertService = { LoadAsset = function() return box end },
        AssetService = { CreateMeshPartAsync = function(_, _, o)
            return { c = o.CollisionFidelity, r = o.RenderFidelity, Destroy = function() end }
        end },
        ContentProvider = { PreloadAsync = function(_, ids, f)
            for _, id in ids do f(id, { Name = "Success" }) end
        end },
        Players = {},
        Selection = { Set = function() end },
    }
    local env = {
        game = { GetService = function(_, n) return services[n] end },
        workspace = new("Workspace"),
        Instance = { new = function(c) return new(c) end },
        Content = { fromUri = function(u) return u end },
        Enum = { CollisionFidelity = { Box = { Name = "Box" } }, RenderFidelity = { Automatic = {} },
            HumanoidRigType = {}, NormalId = {} },
        CFrame = CFrame, Vector3 = Vector3, task = { wait = function() end },
    }
    local cfg = ('local CFG = { mode = "%s", id = "PRP-A", name = "PRP-A", assetId = 1%s }\\n'):format(mode, more or "")
    local out = luau.load(cfg .. fs.readFile(file), { environment = env })()
    for _, line in string.split(out, "\\n") do
        if string.find(line, "PIVOT") or string.find(line, " S4") or string.find(line, "^REGISTER") then
            print(file, pivotY, line)
        end
    end
end
for _, y in { -2, 0 } do
    measure("register.luau", "register", y)
    measure("check.luau", "prep", y)
end
print("PIECES")
measure("register.luau", "register", 0, ", piecePivot = true")
measure("check.luau", "prep", 0, ", piecePivot = true")
'''


@needs_lune
def test_the_asset_tools_measure_the_pivot_the_model_came_with(tmp_path):
    """The base of a part 4 high is 2 below its centre: a pivot at -2 is right, one at 0 is not."""
    out = kit_lune(tmp_path, PIVOT, register="tools/assets/register_model.luau",
                   check="tools/assets/studio_asset_check.luau")
    got = [" ".join(ln.split()) for ln in out.splitlines()]
    for want in ("register.luau -2 PASS REG PIVOT 0.000", "register.luau -2 REGISTER PRP-A PASS",
                 "register.luau 0 FAIL REG PIVOT 2.000", "register.luau 0 REGISTER PRP-A FAIL",
                 "check.luau -2 PASS S4 imported pivot 0.000", "check.luau 0 FAIL S4 imported pivot 2.000",
                 "check.luau 0 INFO S4b 1 of 1"):
        assert any(ln.startswith(want) for ln in got), (want, got)
    # several meshes, each with its own base: the model's pivot is only printed
    pieces = got[got.index("PIECES"):]
    for want in ("register.luau 0 INFO REG PIVOT 2.000", "register.luau 0 REGISTER PRP-A PASS",
                 "check.luau 0 INFO S4 imported pivot 2.000"):
        assert any(ln.startswith(want) for ln in pieces), (want, pieces)


# ---------------------------------------------------------------- the skills' examples
DRIVE = '''
local on
local hinge, servo = { AngularVelocity = 0 }, { TargetAngle = 0 }
local remote = { OnServerEvent = { Connect = function(_, f) on = f end } }
local env = { Instance = { new = function() return remote end }, ReplicatedStorage = {}, MAX_SPEED = 10,
    MAX_STEER_ANGLE = 30, getPlayerVehicle = function() return { rearWheels = { hinge }, frontSteering = { servo } } end }
luau.load(source, { environment = env })()
on({}, 5, -5)
print(hinge.AngularVelocity, servo.TargetAngle)
for _, bad in { 0 / 0, "x", {} } do
    on({}, bad, 0)
    on({}, 0, bad)
end
on({}, nil, nil)
print(hinge.AngularVelocity, servo.TargetAngle)
'''


@needs_lune
def test_the_vehicle_example_refuses_what_is_no_number(tmp_path):
    out = run(tmp_path, block("roblox-physics/references/physics.md", "DriveRemote.OnServerEvent"), DRIVE)
    assert [ln.split() for ln in out.splitlines()[:2]] == [["10", "-30"], ["10", "-30"]]


JUMP = '''
local request, changed
local states = { Jumping = true }
local allowed = false
local humanoid = setmetatable({ jumps = 0, FloorMaterial = "Grass", StateChanged = { Connect = function(_, f) changed = f end },
    SetStateEnabled = function(_, s, on) states[s] = on end }, {})
getmetatable(humanoid).__newindex = function(self, key, value)       -- the engine: a disabled state is never entered
    if key == "Jump" and value and states.Jumping then self.jumps += 1 end
end
local env = { humanoid = humanoid, canJump = function() return allowed end,
    Enum = { HumanoidStateType = { Jumping = "Jumping" }, Material = { Air = "Air" } },
    UIS = { JumpRequest = { Connect = function(_, f) request = f end } } }
luau.load(source, { environment = env })()
request()
allowed = true
request()
changed("Jumping", "Freefall")
print(humanoid.jumps, states.Jumping)
humanoid.FloorMaterial = "Air"
request()
print(humanoid.jumps, states.Jumping)
'''


@needs_lune
def test_the_custom_jump_example_jumps(tmp_path):
    out = run(tmp_path, block("roblox-input/references/input.md", "canJump()"), JUMP)
    assert out.split() == ["1", "false"] * 2          # a request in the air leaves it off too


PATH = '''
local path = { Status = "NoPath", ComputeAsync = function() error("Agent is out of the world") end }
local humanoid = { RootPart = { Position = 1 } }
local env = { game = { GetService = function() return { CreatePath = function() return path end } end },
    script = { Parent = { WaitForChild = function() return humanoid end } },
    Enum = { PathStatus = { Success = "Success" } }, warn = print }
print(luau.load(source .. "\\nreturn followPath(1)", { environment = env })())
'''


@needs_lune
def test_a_path_that_errors_is_a_failed_path(tmp_path):
    out = run(tmp_path, block("roblox-npc-ai/references/npc-ai.md", "local function followPath"), PATH)
    assert "Agent is out of the world" in out and out.split()[-1] == "false"


OWNER = '''
local function part(can)
    return { IsA = function() return true end, CanSetNetworkOwnership = function() return can end,
        SetNetworkOwner = function(self) assert(can, "anchored") self.set = true end }
end
local free = part(true)
local enemy = { GetDescendants = function() return { part(false), free } end }
luau.load(source, { environment = { enemy = enemy } })()
print(free.set)
'''


@needs_lune
def test_the_ownership_example_leaves_anchored_parts_alone(tmp_path):
    assert run(tmp_path, block("roblox-npc-ai/references/npc-ai.md", "function setServerOwned"), OWNER).split() == ["true"]


ROUND = '''
local function character()
    local humanoid = { Health = 100 }
    return { humanoid = humanoid, FindFirstChildOfClass = function() return humanoid end, PivotTo = function() end }
end
local list = {}
local Players = { GetPlayers = function() return list end, PlayerRemoving = { Connect = function() end } }
for i = 1, 3 do list[i] = { Name = "P" .. i, Parent = Players, Character = character() } end
local attrs = {}
local state = { SetAttribute = function(_, k, v) attrs[k] = v end }
local spawns = { GetChildren = function() return { { CFrame = 1 } } end }
local template = { Name = "Map" }
function template.Clone() return { WaitForChild = function() return spawns end, Destroy = function() end } end
local maps = { GetChildren = function() return { template } end }
local clock, waits = 0, 0
local services = { Players = Players, ReplicatedStorage = {}, Teams = { FindFirstChild = function() return nil end },
    ServerStorage = { WaitForChild = function() return maps end } }
local env = {
    game = { GetService = function(_, n) return services[n] end },
    Instance = { new = function() return state end },
    Vector3 = { new = function() return 0 end },
    workspace = { WaitForChild = function() return { CFrame = 1 } end, GetServerTimeNow = function() return 0 end },
    os = { clock = function() return clock end },
    task = {
        spawn = function(f) coroutine.wrap(f)() end,
        wait = function(s)
            clock += s
            if attrs.Phase == "Results" then
                coroutine.yield()
            elseif attrs.Phase == "Playing" then
                waits += 1
                if waits <= 2 then list[waits].Character = character() end      -- died and came back
            end
        end,
    },
}
luau.load(source, { environment = env })()
print(attrs.Winner, waits)
'''


@needs_lune
def test_a_round_ends_when_the_others_died_and_respawned(tmp_path):
    out = run(tmp_path, block("roblox-game-systems/references/game-systems-round-system.md", "aliveParticipants"), ROUND)
    assert out.split() == ["P3", "2"]


def test_a_rebuild_of_the_skills_keeps_their_links(tmp_path):
    """The build writes the references again from the upstream libraries, whose names are not ours."""
    up, repo = tmp_path / "up", tmp_path / "repo"
    script = REPO / "contrib" / "skills" / "_build" / "build_roblox_skills.py"
    src = script.read_text(encoding="utf-8")
    for lib in ("EL4CTEO_roblox-skills", "TabooHarmony_roblox-brain"):
        (up / lib).mkdir(parents=True)
        (up / lib / "LICENSE").write_text("MIT\n", encoding="utf-8")
    for kind, path in re.findall(r'\("(brain|el4)", "([^"]+)", "[^"]+"\)', src):
        d = up / ("TabooHarmony_roblox-brain" if kind == "brain" else "EL4CTEO_roblox-skills") / "skills" / path
        (d / "references").mkdir(parents=True)
        if kind == "brain":
            (d / "references" / "full.md").write_text("See `roblox-server-data` and `roblox-luau-core` §2.\n", encoding="utf-8")
        else:
            (d / "SKILL.md").write_text("---\nname: x\n---\n[a](references/more.md) `roblox-data-stores`\n", encoding="utf-8")
            (d / "references" / "more.md").write_text("more\n", encoding="utf-8")
    p = subprocess.run([sys.executable, str(script), str(up), str(repo), "a", "b"], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr

    def page(skill, name):
        return (repo / "contrib" / "skills" / skill / "references" / name).read_text(encoding="utf-8").splitlines()[-1]
    assert page("roblox-data", "player-data.md") == "See `server-data.md` and `roblox-luau` (`luau-core.md`) §2."
    assert page("roblox-tooling", "tooling-quick.md") == "[a](tooling-more.md) `roblox-data`"
    assert (repo / "contrib" / "skills" / "roblox-tooling" / "references" / "tooling-more.md").is_file()
