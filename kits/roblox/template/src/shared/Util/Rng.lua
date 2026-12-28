--!nonstrict
-- Rng: a seedable RNG wrapper so map generation and loot are reproducible from
-- a seed (for example one server-side seed per match).
--
-- API:
--   local Rng = require(Shared.Util.Rng)
--   local rng = Rng.New(seed)           -- same seed -> identical sequence
--   rng:Int(min, max)                   -- inclusive integer in [min, max]
--   rng:Float(min, max)                 -- float in [min, max)
--   rng:Pick(array)                     -- uniform random element (array non-empty)
--   rng:Chance(p)                       -- true with probability p, p in [0, 1]
--
-- Backed by the engine's Random.new(seed); no extra state, so any number of
-- independent Rng instances from the same seed can be interleaved safely.

local Rng = {}
Rng.__index = Rng

function Rng.New(seed)
    assert(typeof(seed) == "number" and seed >= 0, "Rng.New expects a numeric seed >= 0")
    local self = setmetatable({}, Rng)
    self._random = Random.new(math.floor(seed))
    return self
end

-- Inclusive on both ends, per the design convention for spawn counts,
-- wave composition, etc.
function Rng:Int(min, max)
    assert(typeof(min) == "number" and typeof(max) == "number", "Rng:Int expects numeric bounds")
    assert(min <= max, "Rng:Int: min must be <= max")
    return self._random:NextInteger(min, max)
end

function Rng:Float(min, max)
    assert(typeof(min) == "number" and typeof(max) == "number", "Rng:Float expects numeric bounds")
    assert(min <= max, "Rng:Float: min must be <= max")
    return self._random:NextNumber(min, max)
end

function Rng:Pick(array)
    assert(typeof(array) == "table" and #array > 0, "Rng:Pick expects a non-empty array")
    return array[self._random:NextInteger(1, #array)]
end

function Rng:Chance(p)
    assert(typeof(p) == "number" and p >= 0 and p <= 1, "Rng:Chance expects p in [0, 1]")
    return self._random:NextNumber() < p
end

return Rng
