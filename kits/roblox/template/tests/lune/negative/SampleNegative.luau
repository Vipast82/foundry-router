--!nocheck
-- SampleNegative.luau — wrong facts about the sample service, on purpose. Each test must FAIL;
-- if one passes, the sample spec could not catch that mistake.
return function(T, L)
    local luau = require("@lune/luau")
    local Harness = luau.load(L.readFile("tests/lune/lib/ServiceHarness.luau"), {
        debugName = "tests/lune/lib/ServiceHarness.luau",
    })()
    local function rig()
        local h = Harness.new(L, {})
        local svc = h:load("src/server/Services/SampleService.lua", "SampleService")
        svc:Init()
        svc:Start()
        return h, svc, h:player(2002)
    end

    T.test("bump(2) from 0 gives 3 (wrong: it gives 2)", function()
        local _, svc, p = rig()
        T.eq(svc:Bump(p, 2), 3)
    end)
    T.test("an amount above MAX_STEP is accepted (wrong: it is refused)", function()
        local _, svc, p = rig()
        T.ok(svc:Bump(p, svc.MAX_STEP + 1) ~= nil)
    end)
    T.test("the counter survives the player leaving (wrong: it is dropped)", function()
        local h, svc, p = rig()
        svc:Bump(p, 1)
        h.Players.PlayerRemoving:Fire(p)
        T.eq(svc:Get(p), 1)
    end)
end
