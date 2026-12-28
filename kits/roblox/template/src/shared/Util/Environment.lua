--!strict
-- Environment.lua — live / test / studio, and the ONE helper every persistent store name
-- goes through. PURE: no requires, no game access. The caller reads the engine
-- (RunService:IsStudio(), game.GameId, game.PlaceId) and hands in Config/Environment, so Lune proves
-- the whole matrix (tests/lune/specs/Environment.spec.luau).
--
--   resolve(info, cfg) -> env, reason      info = { isStudio, gameId, placeId }
--   storeName(key, env, cfg) -> name       live: cfg.Stores[key] exactly; else name .. suffix
--   option(name, env, cfg) -> boolean      a TestOptions switch; ALWAYS false on live
--   testId(kind, key, liveId, env, cfg)    a test product / badge id, or liveId
--   withTestProductIds(storeCfg, env, cfg) a Config/Store copy with test ids (same table on live)
--   validate(cfg) -> { string }            config mistakes (empty = fine)
--   describe(env, reason, info, cfg) -> string   the boot log line
--   robuxIds(storeCfg, info, env, cfg) -> { [itemKey] = id }   the Robux id to sell each
--                                          Store item with on THIS server (absent = button hidden)
local Environment = {}

Environment.ENVIRONMENTS = { "live", "test", "studio" }
Environment.MAX_STORE_NAME = 50 -- Roblox data store name limit (error-codes-and-limits doc)

local KNOWN = { live = true, test = true, studio = true }

local function isId(v: any): boolean
    return type(v) == "number" and v == v and v > 0 and v % 1 == 0 and v < math.huge
end

local function listHas(list: any, v: any): boolean
    if type(list) ~= "table" or not isId(v) then
        return false
    end
    for _, x in list do
        if x == v then
            return true
        end
    end
    return false
end

function Environment.isKnown(env: any): boolean
    return KNOWN[env] == true
end

-- The fail-safe rule (header of Config/Environment). Only an exact, configured live id gives "live".
function Environment.resolve(info: any, cfg: any): (string, string)
    if type(info) ~= "table" or type(cfg) ~= "table" then
        return "test", "bad_input"
    end
    if info.isStudio == true then
        return "studio", "studio"
    end
    if info.isStudio ~= false then
        -- the caller could not tell: never live
        return "test", "bad_input"
    end
    local gameId, placeId = info.gameId, info.placeId
    if listHas(cfg.TestPlaceIds, placeId) then
        return "test", "test_place"
    end
    if listHas(cfg.TestGameIds, gameId) then
        return "test", "test_game"
    end
    if isId(cfg.LiveGameId) and gameId == cfg.LiveGameId then
        local places = cfg.LivePlaceIds
        if type(places) ~= "table" or #places == 0 or listHas(places, placeId) then
            return "live", "live_game"
        end
        return "test", "live_game_other_place"
    end
    if not isId(cfg.LiveGameId) then
        return "test", "unconfigured"
    end
    return "test", "unknown_game"
end

-- The ONE store-name helper. key = a Config/Environment.Stores key. An unknown key or environment
-- errors (a typo must never open a fresh, empty store).
function Environment.storeName(key: string, env: string, cfg: any): string
    local stores = type(cfg) == "table" and cfg.Stores or nil
    local base = type(stores) == "table" and stores[key] or nil
    if base == nil then
        -- a config store (no user data in it) lives in ConfigStores, which the erasure tool never reads
        local configStores = type(cfg) == "table" and cfg.ConfigStores or nil
        base = type(configStores) == "table" and configStores[key] or nil
    end
    if type(base) ~= "string" or base == "" then
        error(
            ("[Environment] unknown store key %q (add it to Config/Environment.Stores or .ConfigStores)"):format(
                tostring(key)
            ),
            2
        )
    end
    if not KNOWN[env] then
        error(("[Environment] unknown environment %q"):format(tostring(env)), 2)
    end
    if env == "live" then
        return base
    end
    local suffix = type(cfg.Suffixes) == "table" and cfg.Suffixes[env] or nil
    if type(suffix) ~= "string" or suffix == "" then
        error(("[Environment] no store suffix for %q"):format(env), 2)
    end
    return base .. suffix
