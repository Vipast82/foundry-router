--!strict
-- Environment.lua — which Roblox experience is LIVE and which is TEST, and the ONE list of
-- persistent store names. The ids come from Config/GameConfig.lua (the same values as game.toml).
-- The logic is src/shared/Util/Environment.lua; the owner's steps are
-- docs/runbooks/TEST_EXPERIENCE.md.
--
-- The rule (Util/Environment.resolve):
--   Studio (RunService:IsStudio())                      -> "studio"
--   PlaceId in TestPlaceIds, or GameId in TestGameIds   -> "test"
--   GameId == LiveGameId (and, if LivePlaceIds is not
--   empty, PlaceId in LivePlaceIds)                     -> "live"
--   anything else (ids not filled in yet, a copy, ...)  -> "test"   never "live" (fail safe)
-- Test is checked BEFORE live, so an id listed on both sides counts as test.
--
-- Store names: "live" uses each name EXACTLY as written below, so existing saves keep loading.
-- "test" and "studio" append "_test" / "_studio" (e.g. PlayerProfile_test), so a test or Studio
-- server never reads or writes a live save, even inside the live experience.
--
-- IMPORTANT: the live universe id (game.toml [ids] live_universe, GameConfig.LiveUniverseId)
-- MUST be filled in before the live experience opens to players. While it is 0, the live
-- experience resolves to "test".

local GameConfig = require(script.Parent:WaitForChild("GameConfig"))

local function idOrNil(v: any): number?
    if type(v) == "number" and v > 0 then
        return v
    end
    return nil
end

local function listOf(v: any): { number }
    local id = idOrNil(v)
    return if id then { id } else {}
end

local Environment = {
    -- LIVE experience. GameId = the experience's Universe ID. nil until the live experience exists.
    LiveGameId = idOrNil(GameConfig.LiveUniverseId),
    -- Optional: limit "live" to these place ids inside the live experience. Empty = every place in
    -- the live experience that is not listed in TestPlaceIds.
    LivePlaceIds = listOf(GameConfig.LivePlaceId),

    -- TEST experience (a second experience). Every place in these universes is "test".
    TestGameIds = listOf(GameConfig.TestUniverseId),
    -- A test PLACE inside any experience.
    TestPlaceIds = listOf(GameConfig.TestPlaceId),

    -- Every DataStore / OrderedDataStore / MemoryStore name the game uses. The key is the id code
    -- passes to Util/Environment.storeName; the value is the EXACT live name. Never rename a value:
    -- live saves are stored under it. A new store adds a row here. Roblox caps a data store name
    -- at 50 characters. tools/assets/roblox_cloud.py reads this table and the two below it
    -- (erase-user): a store without a row in all three stops an erasure request.
    Stores = {
        PlayerProfile = "PlayerProfile", -- the player's saved profile (rename before first live use)
    },

    -- The exact key a player's entry has in each store. {UserId} stands for the user id, written
    -- as Roblox's own right-to-erasure templates want it. The code that saves must use the same
    -- key: a wrong format here finds nothing to erase.
    StoreKeys = {
        PlayerProfile = "player_{UserId}",
    },

    -- "standard" (DataStore, ProfileStore), "ordered" (OrderedDataStore) or "memory" (MemoryStore:
    -- its items expire by themselves and are not erased by the tool).
    StoreKinds = {
        PlayerProfile = "standard",
    },

    -- Stores that hold no player data (owner-written switches). Util/Environment.storeName
    -- resolves them like Stores (same suffixes), but tools/assets/roblox_cloud.py erase-user reads
    -- only the Stores table above, so a config store is never swept by an erasure request.
    ConfigStores = {
        LiveConfig = "LiveConfig", -- the owner's live switches (docs/runbooks/LIVE_SWITCHES.md)
    },

    -- Name suffix per non-live environment. Live has none (exact names above).
    Suffixes = {
        test = "_test",
        studio = "_studio",
    },

    -- Test-only behaviour. Every switch ships OFF, and Util/Environment.option returns false on a
    -- live server whatever is written here.
    TestOptions = {
        -- A small "TEST SERVER" strip at the top of the screen (Runtime.client.lua).
        ShowBanner = false,
        -- Sell TEST developer products / passes created in the test experience (live product ids
        -- cannot be bought there). Keys = the game's store item keys.
        UseTestProductIds = false,
        TestProductIds = {} :: { [string]: number },
        -- Award TEST badges created in the test experience (a badge can only be awarded in its
        -- own experience). Keys = the game's badge keys.
        UseTestBadgeIds = false,
        TestBadgeIds = {} :: { [string]: number },
    },
}

return Environment
