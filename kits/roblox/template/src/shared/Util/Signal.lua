--!nonstrict
-- Signal: a minimal, dependency-free event signal.
--
-- API:
--   local Signal = require(Shared.Util.Signal)
--   local sig = Signal.new()
--   local conn = sig:Connect(fn)      -- fn receives the args of :Fire
--   sig:Once(fn)                      -- like Connect, auto-disconnects after first fire
--   sig:Fire(a, b, c)                 -- invokes all live connections in connect order
--   sig:Destroy()                     -- disconnects everything, makes the signal dead
--
-- Connections are plain tables with a :Disconnect() method (RBXScriptConnection
-- compatible surface: Disconnect, Connect are the only members any caller may
-- rely on). Connections are NOT Roblox connections — they never yield and are
-- safe to disconnect from inside their own callback.

local Signal = {}
Signal.__index = Signal

function Signal.new(): Signal
    local self = setmetatable({}, Signal)
    -- _live holds connections in connect order; _next is a free-list so ids
    -- stay stable even after mid-flight disconnects.
    self._live = {}
    self._nextId = 1
    self._destroyed = false
    return self
end

function Signal:Connect(fn)
    assert(typeof(fn) == "function", "Signal:Connect expects a function, got " .. typeof(fn))
    if self._destroyed then
        error("Signal:Connect on a destroyed signal", 3)
    end
    local selfRef = self
    local id = selfRef._nextId
    selfRef._nextId = selfRef._nextId + 1
    local conn = {
        _id = id,
        _fn = fn,
        _disconnected = false,
    }
    conn.Disconnect = function()
        if not conn._disconnected and not selfRef._destroyed then
            conn._disconnected = true
            selfRef._live[id] = nil
        end
    end
    self._live[id] = conn
    return conn
end

function Signal:Once(fn)
    assert(typeof(fn) == "function", "Signal:Once expects a function, got " .. typeof(fn))
    -- Declare `conn` first and assign on the following line so the wrapper
    -- closure closes over the variable (populated once Connect returns) rather
    -- than reading its pre-assignment nil value.
    local conn
    conn = self:Connect(function(...)
        if conn then
            conn.Disconnect()
        end
        return fn(...)
    end)
    return conn
end

function Signal:Fire(...)
    if self._destroyed then
        return
    end
    -- Snapshot ids first so a callback can disconnect itself (or others)
    -- without corrupting the iteration.
    local ids = {}
    for id in pairs(self._live) do
        table.insert(ids, id)
    end
    table.sort(ids)
    for _, id in ipairs(ids) do
        local conn = self._live[id]
        if conn and not conn._disconnected then
            local ok, err = pcall(conn._fn, ...)
            if not ok then
                warn("[Signal] listener error: " .. tostring(err))
            end
        end
    end
end

function Signal:Destroy()
    if self._destroyed then
        return
    end
    self._destroyed = true
    for id in pairs(self._live) do
        self._live[id]._disconnected = true
    end
    self._live = {}
end

return Signal
