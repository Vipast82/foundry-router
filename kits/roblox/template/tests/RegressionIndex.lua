--!strict
-- tests/RegressionIndex.lua — pure data: one entry per Studio check, in run order.
-- No Roblox API (loadable standalone under Lune) and mounted at ServerScriptService.RegressionIndex
-- (default.project.json) so GateRunner can require() it from the Edit datamodel. tools/gate.ps1
-- reads this file as text: keep one field per line, as below.
--
-- Per entry:
--   id          the suite id (gate.ps1 -Suites / -Regression use it)
--   file        tests/<file>.lua without the suffix; "checks/<name>" = the tests/checks/ folder mount
--   vm          primary VM: "edit" | "server" | "client" | "offstudio"; alsoVm = extra VMs
--   players     playtest client count (optional, default 1)
--   steps       "main" = a whole-file script (report printer), otherwise "<vm>.<expr>" in run order.
--               The expr is evaluated in that VM with S = the suite module and P1 = the real test
--               player (server: first player, client: LocalPlayer). A "<" in the expr marks a
--               DYNARG placeholder (a value pasted from an earlier step's output).
--   expectPass  how many lines the check's own EXPECTS list names (never the number the first run
--               happened to print); nil until its first green run (then it stays out of "full" and
--               a gate that selects it fails)
--   designedFails  FAIL lines that are expected (the negative control)
--   mutatesProfile  true when the suite changes saved player data (it must restore it)
--   notes       one line: what the suite proves
--   loader      "mounted" = require-able in-VM; "bridge" = run per the suite's header runbook
--   mounts      optional { <vm> = "<datamodel path>" }; checks/ rows get theirs below
--
-- Every check file names the PASS lines it prints, M.EXPECTS = { "...", ... }. With the next line the
-- gate fails a row whose expectPass is not the length of that list, or whose run misses one of them.
-- (A game made before kit 1.5.0 takes the line in the change that gives every check its list.)
local declaredLists = true

local entries = {
    {
        id = "SampleService",
        file = "checks/SampleService_check",
        vm = "server",
        steps = {
            "server.require(game:GetService(\"ServerScriptService\"):WaitForChild(\"Checks\"):WaitForChild(\"SampleService_check\")).bump()",
            "server.require(game:GetService(\"ServerScriptService\"):WaitForChild(\"Checks\"):WaitForChild(\"SampleService_check\")).negativeControl()",
        },
        expectPass = 4,
        designedFails = 1,
        mutatesProfile = false,
        notes = "The sample service in the running server: bump adds, a bad amount is refused, the total is capped, reset clears; negativeControl is the designed FAIL.",
        loader = "mounted",
    },
}

-- Named subsets (gate.ps1 -Regression subset:<name>, GateRunner.run("<name>")). Every id must have
-- a row above.
local subsets = {
    sample = { "SampleService" },
}

-- tests/checks/ folder mount: checks live in tests/checks/<name>.lua, one folder mounted at
-- ServerScriptService.Checks and StarterPlayer.StarterPlayerScripts.Checks (no
-- default.project.json change per check). A row with file = "checks/<name>" and no mounts table
-- gets both paths, found by name.
local CHECKS_FOLDER = "Checks"
local function checkMounts(file: string): { [string]: string }?
    local name = string.match(file, "^checks/([%w_]+)$")
    if name == nil then
        return nil
    end
    return {
        server = "ServerScriptService." .. CHECKS_FOLDER .. "." .. name,
        client = "StarterPlayer.StarterPlayerScripts." .. CHECKS_FOLDER .. "." .. name,
    }
end
for _, e in entries do
    if (e :: any).mounts == nil then
        (e :: any).mounts = checkMounts(e.file)
    end
end

return { entries = entries, subsets = subsets, declaredLists = declaredLists, checksFolder = CHECKS_FOLDER, checkMounts = checkMounts }
