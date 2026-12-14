--!strict
-- GameConfig.lua — the game's identity for in-place Luau, which cannot read files. Filled from
-- the same values as game.toml (the repo root); keep the two in step when an id changes.
-- 0 means not known yet. Config/Environment.lua turns these into the live / test rules.

return {
    Name = "{{GAME_NAME}}",
    ProjectId = "{{PROJECT_ID}}",
    TestUniverseId = {{TEST_UNIVERSE_ID}},
    TestPlaceId = {{TEST_PLACE_ID}},
    LiveUniverseId = {{LIVE_UNIVERSE_ID}},
    LivePlaceId = {{LIVE_PLACE_ID}},
}
