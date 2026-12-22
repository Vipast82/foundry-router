--!nocheck
-- T.luau — the tiny assertion API every Lune spec uses.
--
-- A spec file (tests/lune/specs/<Name>.spec.luau) returns ONE function:
--     return function(T, L)          -- T = this module, L = tests/lune/lib/Loader.luau
--         local Rng = L.require("src/shared/Util/Rng.lua")
--         T.test("same seed gives the same sequence", function()
--             T.eq(Rng.New(7):Int(1, 100), Rng.New(7):Int(1, 100))
--         end)
--     end
-- Each T.test runs in its own pcall: one failure never hides the next. Messages say what was
-- expected and what came back, so the FAIL line alone tells you where to look.

local T = {}
T._tests = {}

function T.test(name, fn)
    table.insert(T._tests, { name = name, fn = fn })
end

local function show(v)
    if type(v) == "string" then
        return string.format("%q", v)
    end
    return tostring(v)
end

function T.ok(cond, msg)
    if not cond then
        error(msg or "expected a truthy value", 2)
    end
end

function T.eq(actual, expected, msg)
    if actual ~= expected then
        error(("%sexpected %s, got %s"):format(msg and (msg .. ": ") or "", show(expected), show(actual)), 2)
    end
end

function T.near(actual, expected, eps, msg)
    if type(actual) ~= "number" or not (math.abs(actual - expected) <= (eps or 1e-9)) then -- NaN is never near
        error(
            ("%sexpected %s ± %s, got %s"):format(msg and (msg .. ": ") or "", show(expected), show(eps), show(actual)),
            2
        )
    end
end

local function deepEq(a, b, path, seen)
    if a == b then
        return true
    end
    if type(a) ~= "table" or type(b) ~= "table" then
        return false, path
    end
    seen = seen or {}
    if seen[a] == b then
        return true
    end
    seen[a] = b
    for k, v in a do
        local ok, where = deepEq(v, b[k], path .. "." .. tostring(k), seen)
        if not ok then
            return false, where
        end
    end
    for k in b do
        if a[k] == nil then
            return false, path .. "." .. tostring(k)
        end
    end
    return true
end

function T.deepEq(actual, expected, msg)
    local ok, where = deepEq(actual, expected, "")
    if not ok then
        error(("%stables differ at %s"):format(msg and (msg .. ": ") or "", where ~= "" and where or "<root>"), 2)
    end
end

function T.throws(fn, pattern, msg)
    local ok, err = pcall(fn)
    if ok then
        error((msg and (msg .. ": ") or "") .. "expected an error, none was raised", 2)
    end
    if pattern and not tostring(err):find(pattern) then
        error(("%serror %q does not match %q"):format(msg and (msg .. ": ") or "", tostring(err), pattern), 2)
    end
end

-- Walk a config table and call fn(path, value) for every leaf.
function T.walk(tbl, fn, path, seen)
    seen = seen or {}
    if seen[tbl] then
        return
    end
    seen[tbl] = true
    for k, v in tbl do
        local p = (path and (path .. ".") or "") .. tostring(k)
        if type(v) == "table" then
            T.walk(v, fn, p, seen)
        else
            fn(p, v)
        end
    end
end

return T
