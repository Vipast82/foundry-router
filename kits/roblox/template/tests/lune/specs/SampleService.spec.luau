--!nocheck
-- SampleService.spec.luau — the REAL src/server/Services/SampleService.lua under
-- tests/lune/lib/ServiceHarness.luau: bump adds, bad amounts are refused, the total is capped,
-- and a leaving player's counter is dropped. Replace it with the game's first real spec.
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
        return h, svc, h:player(1001)
    end

    T.test("bump adds a whole amount", function()
        local _, svc, p = rig()
        T.eq(svc:Bump(p, 2), 2)
        T.eq(svc:Bump(p, 3), 5)
        T.eq(svc:Get(p), 5)
    end)

    T.test("a bad amount is refused and changes nothing", function()
        local _, svc, p = rig()
        svc:Bump(p, 1)
        for _, bad in { 0, -1, svc.MAX_STEP + 1 } do
            local total, reason = svc:Bump(p, bad)
            T.eq(total, nil, "amount " .. tostring(bad))
            T.eq(reason, "out_of_range")
        end
        for _, bad in { 1.5, 0 / 0, "2" } do
            local total, reason = svc:Bump(p, bad)
            T.eq(total, nil)
            T.eq(reason, "not_whole")
        end
        T.eq(svc:Get(p), 1)
    end)

    T.test("the total is capped at MAX_TOTAL", function()
        local _, svc, p = rig()
        for _ = 1, 20 do
            svc:Bump(p, svc.MAX_STEP)
        end
        T.eq(svc:Get(p), svc.MAX_TOTAL)
    end)

    T.test("no player, no counter", function()
        local _, svc = rig()
        local total, reason = svc:Bump(nil, 1)
        T.eq(total, nil)
        T.eq(reason, "no_player")
    end)

    T.test("a leaving player's counter is dropped", function()
        local h, svc, p = rig()
        svc:Bump(p, 4)
        h.Players.PlayerRemoving:Fire(p)
        T.eq(svc:Get(p), 0)
    end)
end
