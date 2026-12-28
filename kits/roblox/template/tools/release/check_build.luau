--!nocheck
-- tools/release/check_build.luau - open a built release place and prove what it ships.
--   lune run tools/release/check_build.luau [tmp/release_place.rbxl]
-- Run from the repo root. Exit 1 on any FAIL line. Rules live in tools/release/BuildCheck.luau.
-- The place: a Rojo game builds it with `rojo build release.project.json -o tmp/release_place.rbxl`.
-- A game without Rojo saves its release place from Studio as .rbxl (docs/STUDIO_SYNC.md); that copy
-- must not hold the test mounts (Checks, GateRunner, GateData, RegressionIndex, TestLib).
local fs = require("@lune/fs")
local process = require("@lune/process")
local roblox = require("@lune/roblox")
local serde = require("@lune/serde")
local BuildCheck = require("./BuildCheck")

local placePath = process.args[1] or "tmp/release_place.rbxl"
if not fs.isFile(placePath) then
    print(
        "FAIL: "
            .. placePath
            .. " does not exist (rojo build release.project.json -o "
            .. placePath
            .. ", or save the release place from Studio)"
    )
    process.exit(1)
end

local assetFolders, materialVariants = {}, {}
if fs.isDir("assets/roblox") then
    for _, name in fs.readDir("assets/roblox") do
        if fs.isDir("assets/roblox/" .. name) and name ~= "MaterialService" then
            table.insert(assetFolders, name)
        end
    end
end
if fs.isDir("assets/roblox/MaterialService") then
    for _, name in fs.readDir("assets/roblox/MaterialService") do
        local stem = name:match("^(.-)%.rbxmx?$")
        if stem then
            table.insert(materialVariants, stem)
        end
    end
end
table.sort(assetFolders)
table.sort(materialVariants)

local allow = serde.decode("json", fs.readFile("tools/release/require_allow.json")).rows
local game = roblox.deserializePlace(fs.readFile(placePath))
local result = BuildCheck.check(game, { assetFolders = assetFolders, materialVariants = materialVariants }, allow)
for _, l in result.lines do
    print(l)
end
print(result.ok and "CHECK_BUILD PASS" or "CHECK_BUILD FAIL")
process.exit(result.ok and 0 or 1)
