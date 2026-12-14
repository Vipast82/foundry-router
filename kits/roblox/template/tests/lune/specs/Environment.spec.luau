--!nocheck
-- Environment.spec.luau — the live / test / studio rule and the store-name helper
-- (src/shared/Util/Environment.lua) over the shipped Config/Environment.lua.
return function(T, L)
    local Environment = L.require("src/shared/Util/Environment.lua")
    local Cfg = L.require("src/shared/Config/Environment.lua")

    local function cfg(over)
        local c = table.clone(Cfg)
        for k, v in over or {} do
            c[k] = v
        end
        return c
    end

    T.test("the shipped config has no mistakes", function()
        local errs = Environment.validate(Cfg)
        T.eq(#errs, 0, table.concat(errs, "; "))
    end)

    T.test("studio wins, an unknown game is never live", function()
        T.eq((Environment.resolve({ isStudio = true, gameId = 1, placeId = 2 }, Cfg)), "studio")
        local env, reason = Environment.resolve({ isStudio = false, gameId = 123, placeId = 456 }, cfg({ LiveGameId = nil }))
        T.eq(env, "test")
        T.eq(reason, "unconfigured")
    end)

    T.test("test is checked before live", function()
        local c = cfg({ LiveGameId = 77, TestGameIds = { 77 }, LivePlaceIds = {}, TestPlaceIds = {} })
        T.eq((Environment.resolve({ isStudio = false, gameId = 77, placeId = 1 }, c)), "test")
        local live = cfg({ LiveGameId = 77, TestGameIds = { 88 }, LivePlaceIds = {}, TestPlaceIds = {} })
        T.eq((Environment.resolve({ isStudio = false, gameId = 77, placeId = 1 }, live)), "live")
    end)

    T.test("store names: exact on live, suffixed elsewhere, unknown keys error", function()
        T.eq(Environment.storeName("PlayerProfile", "live", Cfg), Cfg.Stores.PlayerProfile)
        T.eq(Environment.storeName("PlayerProfile", "test", Cfg), Cfg.Stores.PlayerProfile .. "_test")
        T.eq(Environment.storeName("LiveConfig", "studio", Cfg), Cfg.ConfigStores.LiveConfig .. "_studio")
        T.throws(function()
            Environment.storeName("NoSuchStore", "live", Cfg)
        end, "unknown store key")
    end)

    T.test("a test option is always off on live", function()
        local c = cfg({ TestOptions = { ShowBanner = true, TestProductIds = {}, TestBadgeIds = {} } })
        T.eq(Environment.option("ShowBanner", "test", c), true)
        T.eq(Environment.option("ShowBanner", "live", c), false)
    end)
end
