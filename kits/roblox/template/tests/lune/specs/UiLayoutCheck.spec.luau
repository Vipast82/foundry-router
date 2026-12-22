--!nocheck
-- UiLayoutCheck.spec.luau - the parts of the layout checker (tests/lib/UiLayoutCheck.lua) that need
-- only positions and sizes: rows of a list that scrolls, against buttons that are really lost.
return function(T, L)
    local U = L.require("tests/lib/UiLayoutCheck.lua")

    local function v2(x, y)
        return { X = x, Y = y }
    end

    -- a stand-in GuiObject: `is` = the classes it answers to
    local function gui(is, name, parent, x, y, w, h)
        local node = {
            Name = name,
            Parent = parent,
            Visible = true,
            AbsolutePosition = v2(x, y),
            AbsoluteSize = v2(w, h),
            kids = {},
        }
        function node:IsA(class)
            return table.find(is, class) ~= nil
        end
        function node:GetChildren()
            return self.kids
        end
        if parent then
            table.insert(parent.kids, node)
        end
        return node
    end

    -- a list 300 px high at y = 100 with 20 rows of 50 px, scrolled by `moved` px
    local function list(moved)
        local panel = gui({ "GuiObject", "Frame" }, "Panel", nil, 0, 0, 400, 600)
        local frame = gui({ "GuiObject", "ScrollingFrame" }, "List", panel, 0, 100, 400, 300)
        frame.ScrollingEnabled = true
        frame.AbsoluteCanvasSize = v2(400, 1000)
        frame.CanvasPosition = v2(0, moved)
        for i = 1, 20 do
            gui({ "GuiObject", "GuiButton" }, "Row" .. i, frame, 0, 100 - moved + (i - 1) * 50, 400, 50)
        end
        return panel, frame
    end

    T.test("contentExtent: the same list measures the same wherever it is scrolled to", function()
        for _, moved in { 0, 125, 700 } do
            local _, frame = list(moved)
            local extent, rows = U.contentExtent(frame)
            T.eq(extent, 1000, "scrolled " .. moved)
            T.eq(rows, 20)
        end
    end)

    T.test("offScreen: rows below the fold are on their list, which is on the screen", function()
        local panel, frame = list(0)
        local work = U.rect(0, 0, 400, 600)
        for _, row in frame.kids do
            T.eq(U.offScreen(row, panel, work, 1), nil, row.Name)
        end
    end)

    T.test("offScreen: a button that no scrolling reaches is lost", function()
        local panel, frame = list(0)
        local work = U.rect(0, 0, 400, 600)
        local lost = gui({ "GuiObject", "GuiButton" }, "Close", panel, 0, 580, 48, 48)
        T.ok(U.offScreen(lost, panel, work, 1) ~= nil, "past the bottom, no list")
        local past = gui({ "GuiObject", "GuiButton" }, "Past", frame, 0, 1200, 48, 48)
        T.ok(U.offScreen(past, panel, work, 1) ~= nil, "past the end of the canvas")
        frame.ScrollingEnabled = false
        T.ok(U.offScreen(frame.kids[20], panel, work, 1) ~= nil, "a list that does not scroll")
    end)

    T.test("canvasRect: only the way the list scrolls", function()
        local _, frame = list(0)
        frame.AbsoluteCanvasSize = v2(900, 1000)
        frame.ScrollingDirection = L.env.Enum.ScrollingDirection.Y
        local r = U.canvasRect(frame)
        T.eq(r.w, 400, "a wide canvas that does not scroll sideways")
        T.eq(r.h, 1000)
        frame.ScrollingDirection = L.env.Enum.ScrollingDirection.X
        frame.AbsoluteCanvasSize = v2(400, 1000)
        T.eq(U.canvasRect(frame), nil, "a tall one that scrolls sideways only")
    end)

    T.test("offScreen: a list that itself hangs off the screen is found, as the list", function()
        local panel, frame = list(0)
        local small = U.rect(0, 0, 400, 350)
        local found = U.offScreen(frame.kids[20], panel, small, 1)
        T.ok(found ~= nil and found.what == frame, "the list")
    end)

    -- a ScreenGui with two panels; the lower one holds a button of a high ZIndex
    local function stacked(behavior)
        local screen = gui({ "LayerCollector", "ScreenGui" }, "Screen", nil, 0, 0, 400, 600)
        screen.ZIndexBehavior = { Name = behavior }
        local low = gui({ "GuiObject", "Frame" }, "Low", screen, 0, 0, 400, 600)
        local high = gui({ "GuiObject", "Frame" }, "High", screen, 0, 0, 400, 600)
        local deep = gui({ "GuiObject", "GuiButton" }, "Deep", low, 0, 0, 50, 50)
        local plain = gui({ "GuiObject", "GuiButton" }, "Plain", high, 0, 0, 50, 50)
        low.ZIndex, high.ZIndex, deep.ZIndex, plain.ZIndex = 1, 2, 50, 1
        return low, deep, plain
    end

    T.test("paintOrder: Sibling goes by the branches, whatever is inside them", function()
        local low, deep, plain = stacked("Sibling")
        local a, b = U.paintOrder(deep, plain)
        T.ok(a < b, "the higher panel covers a ZIndex 50 inside the lower one")
        b, a = U.paintOrder(plain, deep)
        T.ok(a < b, "in either order")
        a, b = U.paintOrder(low, deep)
        T.ok(a < b, "a child is over its parent")
    end)

    T.test("paintOrder: of two equal branches the later one is on top", function()
        local low, deep, plain = stacked("Sibling")
        plain.Parent.ZIndex = low.ZIndex
        local a, b = U.paintOrder(plain, deep)
        T.ok(a > b, "a caption in the window drawn after its backdrop")
        a, b = U.paintOrder(deep, plain)
        T.ok(a < b, "and what is in the backdrop is under it")
    end)

    T.test("paintOrder: Global goes by each element's own ZIndex", function()
        local _, deep, plain = stacked("Global")
        local a, b = U.paintOrder(deep, plain)
        T.eq(a, 50)
        T.eq(b, 1)
    end)
end
