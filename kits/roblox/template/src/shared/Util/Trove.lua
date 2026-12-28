--!nonstrict
-- Trove: a named bucket of objects that are cleaned up in one call.
--
-- API:
--   local Trove = require(Shared.Util.Trove)
--   local trove = Trove.new()
--   trove:Add(instance)                          -- cleaned via instance:Destroy()
--   trove:Add(instance, "Remove")                 -- cleaned via instance:Remove()
--   trove:Add(function() ... end)                 -- cleaned by being called
--   trove:Add({ Destroy = function() ... end })   -- cleaned via :Destroy()
--   local conn = trove:Connect(sig, fn)           -- connection is cleaned on :Clean()
--   trove:Clean()                                 -- runs every registered cleanup,
--                                                 -- clears the bucket, trove is reusable
--   trove:Destroy()                               -- Clean() plus marks the trove dead
--
-- Order: cleanups run in registration order. A trove may be cleaned multiple
-- times; after Clean() it is empty again.
--
-- Cleanup is best-effort per entry: one entry's error is printed and does not
-- stop the rest, so a single broken teardown never strands the rest of a scene.

local Trove = {}
Trove.__index = Trove

function Trove.new(): Trove
    local self = setmetatable({}, Trove)
    self._entries = {} -- array of { obj = <object>, method = <string | nil> }
    self._destroyed = false
    return self
end

function Trove:Add(obj, method)
    assert(obj ~= nil and obj ~= false, "Trove:Add expects a non-nil object")
    if self._destroyed then
        error("Trove:Add on a destroyed trove", 3)
    end
    table.insert(self._entries, { obj = obj, method = method })
    return obj
end

-- Add a connection to a signal to the trove and return the connection, so
-- call sites can still hold it if they need an early Disconnect.
function Trove:Connect(signal, fn)
    assert(signal ~= nil and signal.Connect ~= nil, "Trove:Connect expects a signal with :Connect")
    assert(typeof(fn) == "function", "Trove:Connect expects a function")
    return self:Add(signal:Connect(fn))
end

function Trove:_cleanEntry(entry)
    local obj, method = entry.obj, entry.method
    if obj == nil or obj == false then
        return
    end
    local kind = typeof(obj)
    if kind == "function" then
        obj()
    elseif kind == "RBXScriptConnection" then
        obj:Disconnect()
    elseif kind == "Instance" then
        local fn = method and obj[method] or obj.Destroy
        if fn ~= nil then
            fn(obj)
        end
    elseif kind == "table" then
        -- A Signal connection is a plain table exposing :Disconnect; other
        -- registered objects expose :Destroy. Prefer Disconnect so connection
        -- tables are torn down, then fall back to Destroy.
        local fn = method and obj[method] or (obj.Disconnect or obj.Destroy)
        if typeof(fn) == "function" then
            fn(obj)
        end
    end
end

function Trove:Clean()
    local entries = self._entries
    self._entries = {}
    for _, entry in ipairs(entries) do
        local ok, err = pcall(self._cleanEntry, self, entry)
        if not ok then
            warn(("Trove:Clean: cleanup failed: %s"):format(tostring(err)))
        end
    end
end

function Trove:Destroy()
    if self._destroyed then
        return
    end
    self:Clean()
    self._destroyed = true
end

return Trove
