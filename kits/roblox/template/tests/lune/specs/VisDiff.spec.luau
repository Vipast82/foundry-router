--!nocheck
-- VisDiff.spec.luau — the pure half of the visual feedback harness (tests/lib/VisDiff.lua,
-- docs/VISUAL_FEEDBACK_RULE.md): the snapshot entry and its key, the diff of an after snapshot
-- against the quiet one minus the noise, the one assert line of a row, the caption and frame names.
return function(T, L)
    local function lib()
        return L.require("tests/lib/VisDiff.lua")
    end

    local function raw(over)
        local node =
            { path = "Players.P.PlayerGui.Hud.Chip", text = "", image = "", bg = 0, x = 100, y = 40, w = 200, h = 48 }
        for k, v in over or {} do
            node[k] = v
        end
        return node
    end

    -- a snapshot of the named raw nodes, as VisHarness builds one
    local function snap(nodes, world)
        local V = lib()
        local gui, seen = {}, {}
        for _, node in nodes do
            gui[V.snapshotKey(node.path, seen)] = V.node(node)
        end
        return { gui = gui, world = world or {} }
    end

    local ROW = {
        id = "SHOP.buy",
        group = "shop",
        suite = "VIS_1a_s1",
        trigger = { kind = "button", name = "Buy", pre = {} },
        expect = "The coin count drops and the item shows as owned.",
        feedback = "intended",
    }

    local function with(over)
        local row = table.clone(ROW)
        for k, v in over do
            row[k] = v
        end
        return row
    end

    T.test("snapshotKey: the full name, and #n for a second object of the same name", function()
        local V = lib()
        local seen = {}
        T.eq(V.snapshotKey("Gui.Tile", seen), "Gui.Tile")
        T.eq(V.snapshotKey("Gui.Tile", seen), "Gui.Tile#2")
        T.eq(V.snapshotKey("Gui.Other", seen), "Gui.Other")
    end)

    T.test("node: position and size round to 4 px, transparency falls in a bucket", function()
        local V = lib()
        T.deepEq(V.node(raw({ x = 101, y = 41, w = 199, h = 49, bg = 0.02 })), V.node(raw()), "jitter is no change")
        T.ok(V.node(raw({ x = 104 })).x ~= V.node(raw()).x, "4 px is a move")
        T.ok(V.node(raw({ bg = 0.5 })).alpha ~= V.node(raw()).alpha, "half transparent is another bucket")
    end)

    T.test("drawn: only an object that paints pixels on the screen", function()
        local V = lib()
        T.eq(V.drawn(raw(), 1920, 1080), true, "a filled frame")
        T.eq(V.drawn(raw({ bg = 1 }), 1920, 1080), false, "a clear frame with nothing in it")
        T.eq(V.drawn(raw({ bg = 1, text = "Hi", tt = 0 }), 1920, 1080), true, "clear frame, visible text")
        T.eq(V.drawn(raw({ x = 2000 }), 1920, 1080), false, "off the screen")
        T.eq(V.drawn(raw({ group = 1 }), 1920, 1080), false, "under a clear CanvasGroup")
        T.eq(V.drawn(raw({ w = 0 }), 1920, 1080), false, "no size")
    end)

    T.test("diff: a change after the press counts, a change between quiet snapshots is noise", function()
        local V = lib()
        local timer = raw({ path = "Gui.Timer", text = "10" })
        local quietA = snap({ raw(), timer })
        local quietB = snap({ raw(), raw({ path = "Gui.Timer", text = "9" }) })
        local after =
            snap({ raw({ text = "Owned" }), raw({ path = "Gui.Timer", text = "8" }), raw({ path = "Gui.New" }) })
        local d = V.diff(quietA, quietB, after)
        T.eq(d.noise, 1, "the timer")
        T.eq(d.added, 1)
        T.eq(d.text, 1)
        T.eq(d.total, 2)
        T.eq(V.changed(d), true)
        T.eq(V.summary(d), "gui +1 -0 text 1 moved 0 style 0; world 0")
        local still = V.diff(quietA, quietB, snap({ raw(), raw({ path = "Gui.Timer", text = "7" }) }))
        T.eq(V.changed(still), false, "only the timer moved")
    end)

    T.test("diff: drawn world objects count like gui objects, noisy ones never", function()
        local V = lib()
        local d = V.diff(
            snap({}, { ["tag.Door"] = "5 drawn #1", t = "1" }),
            snap({}, { ["tag.Door"] = "5 drawn #1", t = "2" }),
            snap({}, { ["tag.Door"] = "3 drawn #2", t = "3" })
        )
        T.eq(d.world, 1)
        T.eq(d.noise, 1)
        T.eq(V.changed(d), true)
    end)

    T.test("diff: something that always turns is noise, one object more still counts", function()
        local V = lib()
        local function door(count, mark)
            return snap({}, { ["tag.Door"] = count .. " drawn", ["tag.Door.look"] = "#" .. mark })
        end
        T.eq(V.changed(V.diff(door(5, "1"), door(5, "2"), door(5, "3"))), false)
        local d = V.diff(door(5, "1"), door(5, "2"), door(6, "3"))
        T.eq(d.world, 1)
        T.eq(V.changed(d), true)
    end)

    T.test("verdict: an attribute nobody sees is no visible change, and is named", function()
        local V = lib()
        local function with_(coins)
            local s = snap({ raw() })
            s.info = { ["player.Coins"] = coins }
            return s
        end
        local d = V.diff(with_("5"), with_("5"), with_("3"))
        T.eq(V.changed(d), false)
        local ok, line = V.verdict(ROW, d)
        T.eq(ok, false, "an intended feedback that does not show")
        T.ok(string.find(line, "not visible: player.Coins 5 -> 3", 1, true) ~= nil, line)
        T.eq((V.verdict(with({ feedback = "none_intended" }), d)), true)
    end)

    T.test("verdict: intended needs a change, none_intended needs none, a graded row holds its grade", function()
        local V = lib()
        local none = V.diff(snap({ raw() }), snap({ raw() }), snap({ raw() }))
        local some = V.diff(snap({ raw() }), snap({ raw() }), snap({ raw({ text = "x" }) }))
        T.eq((V.verdict(ROW, some)), true)
        local ok, line = V.verdict(ROW, none)
        T.eq(ok, false)
        T.ok(string.find(line, "^FAIL: VIS SHOP.buy nothing visible changed") ~= nil, line)
        T.eq((V.verdict(with({ feedback = "none_intended" }), none)), true)
        T.eq((V.verdict(with({ feedback = "none_intended" }), some)), false)
        local absent = with({ known = { grade = "absent", handover = "H-1" } })
        T.eq((V.verdict(absent, none)), true)
        T.eq((V.verdict(absent, some)), false)
        local weak = with({ known = { grade = "weak", handover = "H-2" } })
        T.eq((V.verdict(weak, some)), true)
        T.eq((V.verdict(weak, none)), false)
    end)

    T.test("caption and frames: the sprint from the argument, the row or its suite id", function()
        local V = lib()
        T.eq(V.caption(ROW, "after"), "VIS-1a | SHOP.buy | 2 after +0.5 s | EXPECT: " .. ROW.expect)
        T.eq(V.framePath(ROW, "before"), "docs/evidence/VIS-1a/shop/SHOP.buy__1_before_1920x1080.webp")
        T.eq(V.framePath(with({ sprint = "UX-3" }), "after"), "docs/evidence/UX-3/shop/SHOP.buy__2_after_1920x1080.webp")
        T.eq(V.framePath(ROW, "later", "VIS-2a"), "docs/evidence/VIS-2a/shop/SHOP.buy__3_later_1920x1080.webp")
        T.eq(V.frameName(with({ size = "390x844" }), "after"), "SHOP.buy__2_after_390x844.webp")
        T.deepEq(V.phases(ROW), { "before", "after" })
        T.deepEq(V.phases(with({ transient = true })), { "before", "after", "later" })
        local long = V.caption(with({ expect = string.rep("x", 400) }), "before")
        T.eq(#long, V.CAPTION_MAX)
        local was = V.EVIDENCE
        V.EVIDENCE = "evidence"
        T.eq(V.framePath(ROW, "before"), "evidence/VIS-1a/shop/SHOP.buy__1_before_1920x1080.webp")
        V.EVIDENCE = was
        T.throws(function()
            V.framePath(with({ suite = "nosuite" }), "before")
        end, "no sprint")
    end)
end
