"""v0.181.370: the code examples in the Roblox skills do what their text promises. An agent copies
them into a game, so they run here in Lune against small fakes, taken from the markdown itself."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SKILLS = Path(__file__).resolve().parents[1] / "contrib" / "skills"
LUNE = shutil.which("lune")
needs_lune = pytest.mark.skipif(not LUNE, reason="lune is not on PATH")


def block(rel: str, has: str) -> str:
    text = (SKILLS / rel).read_text(encoding="utf-8")
    [one] = [b for b in re.findall(r"```(?:luau|lua)\n(.*?)```", text, re.S) if has in b]
    return one


def run(tmp_path, example: str, driver: str) -> str:
    # rokit starts the lune a project names: the kit's
    shutil.copy(SKILLS.parents[1] / "kits" / "roblox" / "template" / "rokit.toml", tmp_path)
    (tmp_path / "example.luau").write_text(example, encoding="utf-8", newline="\n")
    (tmp_path / "driver.luau").write_text(
        'local fs = require("@lune/fs")\nlocal luau = require("@lune/luau")\n'
        'local source = fs.readFile("example.luau")\n' + driver, encoding="utf-8", newline="\n")
    p = subprocess.run([LUNE, "run", "driver.luau"], cwd=tmp_path, capture_output=True,
                       text=True, encoding="utf-8", timeout=60)
    assert p.returncode == 0, p.stdout + p.stderr
    return p.stdout


RECEIPT = '''
local data = { coins = 0, purchaseIds = {} }
local saves, okSave = 0, false
local player = {}
local Players = { GetPlayerByUserId = function() return player end }
player.Parent = Players
local Market = {}
local env = {
    game = { GetService = function(_, n) return if n == "Players" then Players else Market end },
    Enum = { ProductPurchaseDecision = { NotProcessedYet = "again", PurchaseGranted = "granted" } },
    task = { wait = function() error("waited") end },
    warn = print,
    DATA = function() return data end,
    SAVE = function() saves += 1 return okSave end,
}
luau.load(source, { environment = env })()
local receipt = { PlayerId = 1, ProductId = 1234567, PurchaseId = "p-1" }
print("first", Market.ProcessReceipt(receipt), data.coins, saves)
print("still down", Market.ProcessReceipt(receipt), data.coins, saves)
okSave = true
print("saved", Market.ProcessReceipt(receipt), data.coins, saves)
'''


@needs_lune
def test_a_purchase_whose_save_failed_is_saved_before_it_counts_as_granted(tmp_path):
    src = block("roblox-monetization/references/monetization-quick.md", "processReceipt")
    src = re.sub(r"(getLoadedData\(_player: Player\): PlayerData\?\n)\treturn nil", r"\1\treturn DATA()", src)
    src = re.sub(r"(saveNow\(_player: Player\): boolean\n)\treturn true", r"\1\treturn SAVE()", src)
    assert "DATA()" in src and "SAVE()" in src
    out = run(tmp_path, src, RECEIPT).split("\n")
    assert out[0].split() == ["first", "again", "100", "1"]
    assert out[1].split() == ["still", "down", "again", "100", "2"]      # not granted unsaved
    assert out[2].split() == ["saved", "granted", "100", "3"]             # and never twice


STORE = '''
local record, duringLoad = nil, nil
local store = { UpdateAsync = function(_, _, fn)
    local new = fn(record)
    if new ~= nil then record = new end
    if duringLoad then duringLoad() end
end }
local added, removing
local Players = { GetPlayers = function() return {} end,
    PlayerAdded = { Connect = function(_, f) added = f end },
    PlayerRemoving = { Connect = function(_, f) removing = f end } }
local services = { DataStoreService = { GetDataStore = function() return store end },
    HttpService = {}, Players = Players, RunService = { IsStudio = function() return false end } }
local env = {
    game = { JobId = "server-A", GetService = function(_, n) return services[n] end, BindToClose = function() end },
    task = { spawn = function(f, ...) coroutine.wrap(f)(...) end, wait = function() coroutine.yield() end },
    warn = print,
}
luau.load(source, { environment = env })()
local function player() return { UserId = 7, Parent = Players, Kick = function() print("kicked") end } end

-- 1. another server took the session over, saved newer data and gave the lock back
local p = player()
added(p)
record = { data = { version = 1, coins = 99, inventory = {} } }
removing(p)
print("after a takeover", record.data.coins, record.lock == nil)

-- 2. the player leaves while the data is loading
record = nil
p = player()
duringLoad = function() duringLoad = nil p.Parent = nil removing(p) end
added(p)
print("left while loading", record ~= nil, record.lock == nil)
'''


@needs_lune
def test_the_session_lock_example_never_overwrites_and_never_keeps_a_lock(tmp_path):
    src = block("roblox-data/references/data-stores-raw-datastore.md", "SERVER_ID")
    out = run(tmp_path, src, STORE).split("\n")
    assert out[0].split() == ["after", "a", "takeover", "99", "true"]
    assert out[1].split() == ["left", "while", "loading", "true", "true"]


def test_every_player_key_in_the_skills_has_the_one_format_the_erase_tool_matches():
    bad = []
    for p in SKILLS.rglob("*.md"):
        text = p.read_text(encoding="utf-8")
        for m in re.finditer(r"`?User_\{[\w.]*[uU]serId\}|SetAsync\(tostring\(\w*[uU]serId\)"
                             r"|StartSessionAsync\(tostring\(", text):
            bad.append(f"{p.relative_to(SKILLS)}: {m.group(0)}")
    assert not bad, bad
