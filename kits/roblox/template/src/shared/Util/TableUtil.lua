--!nonstrict
-- TableUtil: shared table helpers with no dependencies.
--
-- API:
--   TableUtil.DeepCopy(tbl)                      -- recursive, tables only in depth
--   TableUtil.Merge(base, overlay)               -- shallow overlay copy of base
--   TableUtil.Count(tbl)                         -- array length or key count
--   TableUtil.Filter(tbl, predicate)             -- array: keep where predicate(v,i) is true
--   TableUtil.Map(tbl, fn)                       -- array: fn(v,i) per element
--   TableUtil.Shuffle(tbl, rng)                  -- in-place Fisher-Yates; rng needs :Int(a,b)
--   TableUtil.WeightedPick(weightMap, rng)       -- pick a key of { [key]=weight } by weight
--
-- rng contract: any object exposing :Int(min,max) and :Float(min,max) — an
-- Rng instance is the intended caller. Passing the engine Random directly
-- works too, but Rng is what the match seed is built for.

local TableUtil = {}

function TableUtil.DeepCopy(tbl)
    assert(typeof(tbl) == "table", "TableUtil.DeepCopy expects a table")
    local copy = {}
    for k, v in pairs(tbl) do
        if typeof(v) == "table" then
            v = TableUtil.DeepCopy(v)
        end
        copy[k] = v
    end
    return copy
end

-- Merge copies base and overlays overlay on top. Neither input is mutated,
-- which is the difference from a naive pairs() copy-then-assign.
function TableUtil.Merge(base, overlay)
    assert(typeof(base) == "table", "TableUtil.Merge base must be a table")
    assert(typeof(overlay) == "table", "TableUtil.Merge overlay must be a table")
    local out = TableUtil.DeepCopy(base)
    for k, v in pairs(overlay) do
        out[k] = v
    end
    return out
end

-- Count works for both array and hash tables: it returns the number of
-- entries, not just #tbl, so callers can count config maps too.
function TableUtil.Count(tbl)
    assert(typeof(tbl) == "table", "TableUtil.Count expects a table")
    local n = 0
    for _ in pairs(tbl) do
        n += 1
    end
    return n
end

function TableUtil.Filter(tbl, predicate)
    assert(typeof(tbl) == "table", "TableUtil.Filter expects a table")
    assert(typeof(predicate) == "function", "TableUtil.Filter expects a predicate function")
    local out = {}
    for i, v in ipairs(tbl) do
        if predicate(v, i) then
            table.insert(out, v)
        end
    end
    return out
end

function TableUtil.Map(tbl, fn)
    assert(typeof(tbl) == "table", "TableUtil.Map expects a table")
    assert(typeof(fn) == "function", "TableUtil.Map expects a function")
    local out = {}
    for i, v in ipairs(tbl) do
        table.insert(out, fn(v, i))
    end
    return out
end

-- In-place Fisher-Yates. Shuffles the caller's table (no copy) so large
-- waypoint/loot lists don't double memory on the server.
function TableUtil.Shuffle(tbl, rng)
    assert(typeof(tbl) == "table", "TableUtil.Shuffle expects a table")
    assert(rng ~= nil and rng.Int ~= nil, "TableUtil.Shuffle expects an rng with :Int(min,max)")
    local n = #tbl
    for i = n, 2, -1 do
        local j = rng:Int(1, i)
        tbl[i], tbl[j] = tbl[j], tbl[i]
    end
    return tbl
end

-- Pick a key from { [key] = weight } proportional to its weight. Weights must
-- be >= 0 and at least one must be > 0. Returns the chosen key.
function TableUtil.WeightedPick(weightMap, rng)
    assert(typeof(weightMap) == "table", "TableUtil.WeightedPick expects a weight map")
    assert(rng ~= nil and rng.Float ~= nil, "TableUtil.WeightedPick expects an rng with :Float(min,max)")
    local total = 0
    local empty = true
    for _, w in pairs(weightMap) do
        assert(typeof(w) == "number" and w >= 0, "weights must be numbers >= 0")
        if w > 0 then
            empty = false
        end
        total += w
    end
    assert(not empty, "TableUtil.WeightedPick: at least one weight must be > 0")
    local roll = rng:Float(0, total)
    local acc = 0
    for key, w in pairs(weightMap) do
        acc += w
        if roll <= acc then
            return key
        end
    end
    -- Floating-point tail: fall back to the last key so the function always
    -- returns something instead of nil.
    for key in pairs(weightMap) do
        return key
    end
end

return TableUtil
