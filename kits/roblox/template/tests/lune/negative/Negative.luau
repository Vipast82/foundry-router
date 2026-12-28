--!nocheck
-- Negative control for the Lune runner (AGENT_RULES.md: two-sided tests). EVERY test here is wrong
-- on purpose. `lune run tests/lune/run.luau -- --negative` must print FAIL for all of them and end
-- with "NEGATIVE CONTROL PASS". If any of these ever PASSES, the runner or T.luau is broken — stop.
return function(T, L)
    T.test("eq on different numbers", function()
        T.eq(1, 2)
    end)
    T.test("ok on false", function()
        T.ok(false, "deliberate")
    end)
    T.test("near outside epsilon", function()
        T.near(1.0, 1.1, 0.01)
    end)
    T.test("deepEq on different tables", function()
        T.deepEq({ a = { 1, 2 } }, { a = { 1, 3 } })
    end)
    T.test("throws when nothing throws", function()
        T.throws(function() end)
    end)
    T.test("a raw runtime error inside a test", function()
        local t = nil
        return t.field
    end)
    T.test("a non-pure module loaded without T.throws", function()
        L.require("src/shared/Net/Net.lua")
    end)
end
