--!strict
-- tests/GateData.lua — the game's gate data, read by tests/GateRunner.lua (the machinery).
-- Mounted next to GateRunner on both sides (default.project.json).
--
-- EXPECTED_BOOT: the boot line each loader must print, and its counts.
--   server: src/server/ServiceLoader.lua loads every ModuleScript child of src/server/Services/;
--           `heartbeat` = how many of them define :Update(dt).
--   client: src/client/ControllerLoader.lua loads every ModuleScript child of
--           src/client/Controllers/ and src/client/UI/; `heartbeat` = how many define :Update(dt).
-- A sprint that adds or removes a service or controller updates its side here, in the same
-- commit, and says so in its summary. Never change a number to make a red boot gate green:
-- an Init error (errors > 0) is the boot gate doing its job.
-- Keep the field order and the line text exactly as below (Foundry's count pins read them).
--
-- MOUNTED_TESTS: repo path -> datamodel path(s) for test files mounted ONE BY ONE in
-- default.project.json. Checks in tests/checks/ need no row (the folder mount covers them).

local GateData = {}

GateData.EXPECTED_BOOT = {
    server = {
        -- SampleService (no Update).
        loaded = 1,
        heartbeat = 0,
        errors = 0,
        line = "Boot complete — 1 services loaded, 0 driven by the shared Heartbeat",
    },
    client = {
        -- SampleController (no Update).
        loaded = 1,
        heartbeat = 0,
        errors = 0,
        line = "Boot complete — 1 modules loaded, 0 driven by the shared Heartbeat",
    },
}

GateData.MOUNTED_TESTS = {
    ["tests/RegressionIndex.lua"] = { "ServerScriptService.RegressionIndex" },
    ["tests/GateRunner.lua"] = {
        "ServerScriptService.GateRunner",
        "StarterPlayer.StarterPlayerScripts.GateRunner",
    },
    ["tests/GateData.lua"] = {
        "ServerScriptService.GateData",
        "StarterPlayer.StarterPlayerScripts.GateData",
    },
}

return GateData