end

-- A TestOptions switch. false on live (and on an unknown env) whatever the config says.
function Environment.option(name: string, env: string, cfg: any): boolean
    if env == "live" or not KNOWN[env] then
        return false
    end
    local opts = type(cfg) == "table" and cfg.TestOptions or nil
    return type(opts) == "table" and opts[name] == true
end

local ID_KINDS = {
    product = { flag = "UseTestProductIds", map = "TestProductIds" },
    badge = { flag = "UseTestBadgeIds", map = "TestBadgeIds" },
}

-- kind = "product" | "badge". Returns the TEST id for `key` when the switch is on, this is not live,
-- and a valid test id is configured; otherwise liveId unchanged.
function Environment.testId(kind: string, key: string, liveId: any, env: string, cfg: any): any
    local k = ID_KINDS[kind]
    if k == nil or not Environment.option(k.flag, env, cfg) then
        return liveId
    end
    local map = cfg.TestOptions[k.map]
    local id = type(map) == "table" and map[key] or nil
    if isId(id) then
        return id
    end
    return liveId
end

-- A store config with every Robux productId swapped for its test id. Returns the SAME
-- table (no copy) when nothing is swapped, so the live path is byte-for-byte the shipped config.
function Environment.withTestProductIds(storeCfg: any, env: string, cfg: any): any
    if not Environment.option("UseTestProductIds", env, cfg) or type(storeCfg) ~= "table" then
        return storeCfg
    end
    local items = storeCfg.Items
    if type(items) ~= "table" then
        return storeCfg
    end
    local outItems = {}
    local changed = false
    for key, item in items do
        local robux = type(item) == "table" and item.Robux or nil
        if type(robux) == "table" then
            local id = Environment.testId("product", key, robux.productId, env, cfg)
            if id ~= robux.productId then
                local r = table.clone(robux)
                r.productId = id
                local it = table.clone(item)
                it.Robux = r
                outItems[key] = it
                changed = true
            else
                outItems[key] = item
            end
        else
            outItems[key] = item
        end
    end
    if not changed then
        return storeCfg
    end
    local out = table.clone(storeCfg)
    out.Items = outItems
    return out
end

-- Config mistakes. Empty list = fine. Lune runs it on the shipped config.
-- Which Robux id each store config item is sold with on THIS server.
-- A Developer Product / Game Pass can only be bought and processed inside the universe that owns it,
-- so Config/Store's ids (the LIVE experience's, Store.RobuxUniverseId) are used only when
-- info.gameId == Store.RobuxUniverseId (any environment: Studio on the live place can test-buy). Any
-- other universe gets the TEST id from Config/Environment.TestOptions (UseTestProductIds +
-- TestProductIds, never on live) or nothing. An item absent from the result shows no Robux button,
-- and ProcessReceipt / the Game Pass check never index it. Returns { [itemKey] = id }.
function Environment.robuxIds(storeCfg: any, info: any, env: string, cfg: any): { [string]: number }
    local out: { [string]: number } = {}
    local items = type(storeCfg) == "table" and storeCfg.Items or nil
    if type(items) ~= "table" then
        return out
    end
    local home = type(info) == "table" and isId(info.gameId) and info.gameId == storeCfg.RobuxUniverseId
    for key, item in items do
        local robux = type(item) == "table" and item.Robux or nil
        if type(robux) == "table" then
            local id = nil
            if home then
                id = robux.productId
            else
                local testId = Environment.testId("product", key, nil, env, cfg)
                id = testId
            end
            if isId(id) then
                out[key] = id
            end
        end
    end
    return out
end

