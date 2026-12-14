--!nonstrict
-- Runtime.client.lua — the single LocalScript in the project (docs/ARCHITECTURE.md).
--
-- Boot sequence (in this order, in this file):
--   1. Net: WaitForChild the Remotes folder + each declared remote (created
--      by the server before any client script runs, but we still WaitForChild
--      to be safe across replication ordering).
--   2. ControllerLoader: require/sort/init/start every client module in
--      Controllers/ and UI/ and own the single client Heartbeat connection.
--
-- This file is the ONLY place in the project that touches ControllerLoader
-- and Net on the client side.

local ReplicatedStorage = game:GetService("ReplicatedStorage")
local Shared = ReplicatedStorage:WaitForChild("Shared")

-- Requiring Net on the client is what waits for the Remotes folder (side
-- effect). It is required for that effect, not for a return value.
require(Shared:WaitForChild("Net"):WaitForChild("Net"))

-- Test only: a "TEST SERVER" strip on the test experience / in Studio. Gated twice:
-- Config/Environment.TestOptions.ShowBanner (ships false) AND Environment.option, which is false
-- on a live server whatever the config says. Not a controller (no boot-count change).
do
    local Config = Shared:WaitForChild("Config")
    local EnvConfig = require(Config:WaitForChild("Environment"))
    local Environment = require(Shared:WaitForChild("Util"):WaitForChild("Environment"))
    local okS, studio = pcall(function()
        return game:GetService("RunService"):IsStudio()
    end)
    local isStudio = nil
    if okS and type(studio) == "boolean" then
        isStudio = studio
    end
    local env = Environment.resolve({ isStudio = isStudio, gameId = game.GameId, placeId = game.PlaceId }, EnvConfig)
    if Environment.option("ShowBanner", env, EnvConfig) then
        local playerGui = game:GetService("Players").LocalPlayer:WaitForChild("PlayerGui")
        local gui = Instance.new("ScreenGui")
        gui.Name = "EnvironmentBanner"
        gui.ResetOnSpawn = false
        gui.DisplayOrder = 1000
        gui.IgnoreGuiInset = false
        local label = Instance.new("TextLabel")
        label.Name = "Banner"
        label.AnchorPoint = Vector2.new(0.5, 0)
        label.Position = UDim2.fromScale(0.5, 0)
        label.Size = UDim2.fromOffset(520, 22)
        label.BackgroundColor3 = Color3.fromRGB(196, 32, 32)
        label.BackgroundTransparency = 0.15
        label.TextColor3 = Color3.fromRGB(255, 255, 255)
        label.Font = Enum.Font.GothamBold
        label.TextScaled = true
        label.Active = false
        label.Text = ("TEST SERVER (%s)"):format(env)
        label.Parent = gui
        gui.Parent = playerGui
        print(("[Environment] client banner shown (%s)"):format(env))
    end
end

local ControllerLoader = require(script.Parent:WaitForChild("ControllerLoader"))
ControllerLoader:Boot()
