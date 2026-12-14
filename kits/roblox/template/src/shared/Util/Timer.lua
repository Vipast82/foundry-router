--!nonstrict
-- Timer: explicit-step countdown timers.
--
-- No internal per-frame connections (ARCHITECTURE.md §3): the owner — usually
-- a service's Update(dt), itself driven by ServiceLoader's single Heartbeat —
-- calls :Step(dt) each tick. That keeps timers testable and the per-frame
-- budget in one place.
--
-- API:
--   local Timer = require(Shared.Util.Timer)
--   local t = Timer.New(2, function() ... end)  -- 2s countdown, optional callback
--   t:Step(dt)          -- advance; returns true on the step that completes it
--   t:Remaining()       -- seconds left (0 once complete)
--   t:IsComplete()      -- true once the countdown hit zero
--   t:Cancel()          -- stop and discard; the callback is never run
--
-- Step semantics: stepping past the expiry completes on that step (the
-- callback fires exactly once, in the same call). Stepping a complete or
-- cancelled timer is a no-op.

local Timer = {}
Timer.__index = Timer

function Timer.New(seconds, onExpire)
    assert(typeof(seconds) == "number" and seconds >= 0, "Timer.New expects seconds >= 0")
    if onExpire ~= nil then
        assert(typeof(onExpire) == "function", "Timer.New callback must be a function")
    end
    local self = setmetatable({}, Timer)
    self._remaining = seconds
    self._onExpire = onExpire
    self._complete = false
    self._cancelled = false
    return self
end

-- Returns true on the step that completes the countdown, false otherwise.
function Timer:Step(dt)
    if self._complete or self._cancelled or dt <= 0 then
        return self._complete
    end
    self._remaining = self._remaining - dt
    if self._remaining <= 0 then
        self._remaining = 0
        self._complete = true
        local onExpire = self._onExpire
        self._onExpire = nil -- exactly once, even if Step is called again
        if onExpire ~= nil then
            onExpire()
        end
        return true
    end
    return false
end

function Timer:Remaining()
    return self._remaining
end

function Timer:IsComplete()
    return self._complete
end

function Timer:Cancel()
    if self._cancelled or self._complete then
        return
    end
    self._cancelled = true
    self._remaining = 0
    self._onExpire = nil
end

return Timer
