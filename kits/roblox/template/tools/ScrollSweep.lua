--!nonstrict
-- tools/ScrollSweep.lua
--
-- UI scroll-sweep helper for automated UI capture tests.
--
-- Runs in the Studio runtime (client side) during a playtest, driven from
-- the MCP eval tools. Each sweep step pairs with one tools\capture-window.ps1
-- capture of the Studio window; the FNV-1a hashes on the per-step CAPTURE
-- lines must be DISTINCT (see capwin-lib.ps1, "scroll-sweep distinct-hashes
-- check") - identical hashes mean the scroll did not change what is on
-- screen (no-op scroll, wrong frame, or the UI is hidden).
--
-- Load it by wrapping the file contents in a closure (the chunk ends in a
-- `return`), e.g. from execute_luau / eval_client_runtime:
--
--   local ScrollSweep = (function()
--       <contents of tools/ScrollSweep.lua>
--   end)()
--   ScrollSweep:find("localplayer.PlayerGui.MainGui.CrittersList")
--   local plan = ScrollSweep:plan(5) -- 5 positions over the full scroll range
--   for _, step in ipairs(plan.steps) do
--       ScrollSweep:jump(step.index)
--       -- agent: run capture-window.ps1 here, record the CAPTURE hash
--   end
--   ScrollSweep:restore()
--
-- Flow per sweep: :find once, :plan once, :jump per capture, :restore at the
-- end. State (active frame, original CanvasPosition, current plan) is
-- module-local; a new :find resets it (and re-baselines the original
-- position, so do not re-:find mid-sweep).

local DEFAULT_STEPS = 5 -- sweep positions when :plan is called without one
local SETTLE_SECONDS = 0.6 -- wait after each jump so rendering + any TweenService
-- animation settles before the paired screenshot is taken

local ScrollSweep = {}

-- { frame, original, maxScrollY, steps = { {index, y, fraction}, ... } }
local state = nil

-- Resolve a ScrollingFrame from an instance or a dot-path string
-- ("localplayer.PlayerGui.X", "workspace.Y", "game.Z"). Returns it.
function ScrollSweep:find(target)
    local frame
    if typeof(target) == "Instance" and target:IsA("ScrollingFrame") then
        frame = target
    elseif type(target) == "string" then
        local parts = string.split(target, ".")
        if #parts < 2 then
            error("[ScrollSweep] path needs at least root.name, got '" .. target .. "'", 2)
        end
        local root = parts[1]:lower()
        if root == "game" then
            frame = game
        elseif root == "workspace" then
            frame = workspace
        elseif root == "localplayer" then
            frame = game:GetService("Players").LocalPlayer
        else
            error("[ScrollSweep] unknown path root '" .. parts[1] .. "' (use game, workspace, localplayer)", 2)
        end
        for i = 2, #parts do
            local child = frame:FindFirstChild(parts[i])
            if child == nil then
                error(("[ScrollSweep] no instance named '%s' under %s"):format(parts[i], frame:GetFullName()), 2)
            end
            frame = child
        end
        if not (typeof(frame) == "Instance" and frame:IsA("ScrollingFrame")) then
            error(("[ScrollSweep] %s is a %s, not a ScrollingFrame"):format(frame:GetFullName(), frame.ClassName), 2)
        end
    else
        error("[ScrollSweep] find() takes a ScrollingFrame or a dot-path string, got " .. type(target), 2)
    end
    state = { frame = frame, original = frame.CanvasPosition }
    return frame
end

-- Plan a vertical sweep: `steps` positions evenly spaced from the top of the
-- canvas to its bottom (default DEFAULT_STEPS, minimum 1). Only Y is swept;
-- the original CanvasPosition.X is preserved, and the original position is
-- kept for :restore. A non-scrollable frame (canvas <= window) yields
-- maxScrollY == 0 and a single zero-y step - the caller can skip captures.
function ScrollSweep:plan(steps)
    if state == nil then
        error("[ScrollSweep] :plan needs :find first", 2)
    end
    local frame = state.frame
    local count = steps or DEFAULT_STEPS
    if count < 1 then
        count = 1
    end
    local maxScrollY = math.max(0, frame.AbsoluteCanvasSize.Y - frame.AbsoluteWindowSize.Y)
    local entries = {}
    for i = 1, count do
        local fraction = count > 1 and (i - 1) / (count - 1) or 0
        entries[i] = { index = i, y = maxScrollY * fraction, fraction = fraction }
    end
    state.maxScrollY = maxScrollY
    state.steps = entries
    return {
        frame = frame,
        original = state.original,
        maxScrollY = maxScrollY,
        steps = entries,
    }
end

-- Jump to sweep position `index` (1-based, into the current plan), wait for
-- render settle, return the resulting CanvasPosition.
function ScrollSweep:jump(index)
    if state == nil or state.steps == nil then
        error("[ScrollSweep] :jump needs :find + :plan first", 2)
    end
    local step = state.steps[index]
    if step == nil then
        error(("[ScrollSweep] :jump index %d out of range (1..%d)"):format(index, #state.steps), 2)
    end
    state.frame.CanvasPosition = Vector2.new(state.original.X, step.y)
    task.wait(SETTLE_SECONDS)
    return state.frame.CanvasPosition
end

-- Return the frame to its pre-sweep CanvasPosition, wait for settle, and
-- clear the module state. Returns the restored CanvasPosition.
function ScrollSweep:restore()
    if state == nil then
        error("[ScrollSweep] :restore needs :find first", 2)
    end
    state.frame.CanvasPosition = state.original
    task.wait(SETTLE_SECONDS)
    local restored = state.frame.CanvasPosition
    state = nil
    return restored
end

return ScrollSweep