function Environment.validate(cfg: any): { string }
    local errs = {}
    local function bad(fmt: string, ...)
        table.insert(errs, fmt:format(...))
    end
    if type(cfg) ~= "table" then
        return { "config is not a table" }
    end
    if cfg.LiveGameId ~= nil and not isId(cfg.LiveGameId) then
        bad("LiveGameId must be nil or a positive integer, got %s", tostring(cfg.LiveGameId))
    end
    for _, field in { "LivePlaceIds", "TestGameIds", "TestPlaceIds" } do
        local list = cfg[field]
        if type(list) ~= "table" then
            bad("%s must be a list", field)
        else
            for i, v in list do
                if not isId(v) then
                    bad("%s[%s] must be a positive integer, got %s", field, tostring(i), tostring(v))
                end
            end
        end
    end
    if listHas(cfg.TestGameIds, cfg.LiveGameId) then
        bad("LiveGameId %s is also in TestGameIds", tostring(cfg.LiveGameId))
    end
    if type(cfg.LivePlaceIds) == "table" then
        for _, p in cfg.LivePlaceIds do
            if listHas(cfg.TestPlaceIds, p) then
                bad("place %s is in both LivePlaceIds and TestPlaceIds", tostring(p))
            end
        end
    end
    local suffixes = cfg.Suffixes
    if type(suffixes) ~= "table" then
        bad("Suffixes missing")
        suffixes = {}
    end
    for _, env in { "test", "studio" } do
        if type(suffixes[env]) ~= "string" or suffixes[env] == "" then
            bad("Suffixes.%s must be a non-empty string", env)
        end
    end
    if suffixes.live ~= nil then
        bad("Suffixes.live must not exist: live keeps the exact store names")
    end
    if suffixes.test ~= nil and suffixes.test == suffixes.studio then
        bad("Suffixes.test and Suffixes.studio must differ")
    end
    if type(cfg.Stores) ~= "table" then
        bad("Stores missing")
    else
        local seen = {}
        for key, name in cfg.Stores do
            if type(name) ~= "string" or name == "" then
                bad("Stores.%s must be a non-empty string", tostring(key))
            else
                if seen[name] then
                    bad("store name %q is used by both %s and %s", name, seen[name], tostring(key))
                end
                seen[name] = tostring(key)
                for _, env in { "test", "studio" } do
                    local s = suffixes[env]
                    if type(s) == "string" and #name + #s > Environment.MAX_STORE_NAME then
                        bad("Stores.%s + %q is longer than %d characters", tostring(key), s, Environment.MAX_STORE_NAME)
                    end
                end
            end
        end
    end
    if cfg.ConfigStores ~= nil then
        if type(cfg.ConfigStores) ~= "table" then
            bad("ConfigStores must be a table")
        else
            local taken = {}
            if type(cfg.Stores) == "table" then
                for _, name in cfg.Stores do
                    taken[name] = true
                end
            end
            for key, name in cfg.ConfigStores do
                if type(name) ~= "string" or name == "" then
                    bad("ConfigStores.%s must be a non-empty string", tostring(key))
                else
                    if taken[name] or (type(cfg.Stores) == "table" and cfg.Stores[key] ~= nil) then
                        bad("ConfigStores.%s collides with a Stores row", tostring(key))
                    end
                    taken[name] = true
                    for _, env in { "test", "studio" } do
                        local s = suffixes[env]
                        if type(s) == "string" and #name + #s > Environment.MAX_STORE_NAME then
                            bad(
                                "ConfigStores.%s + %q is longer than %d characters",
                                tostring(key),
                                s,
                                Environment.MAX_STORE_NAME
                            )
                        end
                    end
                end
            end
        end
    end
    local opts = cfg.TestOptions
    if type(opts) ~= "table" then
        bad("TestOptions missing")
    else
        for _, k in ID_KINDS do
            local map = opts[k.map]
            if type(map) ~= "table" then
                bad("TestOptions.%s must be a table", k.map)
            else
                for key, id in map do
                    if not isId(id) then
                        bad("TestOptions.%s.%s must be a positive integer", k.map, tostring(key))
                    end
                end
            end
        end
    end
    return errs
end

-- One line for the server / client log: "[Environment] test (unconfigured) GameId=0 PlaceId=0 ...".
function Environment.describe(env: string, reason: string, info: any, cfg: any): string
    local i = type(info) == "table" and info or {}
    local ok, store = pcall(function()
        return Environment.storeName("PlayerProfile", env, cfg)
    end)
    return ("[Environment] %s (%s) GameId=%s PlaceId=%s profileStore=%s"):format(
        tostring(env),
        tostring(reason),
        tostring(i.gameId),
        tostring(i.placeId),
        ok and store or "?"
    )
end

return Environment
