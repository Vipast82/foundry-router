--!nonstrict
--[[
UiLayoutCheck.lua - the client UI layout checker (numbers, never pictures).

Six checks per panel root, each emitting `PASS|FAIL|INFO: UI-LAYOUT <CODE>
<panel>/<path> - <numbers>` lines:

    TEXT-OVERFLOW     TextLabel/TextButton/TextBox whose rendered text does not fit
    OUT-OF-PARENT     a measured element that overshoots its parent's rect
    OFF-SCREEN        an element outside the work area (viewport minus insets)
    OVERLAP /         two visible interactives whose rects intersect (>1 px^2);
    COVER-BY-OPAQUE   when a higher-ZIndex opaque element covers a lower one
    SMALL-TARGET      an interactive below the touch floor (max(MinInteractiveSize,
                      TouchTargetBase * GetScale()), both read from Config/Ui)
    SHORT-CANVAS /    a ScrollingFrame whose canvas stops short of its content, or
    UNSCROLLABLE      content that therefore cannot be reached
    LOW-CONTRAST      WCAG 2.x ratio < Config/Ui.ContrastMinRatio for the text
                      colour against the nearest opaque ancestor background
    OVER-COMPONENT    an interactive painted over a caption's pixels
    VIEWPORT-CLIP     the work area or a clipping ancestor hides part
                      of a caption's painted strip

Two layers on purpose:
  * the MATH (rect, intersect, containment, textFitsBox, luminance, contrastRatio,
    composite, touchFloor, workArea, scrollCoverage) takes plain tables and
    numbers, so Lune can test it headless (add a spec under tests/lune/specs/);
  * the READER layer (readRect, labelsUnder, backingOf, ...) is the only part that
    touches GuiObjects, and it converts every Roblox value into a plain table
    before handing it to the math.
That split is also why nothing is required or fetched at load time: Lune can
require this module without a `game` global, and the checker never touches `src/`.

APIs used (create.roblox.com/docs/reference/engine/classes/*): GuiObject.AbsoluteSize / AbsolutePosition (Vector2, ReadOnly,
NotReplicated) · TextLabel/TextButton/TextBox.TextFits (bool, ReadOnly) ·
TextLabel.TextBounds (Vector2, ReadOnly) · ScrollingFrame.AbsoluteCanvasSize
(Vector2, ReadOnly) · GuiService:GetGuiInset() -> two Vector2 ·
GuiService.TopbarInset (Rect) · ScreenGui.ScreenInsets (enum).

Clipping APIs (create.roblox.com/docs/reference/engine/*):
GuiObject.ClipsDescendants ("clips (make invisible) any portion of descendant GUI
elements that would otherwise render outside the bounds of the rectangle"; the
property is IGNORED when this or an ancestor GuiObject has a non-zero Rotation) ·
CanvasGroup ("always has ClipsDescendants set to true and all descendants will be
clipped outside the group's bounds") · TextLabel.TextBounds (Vector2, "the absolute
size of rendered text in offsets") · TextLabel.TextFits (false "when the text is too
large and is therefore clipped or truncated") · TextXAlignment Left/Right/Center and
TextYAlignment Top/Center/Bottom, which place the text but "won't affect the
read-only properties TextBounds and TextFits".

The checker only READS the UI under test.
--]]

local UiLayoutCheck = {}

-- v2: the summary row appends overComponents= and viewportClips= at the end (the old fields
-- and their order are untouched).
-- v3: OVER-COMPONENT also pairs a caption's ink with a drawn ORNAMENT (a fastener, an icon slot)
-- and with another free caption. Both feed the existing `overComponents` defect, so the summary
-- row keeps every field in the same order — only that one count can move.
UiLayoutCheck.VERSION = "v3"

-- 1 px is the kickoff's tolerance; the same figure is used for containment so a
-- rounding difference between layout math and the engine's absolute px is noise.
local PX_TOLERANCE = 1
local OVERLAP_AREA_TOLERANCE = PX_TOLERANCE * PX_TOLERANCE
-- How much of the lower element's area must be covered to call it COVER-BY-OPAQUE.
local COVER_FRACTION = 0.9
local COVER_ALPHA_FLOOR = 0.5
-- v3 PAIR A: how much of the ORNAMENT's own area the caption's ink has to land on
-- before the crossing is the bug ("the eyebrow prints through the brass fastener") rather
-- than a caption clipping the edge of a big surface — surfaces are graded by the other codes.
local PAINT_SHARE_FLOOR = 0.5
-- A caption may lose no more than this share of its painted strip to a
-- clipper - below 100% only rasterisation noise is expected, so anything past that
-- margin is a pixel the player cannot read.
local VIEWPORT_VISIBLE_FLOOR = 0.98

-- Touch floor and contrast come from src/shared/Config/Ui.lua; a game without it gets these defaults.
local UI_DEFAULTS = { MinInteractiveSize = 44, TouchTargetBase = 44, ContrastMinRatio = 4.5 }

local function configUi()
    local shared = game:GetService("ReplicatedStorage"):FindFirstChild("Shared")
    local config = shared and shared:FindFirstChild("Config")
    local module = config and config:FindFirstChild("Ui")
    if module == nil then
        return UI_DEFAULTS
    end
    local ok, cfg = pcall(require, module)
    if not ok or type(cfg) ~= "table" then
        return UI_DEFAULTS
    end
    return setmetatable(cfg, { __index = UI_DEFAULTS })
end

-- ---------------------------------------------------------------------------
-- pure geometry (Lune-testable)
-- ---------------------------------------------------------------------------

function UiLayoutCheck.rect(x, y, w, h)
    return { x = x, y = y, w = w, h = h }
end

function UiLayoutCheck.area(a)
    return math.max(0, a.w) * math.max(0, a.h)
end

-- Intersection rect, or nil. Rects that only touch along an edge do not intersect.
function UiLayoutCheck.intersect(a, b)
    local left = math.max(a.x, b.x)
    local top = math.max(a.y, b.y)
    local right = math.min(a.x + a.w, b.x + b.w)
    local bottom = math.min(a.y + a.h, b.y + b.h)
    if right - left <= 0 or bottom - top <= 0 then
        return nil
    end
    return UiLayoutCheck.rect(left, top, right - left, bottom - top)
end

function UiLayoutCheck.intersectionArea(a, b)
    local hit = UiLayoutCheck.intersect(a, b)
    if hit == nil then
        return 0
    end
    return UiLayoutCheck.area(hit)
end

-- Containment of `inner` inside `outer`. Returns ok, the per-edge overshoot in px
-- (positive = sticking out past that edge), the worst overshoot and its edge name.
function UiLayoutCheck.containment(outer, inner, tolerance)
    local tol = tolerance or PX_TOLERANCE
    local over = {
        left = outer.x - inner.x,
        top = outer.y - inner.y,
        right = inner.x + inner.w - (outer.x + outer.w),
        bottom = inner.y + inner.h - (outer.y + outer.h),
    }
    local worst, worstEdge = 0, nil
    for edge, value in over do
        if value > worst then
            worst, worstEdge = value, edge
        end
    end
    return worst <= tol, over, worst, worstEdge
end

-- Does a rendered text block of tbW x tbH fit in boxW x boxH? `pad` is the
-- element's own inner padding, taken off both axes before comparing.
function UiLayoutCheck.textFitsBox(tbW, tbH, boxW, boxH, pad)
    local p = pad or 0
    local availW, availH = boxW - 2 * p, boxH - 2 * p
    return tbW <= availW + PX_TOLERANCE and tbH <= availH + PX_TOLERANCE, tbW - availW, tbH - availH
end

-- sRGB relative luminance (WCAG 2.x). Contract: a PLAIN table (no metatable) holds
-- 0..255 channels - that is what the reader layer's colour3ToTable produces. Anything
-- else is a Color3 (Roblox's or Lune's) with 0..1 channels and gets scaled. pcall per
-- channel because a foreign Color3 can error on an unknown name instead of nil.
function UiLayoutCheck.luminance(colour)
    if colour == nil then
        return nil
    end
    local r, g, b
    if type(colour) == "table" and getmetatable(colour) == nil then
        r, g, b = colour.r, colour.g, colour.b
    else
        local function channel(name, scale)
            local ok, value = pcall(function()
                return colour[name]
            end)
            if ok and type(value) == "number" then
                return value * scale
            end
            return nil
        end
        r, g, b = channel("R", 255), channel("G", 255), channel("B", 255)
        if r == nil or g == nil or b == nil then
            r, g, b = channel("r", 255), channel("g", 255), channel("b", 255)
        end
    end
    if type(r) ~= "number" or type(g) ~= "number" or type(b) ~= "number" then
        return nil
    end
    local function channel(value)
        local c = value / 255
        if c <= 0.03928 then
            return c / 12.92
        end
        return ((c + 0.055) / 1.055) ^ 2.4
    end
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)
end

-- WCAG contrast ratio, in [1, 21]. nil when either colour could not be read.
function UiLayoutCheck.contrastRatio(a, b)
    local la, lb = UiLayoutCheck.luminance(a), UiLayoutCheck.luminance(b)
    if la == nil or lb == nil then
        return nil
    end
    local high, low = math.max(la, lb), math.min(la, lb)
    return (high + 0.05) / (low + 0.05)
end

-- Alpha-composite `fg` over `bg` (both {r,g,b} 0..255, alpha 0..1).
function UiLayoutCheck.composite(fg, alpha, bg)
    local a = math.clamp(alpha, 0, 1)
    return {
        r = fg.r * a + bg.r * (1 - a),
        g = fg.g * a + bg.g * (1 - a),
        b = fg.b * a + bg.b * (1 - a),
    }
end

-- The touch floor for one element. `minimum` is passed in (Config/Ui.MinInteractiveSize)
-- rather than reached for, so the math stays pure; a design base (Config/Ui.TouchTargetBase)
-- is post-scale, which is why the scale is part of it.
function UiLayoutCheck.touchFloor(basePx, scale, minimum)
    assert(type(minimum) == "number", "touchFloor needs the configured minimum, no default")
    if basePx == nil or basePx <= 0 then
        return minimum
    end
    return math.max(minimum, basePx * scale)
end

-- The work area: the viewport shrunk by GuiService's top-left and bottom-right
-- insets plus any safe-area band the caller measured separately.
-- The usable region in the SAME space the measured rects live in. GuiObject
-- AbsolutePosition starts at (0,0) at the top of the usable area, not at the
-- camera top. Measured live (a probe at 1920x1080 with a 58px topbar inset):
-- a CoreUISafeInsets ScreenGui reports AbsPos (0,0) / AbsSize 1919x1021 while a
-- ScreenInsets.None gui reports AbsPos (0,-58) / AbsSize 1919x1079 - both put the
-- usable top edge at absolute y 0. Shifting the origin by the inset (what this
-- function used to do) invented a phantom 58px band and reported clean
-- top-anchored elements OFF-SCREEN, so the insets shrink the SIZE only.
function UiLayoutCheck.workArea(viewportW, viewportH, insetTopLeft, insetBottomRight, safeTop, safeBottom)
    local tl = insetTopLeft or { x = 0, y = 0 }
    local br = insetBottomRight or { x = 0, y = 0 }
    local top = tl.y + (safeTop or 0)
    local bottom = br.y + (safeBottom or 0)
    return UiLayoutCheck.rect(0, 0, viewportW - tl.x - br.x, viewportH - top - bottom)
end

-- ScrollingFrame coverage. `contentH` is the deepest content bottom measured from
-- the frame's own top edge; `padBottom` is the frame's bottom canvas padding.
-- Returns: canvasReachesContent, unreachablePx, scrollable, neededCanvasH.
function UiLayoutCheck.scrollCoverage(canvasH, viewH, contentH, padBottom)
    local needed = contentH + (padBottom or 0)
    local unreachable = needed - canvasH
    local scrollable = canvasH > viewH + PX_TOLERANCE
    return unreachable <= PX_TOLERANCE, unreachable, scrollable, needed
end

-- The strip of pixels a caption actually paints. TextBounds is the size of the text
-- and is NOT moved by the alignment properties (docs/reference/engine/classes/
-- TextLabel.md: TextXAlignment/TextYAlignment "won't affect the read-only properties
-- TextBounds and TextFits"), so alignment is what places the strip inside the box.
-- Text wider than its box overhangs it symmetrically when centred, which is exactly
-- what the renderer does and what VIEWPORT-CLIP has to measure. `xAlign`/`yAlign`
-- are the enum NAMES the reader hands over.
local TEXT_ALIGN_X = { Left = 0.0, Center = 0.5, Right = 1.0 }
local TEXT_ALIGN_Y = { Top = 0.0, Center = 0.5, Bottom = 1.0 }

function UiLayoutCheck.textRect(box, textW, textH, xAlign, yAlign)
    -- GuiObject defaults both alignments to Center, so an unknown name centres.
    local fx = TEXT_ALIGN_X[xAlign] or 0.5
    local fy = TEXT_ALIGN_Y[yAlign] or 0.5
    local w, h = math.max(0, textW), math.max(0, textH)
    return UiLayoutCheck.rect(box.x + (box.w - w) * fx, box.y + (box.h - h) * fy, w, h)
end

-- `subject` shrunk by every clipper in `clippers`. Clipping composes into a single
-- intersection, so the four edges move once per clipper instead of chaining pairs;
-- the result can be a zero-area rect (everything hidden). The second return is the
-- px lost per edge, which is what the FAIL numbers quote.
function UiLayoutCheck.clipRect(subject, clippers)
    local left, top = subject.x, subject.y
    local right, bottom = subject.x + subject.w, subject.y + subject.h
    for _, clip in ipairs(clippers or {}) do
        left = math.max(left, clip.x)
        top = math.max(top, clip.y)
        right = math.min(right, clip.x + clip.w)
        bottom = math.min(bottom, clip.y + clip.h)
    end
    local lost = {
        -- Clamped to the subject's own extent: a clipper that misses the strip
        -- entirely hides 100% of it, and the FAIL numbers must not print 500px of
        -- loss on a 100px caption.
        left = math.min(subject.w, math.max(0, left - subject.x)),
        top = math.min(subject.h, math.max(0, top - subject.y)),
        right = math.min(subject.w, math.max(0, subject.x + subject.w - right)),
        bottom = math.min(subject.h, math.max(0, subject.y + subject.h - bottom)),
    }
    return UiLayoutCheck.rect(left, top, math.max(0, right - left), math.max(0, bottom - top)), lost
end

-- The OVER-COMPONENT decision as pure maths: one caption's painted strip against one
-- interactive's rect. `zText`/`zTarget` are the pair from paintOrder, `targetAlpha` is
-- 1 - BackgroundTransparency.
--   "clear" no real overlap (a hit of <= 1 px^2 is a hairline, not a collision)
--   "over"  the target is painted on the strip (its z >= the label's)
--   "cover" ... and it is opaque and hides at least COVER_FRACTION of the strip
--   "under" the label is painted over the target (legible only by contrast)
function UiLayoutCheck.overComponent(text, target, zText, zTarget, targetAlpha)
    local hit = UiLayoutCheck.intersect(text, target)
    if hit == nil or UiLayoutCheck.area(hit) <= OVERLAP_AREA_TOLERANCE then
        return "clear", 0.0, 0
    end
    local hitArea = UiLayoutCheck.area(hit)
    local covered = hitArea / math.max(1, UiLayoutCheck.area(text))
    if zTarget < zText then
        return "under", covered, hitArea
    end
    if covered >= COVER_FRACTION and (targetAlpha or 0) >= COVER_ALPHA_FLOOR then
        return "cover", covered, hitArea
    end
    return "over", covered, hitArea
end

-- PAIR A as pure maths (v3, Lune-testable): does a DRAWN ornament collide with a
-- caption's ink? Rejected in order when —
--   * the ornament is washed out: alpha under COVER_ALPHA_FLOOR painted nothing,
--   * the ornament ENCLOSES the strip: it is the plate the caption sits on, and LOW-CONTRAST
--     already grades ink against its own backing, so this pair is not a collision,
--   * the ink lands on under PAINT_SHARE_FLOOR of the ornament's own area: the caption only
--     clips the element's edge — the shape of a panel edge crossing text, not of an ornament
--     sitting inside the text.
-- Which side is ON TOP does not decide whether this fires: a caption with a brass fastener in
-- it is unreadable whether the glyph is occluded or the two are mud, and the detail line says
-- which happened. Returns collides, hitArea, share of the ornament, share of the strip.
function UiLayoutCheck.ornamentCollision(strip, ornament, alpha)
    local ornamentArea = UiLayoutCheck.area(ornament)
    if alpha < COVER_ALPHA_FLOOR or ornamentArea <= OVERLAP_AREA_TOLERANCE then
        return false, 0, 0.0, 0.0
    end
    if UiLayoutCheck.containment(ornament, strip, PX_TOLERANCE) then
        return false, 0, 0.0, 0.0
    end
    local hit = UiLayoutCheck.intersect(strip, ornament)
    if hit == nil then
        return false, 0, 0.0, 0.0
    end
    local hitArea = UiLayoutCheck.area(hit)
    local ornamentShare = hitArea / ornamentArea
    if hitArea <= OVERLAP_AREA_TOLERANCE or ornamentShare < PAINT_SHARE_FLOOR then
        return false, hitArea, ornamentShare, 0.0
    end
    return true, hitArea, ornamentShare, hitArea / math.max(1.0, UiLayoutCheck.area(strip))
end

-- ---------------------------------------------------------------------------
-- reader layer: GuiObject -> plain tables (Studio runtime only)
-- ---------------------------------------------------------------------------

local function colour3ToTable(c3)
    return { r = c3.R * 255, g = c3.G * 255, b = c3.B * 255 }
end

function UiLayoutCheck.readRect(gui)
    local p, s = gui.AbsolutePosition, gui.AbsoluteSize
    return UiLayoutCheck.rect(p.X, p.Y, s.X, s.Y)
end

-- Only measure what is actually on screen: an invisible label cannot overflow, and
-- a hidden subtree's numbers would be lies.
function UiLayoutCheck.measurable(gui)
    local node = gui
    while node ~= nil do
        if node:IsA("GuiObject") and not node.Visible then
            return false
        elseif node:IsA("LayerCollector") and not node.Enabled then
            return false
        end
        node = node.Parent
    end
    return true
end

-- The two ZIndexes that decide which of `a` and `b` is painted on top. ZIndexBehavior.Sibling: a
-- ZIndex only orders children of one parent, so it is that of the two branches where the paths part
-- (a descendant is painted over its ancestor; of two equal ones the later child is on top). Global: each element's own. Only GuiObjects carry
-- ZIndex; a LayerCollector (ScreenGui) has none and reading it there is an error.
function UiLayoutCheck.paintOrder(a, b)
    local seen, branch = {}, nil
    local layer = nil
    local node = a
    while node ~= nil do
        seen[node] = branch or false -- the GuiObject just below `node` on a's path
        if node:IsA("GuiObject") then
            branch = node
        elseif layer == nil and node:IsA("LayerCollector") then
            layer = node
        end
        node = node.Parent
    end
    if layer ~= nil and layer.ZIndexBehavior.Name == "Global" then
        return a.ZIndex, b.ZIndex
    end
    local below = nil
    node = b
    while node ~= nil and seen[node] == nil do
        if node:IsA("GuiObject") then
            below = node
        end
        node = node.Parent
    end
    local above = node ~= nil and seen[node] or nil
    if above and below then
        if above.ZIndex ~= below.ZIndex then
            return above.ZIndex, below.ZIndex
        end
        local children = node:GetChildren()
        local function place(child)
            while child.Parent ~= node do
                child = child.Parent
            end
            return table.find(children, child) or 0
        end
        return place(above), place(below)
    end
    return above and 1 or 0, below and 1 or 0
end

-- The nearest opaque backing an element's text sits on: walk up, collect every
-- semi-opaque GuiObject background, stop at the first fully opaque one, composite
-- the stack top-down. Returns colour, node, rect - or nil when nothing opaque backs it.
function UiLayoutCheck.backingOf(gui)
    local stack = {}
    local node = gui.Parent
    while node ~= nil do
        -- A skinned control draws its face as a nine-slice image one ZIndex below it and
        -- leaves its own fill transparent; the `SkinFace` attribute names the colour that image
        -- shows behind text, so it is an opaque backing of that colour here.
        local skinFace = nil
        if node.GetAttribute then
            local ok, value = pcall(node.GetAttribute, node, "SkinFace")
            if ok and typeof(value) == "Color3" then
                skinFace = value
            end
        end
        if skinFace then
            table.insert(stack, { colour = colour3ToTable(skinFace), alpha = 1, node = node })
            break
        end
        if node:IsA("GuiObject") then
            local alpha = 1 - node.BackgroundTransparency
            if alpha > 0 then
                table.insert(stack, { colour = colour3ToTable(node.BackgroundColor3), alpha = alpha, node = node })
                if alpha >= 0.999 then
                    break
                end
            end
        end
        node = node.Parent
    end
    if #stack == 0 then
        return nil
    end
    local base = stack[#stack]
    local colour = base.colour
    for i = #stack - 1, 1, -1 do
        colour = UiLayoutCheck.composite(stack[i].colour, stack[i].alpha, colour)
    end
    return colour, base.node, UiLayoutCheck.readRect(base.node)
end

-- What the eye actually reads: the text colour, plus the stroke colour when a
-- stroke is visible (an outlined label on a busy backing is readable by its outline).
function UiLayoutCheck.textColoursOf(element)
    local out = { colour3ToTable(element.TextColor3) }
    if (element:IsA("TextLabel") or element:IsA("TextButton")) and element.TextStrokeTransparency < 0.999 then
        table.insert(out, colour3ToTable(element.TextStrokeColor3))
    end
    return out
end

function UiLayoutCheck.labelsUnder(root)
    local out = {}
    for _, d in root:GetDescendants() do
        if (d:IsA("TextLabel") or d:IsA("TextButton") or d:IsA("TextBox")) and UiLayoutCheck.measurable(d) then
            if type(d.Text) == "string" and d.Text ~= "" then
                table.insert(out, d)
            end
        end
    end
    return out
end

-- Every tappable element under a root. NOTE (plan drift): UiFramework keeps its
-- RegisterInteractive registry private and exposes no getter, so the checker
-- measures every visible GuiButton/TextBox - a superset of the registered set,
-- which is the honest reading of "touch targets". A parent button that contains
-- another button is one target, so descendants of listed elements are dropped.
function UiLayoutCheck.interactivesUnder(root)
    local list = {}
    for _, d in root:GetDescendants() do
        if (d:IsA("GuiButton") or d:IsA("TextBox")) and UiLayoutCheck.measurable(d) then
            table.insert(list, d)
        end
    end
    local out = {}
    for _, a in list do
        local nested = false
        for _, b in list do
            if a ~= b and a:IsDescendantOf(b) then
                nested = true
                break
            end
        end
        if not nested then
            table.insert(out, a)
        end
    end
    return out
end

-- Every VISIBLE element that paints pixels of its own and is NOT a control: a filled Frame
-- (an ornament, a plate, a corner fastener) or an ImageLabel — with an image or a fill.
-- v3 added this because OVER-COMPONENT could only ever compare a caption with an INTERACTIVE,
-- so a drawn square sitting on a caption's first letter — a panel head's corner fastener at
-- its own corner inset — was invisible to the ratchet.
-- GuiButton/TextBox are excluded (the interactive rules own those); a UIStroke is not a
-- GuiObject at all, so seams and focus rings never enter this list.
function UiLayoutCheck.ornamentsUnder(root)
    local out = {}
    for _, d in root:GetDescendants() do
        if
            (d:IsA("Frame") or d:IsA("ImageLabel"))
            and not d:IsA("GuiButton")
            and d ~= root
            and UiLayoutCheck.measurable(d)
        then
            local paints = (1 - d.BackgroundTransparency) > 0 or (d:IsA("ImageLabel") and d.Image ~= "")
            if paints then
                table.insert(out, d)
            end
        end
    end
    return out
end

-- The whole canvas of a ScrollingFrame the player can scroll, where it stands now (nil: not one).
function UiLayoutCheck.canvasRect(frame)
    if not frame:IsA("ScrollingFrame") or not frame.ScrollingEnabled then
        return nil
    end
    local canvas, view, way = frame.AbsoluteCanvasSize, frame.AbsoluteSize, frame.ScrollingDirection
    local wide = canvas.X > view.X and way ~= Enum.ScrollingDirection.Y
    local tall = canvas.Y > view.Y and way ~= Enum.ScrollingDirection.X
    if not wide and not tall then
        return nil -- nothing to scroll: what does not fit is lost
    end
    local at, moved = frame.AbsolutePosition, frame.CanvasPosition
    return UiLayoutCheck.rect(
        wide and at.X - moved.X or at.X,
        tall and at.Y - moved.Y or at.Y,
        wide and canvas.X or view.X,
        tall and canvas.Y or view.Y
    )
end

-- The outermost ScrollingFrame between `element` and `root` (root too) that can scroll the element
-- into view: the element stands on its canvas.
function UiLayoutCheck.scrollerOf(element, root)
    local found, box = nil, UiLayoutCheck.readRect(element)
    local node = element.Parent
    while node ~= nil do
        local canvas = UiLayoutCheck.canvasRect(node)
        if canvas ~= nil and UiLayoutCheck.containment(canvas, box, 1) then
            found, box = node, UiLayoutCheck.readRect(node)
        end
        if node == root then
            break
        end
        node = node.Parent
    end
    return found
end

-- nil when the player can see (or scroll to) all of `element`; else { what, box, past, edge }.
-- A row of a list that scrolls is off the screen until the player scrolls to it: its list is what
-- has to be on the screen.
function UiLayoutCheck.offScreen(element, root, workArea, tolerance)
    local what = UiLayoutCheck.scrollerOf(element, root) or element
    local box = UiLayoutCheck.readRect(what)
    local inside, _, past, edge = UiLayoutCheck.containment(workArea, box, tolerance)
    if inside then
        return nil
    end
    return { what = what, box = box, past = past, edge = edge }
end

function UiLayoutCheck.scrollingFramesUnder(root)
    local out = {}
    for _, d in root:GetDescendants() do
        if d:IsA("ScrollingFrame") and UiLayoutCheck.measurable(d) then
            table.insert(out, d)
        end
    end
    return out
end

-- Deepest visible child-row bottom, measured from the frame's top edge, plus the
-- number of rows seen. Compared against AbsoluteCanvasSize this is exactly the
-- "canvas shorter than its content" bug.
-- The rows move up when the player scrolls, so the canvas position is taken out: the same
-- list measures the same wherever it stands.
function UiLayoutCheck.contentExtent(frame)
    local frameTop = frame.AbsolutePosition.Y - frame.CanvasPosition.Y
    local lowest = frameTop
    local rows = 0
    for _, child in frame:GetChildren() do
        if child:IsA("GuiObject") and child.Visible then
            local bottom = child.AbsolutePosition.Y + child.AbsoluteSize.Y
            if bottom > lowest then
                lowest = bottom
            end
            rows += 1
        end
    end
    return lowest - frameTop, rows
end

-- One Studio-only measurement context for the current viewport: the real insets,
-- the live UI scale, and the configured touch floor. `playerScripts` is where the
-- running client modules live (LocalPlayer.PlayerScripts.Client).
function UiLayoutCheck.captureContext()
    local Players = game:GetService("Players")
    local GuiService = game:GetService("GuiService")
    local cfg = configUi()
    local camera = workspace.CurrentCamera
    local vp = camera and camera.ViewportSize or Vector2.new(1920, 1080)
    local topLeft, bottomRight = GuiService:GetGuiInset()
    local topbar = GuiService.TopbarInset

    local scale = 1
    local plr = Players.LocalPlayer
    local ps = plr and plr:FindFirstChild("PlayerScripts")
    local client = ps and ps:FindFirstChild("Client")
    local ui = client and client:FindFirstChild("UI")
    local fwModule = ui and ui:FindFirstChild("UiFramework")
    if fwModule ~= nil then
        local ok, framework = pcall(require, fwModule)
        if ok and type(framework) == "table" and framework.GetScale then
            scale = framework:GetScale()
        end
    end

    return {
        scale = scale,
        minSize = cfg.MinInteractiveSize,
        touchBase = cfg.TouchTargetBase,
        minRatio = cfg.ContrastMinRatio,
        viewport = UiLayoutCheck.rect(0, 0, vp.X, vp.Y),
        insetTopLeft = { x = topLeft.X, y = topLeft.Y },
        insetBottomRight = { x = bottomRight.X, y = bottomRight.Y },
        topbarInset = { width = topbar.Width, height = topbar.Height },
        workArea = UiLayoutCheck.workArea(
            vp.X,
            vp.Y,
            { x = topLeft.X, y = topLeft.Y },
            { x = bottomRight.X, y = bottomRight.Y }
        ),
    }
end

-- ---------------------------------------------------------------------------
-- the six checks over one panel root
-- ---------------------------------------------------------------------------

-- WCAG 2.x AA floor for body text, quoted by the kickoff ("contrast≥4.5").
-- The fallback when the context carries no minRatio (Config/Ui.ContrastMinRatio).
local CONTRAST_MIN_RATIO = 4.5

local function pathOf(element, root)
    local parts = {}
    local node = element
    while node ~= nil and node ~= root do
        table.insert(parts, 1, node.Name)
        node = node.Parent
    end
    table.insert(parts, 1, root.Name)
    return table.concat(parts, "/")
end

local function hasFlag(element, name)
    return element:GetAttribute(name) == true
end

-- The nearest INTERACTIVE an element belongs to — the control that paints behind its own
-- caption (`Widgets.button` keeps the text in a child Label, Widgets.lua:140-161). The
-- OVER-COMPONENT extension uses it as a dedup key: a collision between a free caption and a
-- control's own text is already graded by the control-vs-caption pair, so the extension only
-- judges free text (v3).
local function interactiveOwner(element)
    local node = element.Parent
    while node ~= nil do
        if node:IsA("GuiButton") or node:IsA("TextBox") then
            return node
        end
        node = node.Parent
    end
    return nil
end

-- Pure: does an ancestor chain (innermost first, collected as class names by the
-- instance walk) contain a scroller? Kept as a pure function so Lune can prove it.
function UiLayoutCheck.chainHasScroller(classNames)
    for _, className in ipairs(classNames) do
        if className == "ScrollingFrame" then
            return true
        end
    end
    return false
end

-- Is this caption living in scroll space? A label under a ScrollingFrame belongs to
-- the scroll rules (SHORT-CANVAS / UNSCROLLABLE), which already answer whether the
-- player can reach it. Clipping such a label against the work area as well counted
-- every row a player simply scrolls past as a lost caption: one live run at
-- 1920x1080 reported viewportClips=300 of 318 labels, i.e. the whole list below
-- the fold, and the number would have become the ratchet.
local function scrollSpace(element, root)
    local classes = {}
    local node = element.Parent
    while node ~= nil do
        table.insert(classes, node.ClassName)
        if node == root then
            break
        end
        node = node.Parent
    end
    return UiLayoutCheck.chainHasScroller(classes)
end

-- Which ancestors actually hide this element's pixels: ClipsDescendants = true (a
-- CanvasGroup always has it - docs/reference/engine/classes/CanvasGroup.md), NOT a
-- ScrollingFrame - a row below a scroller's view is scroll-reachable, which is the
-- scrollIssues job, not a lost pixel - and NOT a rotated GuiObject, because Roblox
-- ignores ClipsDescendants when this or an ancestor GuiObject has a non-zero
-- Rotation (docs/reference/engine/classes/GuiObject.md, "Rotation Behavior"). The
-- scan root counts: it clips its children like any other GuiObject ancestor.
local function clipperChain(element, root)
    local chain = {}
    local node = element.Parent
    while node ~= nil do
        if
            node:IsA("GuiObject")
            and node.ClipsDescendants
            and not node:IsA("ScrollingFrame")
            and node.Rotation == 0
        then
            table.insert(chain, { node = node, rect = UiLayoutCheck.readRect(node) })
        end
        if node == root then
            break
        end
        node = node.Parent
    end
    return chain
end

function UiLayoutCheck.newStats()
    return {
        labels = 0,
        textOverflow = 0,
        truncateAllowed = 0,
        outOfParent = 0,
        offScreen = 0,
        overlaps = 0,
        coveredByOpaque = 0,
        smallTargets = 0,
        scrollIssues = 0,
        contrastFails = 0,
        noBacking = 0,
        overComponents = 0,
        viewportClips = 0,
        -- Labels the VIEWPORT-CLIP rule deliberately hands over to the scroll rules
        -- (not a defect; it is what makes a viewportClips=0 row honest on a long list).
        scrollSkipped = 0,
        infos = 0,
        detailLines = 0,
        maxTextOverW = 0,
        maxTextOverH = 0,
        minTargetPx = 0,
        minTargetName = "-",
        targetsMeasured = 0,
        registeredTargets = 0,
        worstContrast = 0,
        worstContrastName = "-",
        scrollFrames = 0,
        workArea = nil,
        measuredRect = nil,
    }
end

-- Runs every check over `root` at the screen size the client currently has.
-- `ctx` comes from captureContext(); `opts.registered` is the framework's
-- registered-interactive list (touch floor) and `opts.maxDetails` caps printed
-- detail lines - the counts in `stats` are never capped.
function UiLayoutCheck.runChecks(panelName, root, ctx, opts)
    opts = opts or {}
    local maxDetails = opts.maxDetails or 12
    local stats = UiLayoutCheck.newStats()
    local lines = {}
    stats.workArea = ctx.workArea

    local function emit(code, where, numbers, kind)
        stats.detailLines += 1
        if stats.detailLines <= maxDetails then
            table.insert(
                lines,
                string.format(
                    "%s: UI-LAYOUT %s %s — %s",
                    kind or "FAIL",
                    code,
                    ("%s/%s"):format(panelName, where),
                    numbers
                )
            )
        end
    end

    local rootRect = UiLayoutCheck.readRect(root)
    stats.measuredRect = rootRect
    local onScreen, _, worst, edge = UiLayoutCheck.containment(ctx.workArea, rootRect, PX_TOLERANCE)
    if not onScreen then
        stats.offScreen += 1
        emit(
            "OFF-SCREEN",
            "root",
            ("%s past the work area by %.1fpx (root %.0fx%.0f @ %.0f,%.0f; work area %.0fx%.0f @ %.0f,%.0f)"):format(
                tostring(edge),
                worst,
                rootRect.w,
                rootRect.h,
                rootRect.x,
                rootRect.y,
                ctx.workArea.w,
                ctx.workArea.h,
                ctx.workArea.x,
                ctx.workArea.y
            )
        )
    end

    -- TEXT-OVERFLOW + LOW-CONTRAST, label by label
    local minRatio = ctx.minRatio or CONTRAST_MIN_RATIO
    -- The same list drives the clip rules further down, so it is kept, not rebuilt.
    local labelList = UiLayoutCheck.labelsUnder(root)
    for _, label in ipairs(labelList) do
        stats.labels += 1
        local box = UiLayoutCheck.readRect(label)
        local bounds = label.TextBounds
        local fitsFlag = label.TextFits
        local fits, overW, overH = UiLayoutCheck.textFitsBox(bounds.X, bounds.Y, box.w, box.h, 0)

        if hasFlag(label, "AllowTruncate") and label.TextTruncate.Name ~= "None" then
            stats.truncateAllowed += 1
            if not fits then
                emit(
                    "TRUNCATE-ALLOWED",
                    pathOf(label, root),
                    ("text %.0fx%.0f in box %.0fx%.0f, truncation is the design (TextFits=%s)"):format(
                        bounds.X,
                        bounds.Y,
                        box.w,
                        box.h,
                        tostring(fitsFlag)
                    ),
                    "INFO"
                )
            end
        elseif not fitsFlag or not fits then
            stats.textOverflow += 1
            stats.maxTextOverW = math.max(stats.maxTextOverW, overW)
            stats.maxTextOverH = math.max(stats.maxTextOverH, overH)
            emit(
                "TEXT-OVERFLOW",
                pathOf(label, root),
                ("TextFits=%s text %.0fx%.0f vs box %.0fx%.0f (over %.0fx / %.0fy; wrapped=%s truncate=%s size=%.0f)"):format(
                    tostring(fitsFlag),
                    bounds.X,
                    bounds.Y,
                    box.w,
                    box.h,
                    overW,
                    overH,
                    tostring(label.TextWrapped),
                    label.TextTruncate.Name,
                    label.TextSize
                )
            )
        end

        local backing, backingNode = UiLayoutCheck.backingOf(label)
        if backing == nil then
            stats.noBacking += 1
            emit(
                "NO-BACKING",
                pathOf(label, root),
                ("%s has no opaque ancestor to read against"):format(label.Name),
                "INFO"
            )
        else
            -- The eye reads the brighter of the text colour and a visible stroke, so the
            -- best of the two is what has to clear the floor; a nil ratio means the pair
            -- could not be read at all, which is reported but never counted as a failure.
            local best, bestColour = nil, nil
            for _, colour in ipairs(UiLayoutCheck.textColoursOf(label)) do
                local ratio = UiLayoutCheck.contrastRatio(colour, backing)
                if ratio ~= nil and (best == nil or ratio > best) then
                    best, bestColour = ratio, colour
                end
            end
            if best == nil then
                stats.noBacking += 1
                emit("NO-BACKING", pathOf(label, root), ("no readable colour pair for %s"):format(label.Name), "INFO")
            else
                if stats.worstContrastName == "-" or best < stats.worstContrast then
                    stats.worstContrast, stats.worstContrastName = best, pathOf(label, root)
                end
                if best < minRatio then
                    stats.contrastFails += 1
                    emit(
                        "LOW-CONTRAST",
                        pathOf(label, root),
                        ("ratio %.2f < %.1f (text %.0f,%.0f,%.0f on %s = %.0f,%.0f,%.0f)"):format(
                            best,
                            minRatio,
                            bestColour.r,
                            bestColour.g,
                            bestColour.b,
                            backingNode.Name,
                            backing.r,
                            backing.g,
                            backing.b
                        )
                    )
                end
            end
        end
    end

    -- OUT-OF-PARENT / OFF-SCREEN / SMALL-TARGET, interactive by interactive.
    -- The touch floor uses the framework's own registry (UiFramework.lua:380
    -- GetRegisteredInteractives) when it was handed in; every visible interactive
    -- is still measured for containment.
    local interactives = UiLayoutCheck.interactivesUnder(root)
    local registeredHere = {}
    if type(opts.registered) == "table" then
        for _, element in ipairs(opts.registered) do
            local alive, inside = pcall(function()
                return element ~= nil and element:IsDescendantOf(root)
            end)
            if alive and inside and UiLayoutCheck.measurable(element) then
                table.insert(registeredHere, element)
            end
        end
    end
    stats.registeredTargets = #registeredHere
    local floorSet = if #registeredHere > 0 then registeredHere else interactives

    local seenLost = {}
    for _, element in ipairs(interactives) do
        local box = UiLayoutCheck.readRect(element)
        stats.targetsMeasured += 1
        local parent = element.Parent
        if parent ~= nil and parent:IsA("GuiObject") then
            -- a list's row has the whole canvas to stand on, not only the part in view
            local room = UiLayoutCheck.canvasRect(parent) or UiLayoutCheck.readRect(parent)
            local inside, _, pastValue, pastEdge = UiLayoutCheck.containment(room, box, PX_TOLERANCE)
            if not inside then
                stats.outOfParent += 1
                emit(
                    "OUT-OF-PARENT",
                    pathOf(element, root),
                    ("%s past parent %s by %.1fpx (element %.0fx%.0f @ %.0f,%.0f; parent %.0fx%.0f @ %.0f,%.0f)"):format(
                        tostring(pastEdge),
                        parent.Name,
                        pastValue,
                        box.w,
                        box.h,
                        box.x,
                        box.y,
                        room.w,
                        room.h,
                        room.x,
                        room.y
                    )
                )
            end
        end
        local lost = UiLayoutCheck.offScreen(element, root, ctx.workArea, PX_TOLERANCE)
        if lost ~= nil and not seenLost[lost.what] then
            seenLost[lost.what] = true -- a list is told once, not once per row
            stats.offScreen += 1
            emit(
                "OFF-SCREEN",
                pathOf(lost.what, root),
                ("%.0fx%.0f @ %.0f,%.0f is %.1fpx past the %s edge of the work area"):format(
                    lost.box.w,
                    lost.box.h,
                    lost.box.x,
                    lost.box.y,
                    lost.past,
                    tostring(lost.edge)
                )
            )
        end
    end

    for _, element in ipairs(floorSet) do
        local box = UiLayoutCheck.readRect(element)
        local shortest = math.min(box.w, box.h)
        if stats.minTargetName == "-" or shortest < stats.minTargetPx then
            stats.minTargetPx, stats.minTargetName = shortest, pathOf(element, root)
        end
        -- Config/Ui.MinInteractiveSize (48) is the floor for every interactive; a panel
        -- may raise one element's floor with the TouchTargetBase attribute (or the runner
        -- raises the whole panel's with opts.touchBase), exactly like the 60px close chips.
        local base = element:GetAttribute("TouchTargetBase")
        if type(base) ~= "number" then
            base = opts.touchBase
        end
        local floor = UiLayoutCheck.touchFloor(if type(base) == "number" then base else nil, ctx.scale, ctx.minSize)
        if shortest + PX_TOLERANCE < floor then
            stats.smallTargets += 1
            emit(
                "SMALL-TARGET",
                pathOf(element, root),
                ("%.0fx%.0f below floor %.0fpx (min %.0f, base %s, scale %.2f; registry=%s)"):format(
                    box.w,
                    box.h,
                    floor,
                    ctx.minSize,
                    tostring(base),
                    ctx.scale,
                    tostring(#registeredHere > 0)
                )
            )
        end
    end

    -- OVERLAP / COVER-BY-OPAQUE between visible interactives. Nested buttons are
    -- already collapsed into one target by interactivesUnder, so a hit here is two
    -- real targets fighting for the same pixels.
    for index = 1, #interactives do
        for other = index + 1, #interactives do
            local a, b = interactives[index], interactives[other]
            local ra, rb = UiLayoutCheck.readRect(a), UiLayoutCheck.readRect(b)
            local hit = UiLayoutCheck.intersect(ra, rb)
            if hit ~= nil and UiLayoutCheck.area(hit) > OVERLAP_AREA_TOLERANCE then
                local where = ("%s + %s"):format(pathOf(a, root), pathOf(b, root))
                if hasFlag(a, "AllowOverlap") or hasFlag(b, "AllowOverlap") then
                    stats.infos += 1
                    emit(
                        "OVERLAP-ALLOWED",
                        where,
                        ("%.0fpx^2 overlap is the design"):format(UiLayoutCheck.area(hit)),
                        "INFO"
                    )
                else
                    local za, zb = UiLayoutCheck.paintOrder(a, b)
                    local upper, lowerRect = a, rb
                    if za < zb then
                        upper, lowerRect = b, ra
                    end
                    local covered = UiLayoutCheck.area(hit) / math.max(1, UiLayoutCheck.area(lowerRect))
                    local opaque = (1 - upper.BackgroundTransparency) >= COVER_ALPHA_FLOOR
                    if covered >= COVER_FRACTION and opaque then
                        stats.coveredByOpaque += 1
                        emit(
                            "COVER-BY-OPAQUE",
                            where,
                            ("%.0fpx^2 = %.0f%% of the lower target under an opaque higher-Z element (z %d vs %d)"):format(
                                UiLayoutCheck.area(hit),
                                covered * 100,
                                za,
                                zb
                            )
                        )
                    else
                        stats.overlaps += 1
                        emit(
                            "OVERLAP",
                            where,
                            ("%.0fpx^2 (%.0f%% of lower target; z %d vs %d; %.0fx%.0f@%.0f,%.0f vs %.0fx%.0f@%.0f,%.0f)"):format(
                                UiLayoutCheck.area(hit),
                                covered * 100,
                                za,
                                zb,
                                ra.w,
                                ra.h,
                                ra.x,
                                ra.y,
                                rb.w,
                                rb.h,
                                rb.x,
                                rb.y
                            )
                        )
                    end
                end
            end
        end
    end

    -- VIEWPORT-CLIP + OVER-COMPONENT. Both rules judge the strip of pixels
    -- a caption paints - the alignment-offset TextBounds inside its box, from
    -- textRect - and not the box itself. OVERLAP / COVER-BY-OPAQUE only ever pair
    -- interactives with interactives, and TEXT-OVERFLOW compares TextBounds with the
    -- label's own box, so a caption that fits itself while being clipped by the screen
    -- or painted over by a button used to read clean.
    local clipFloor = ctx.viewportClipFloor or VIEWPORT_VISIBLE_FLOOR
    local clipFormat = "%s hides %.0fpx^2 of a %.0fx%.0f caption strip (clipped l%.0f t%.0f r%.0f b%.0f); "
        .. "%.0f%% of the strip still visible (%d ancestor clipper%s)"
    -- The ornament list for the OVER-COMPONENT extension (PAIR A at the end of this loop body),
    -- built once like `interactives` above rather than per label.
    local ornaments = UiLayoutCheck.ornamentsUnder(root)
    for labelIndex, label in ipairs(labelList) do
        -- Invisible text paints nothing, so nothing can be clipped or covered;
        -- labelsUnder already drops empty Text and hidden subtrees (measurable).
        if label.TextTransparency < 1 then
            local box = UiLayoutCheck.readRect(label)
            local bounds = label.TextBounds
            local strip =
                UiLayoutCheck.textRect(box, bounds.X, bounds.Y, label.TextXAlignment.Name, label.TextYAlignment.Name)
            local stripArea = UiLayoutCheck.area(strip)
            local labelPath = pathOf(label, root)

            if stripArea > 0 then
                -- VIEWPORT-CLIP: the work area plus every ancestor that really clips.
                -- A caption under a ScrollingFrame is handed to the scroll rules first
                -- (its pixels are scroll-reachable, not lost), so it is counted in
                -- scrollSkipped and never in viewportClips.
                local scrollOwned = scrollSpace(label, root)
                if scrollOwned then
                    stats.scrollSkipped += 1
                end
                local clippers = { { name = "viewport", rect = ctx.workArea } }
                for _, clip in ipairs(clipperChain(label, root)) do
                    table.insert(clippers, { name = pathOf(clip.node, root), rect = clip.rect })
                end
                local rects = {}
                for _, clip in ipairs(clippers) do
                    table.insert(rects, clip.rect)
                end
                local visible, lost = UiLayoutCheck.clipRect(strip, rects)
                local shown = UiLayoutCheck.area(visible) / stripArea
                if (not scrollOwned) and shown < clipFloor then
                    -- Which clipper took the pixels: the one that hides most on its
                    -- own, the work area included. Pre-fix the viewport's own loss was
                    -- never computed (the loop started at index 2), so a viewport clip
                    -- printed `hides 0px` next to per-edge numbers that said otherwise
                    -- (seen in a live run at 1920x1080).
                    local primary, primaryLoss = clippers[1].name, 0
                    for index, clip in ipairs(clippers) do
                        local alone = UiLayoutCheck.clipRect(strip, { clip.rect })
                        local loss = stripArea - UiLayoutCheck.area(alone)
                        if index == 1 or loss > primaryLoss then
                            primary, primaryLoss = clip.name, loss
                        end
                    end
                    local numbers = clipFormat:format(
                        primary,
                        primaryLoss,
                        strip.w,
                        strip.h,
                        lost.left,
                        lost.top,
                        lost.right,
                        lost.bottom,
                        shown * 100,
                        #clippers - 1,
                        if #clippers - 1 == 1 then "" else "s"
                    )
                    if hasFlag(label, "AllowClip") then
                        stats.infos += 1
                        emit("VIEWPORT-CLIP", labelPath, ("AllowClip on the label: %s"):format(numbers), "INFO")
                    else
                        stats.viewportClips += 1
                        emit("VIEWPORT-CLIP", labelPath, numbers)
                    end
                end
                -- OVER-COMPONENT: every visible interactive that is not this label, an
                -- ancestor of it, or a descendant of it - a button's own caption is the
                -- legit case (and interactivesUnder already collapsed nested buttons).
                for _, target in ipairs(interactives) do
                    if target ~= label and not label:IsDescendantOf(target) and not target:IsDescendantOf(label) then
                        local alpha = 1 - target.BackgroundTransparency
                        local zText, zTarget = UiLayoutCheck.paintOrder(label, target)
                        local verdict, covered, hitArea =
                            UiLayoutCheck.overComponent(strip, UiLayoutCheck.readRect(target), zText, zTarget, alpha)
                        if verdict ~= "clear" then
                            local where = ("%s + %s"):format(labelPath, pathOf(target, root))
                            local zNote = ("z %d vs %d, covered %.0f%% of the caption, %.0fpx^2, alpha %.2f"):format(
                                zTarget,
                                zText,
                                covered * 100,
                                hitArea,
                                alpha
                            )
                            if hasFlag(label, "AllowOverComponent") or hasFlag(target, "AllowOverComponent") then
                                -- The escape hatch, symmetric with AllowClip: the finding is
                                -- demoted to an INFO that names the flag, never hidden.
                                stats.infos += 1
                                emit(
                                    "OVER-COMPONENT",
                                    where,
                                    ("AllowOverComponent on the caption or the target; %s"):format(zNote),
                                    "INFO"
                                )
                            elseif verdict == "under" then
                                -- The caption is painted on top of the target, so the only
                                -- way it is unreadable is contrast against what the target
                                -- paints BEHIND it: the target's own background composited
                                -- over the caption's backing, judged by the same WCAG maths
                                -- as LOW-CONTRAST (which is why the FAIL names both codes).
                                local backing = UiLayoutCheck.backingOf(label)
                                local best = nil
                                if backing ~= nil then
                                    local behind =
                                        UiLayoutCheck.composite(colour3ToTable(target.BackgroundColor3), alpha, backing)
                                    for _, colour in ipairs(UiLayoutCheck.textColoursOf(label)) do
                                        local ratio = UiLayoutCheck.contrastRatio(colour, behind)
                                        if ratio ~= nil and (best == nil or ratio > best) then
                                            best = ratio
                                        end
                                    end
                                end
                                if best == nil or best >= minRatio then
                                    stats.infos += 1
                                    emit(
                                        "OVER-COMPONENT",
                                        where,
                                        ("caption on top of the target, contrast holds%s; %s"):format(
                                            if best == nil then " (no opaque backing to measure)" else "",
                                            zNote
                                        ),
                                        "INFO"
                                    )
                                else
                                    stats.overComponents += 1
                                    emit(
                                        "OVER-COMPONENT",
                                        where,
                                        ("LOW-CONTRAST underneath: ratio %.2f < %.1f; %s"):format(best, minRatio, zNote)
                                    )
                                end
                            else
                                stats.overComponents += 1
                                emit(
                                    "OVER-COMPONENT",
                                    where,
                                    ("%s by the target; %s"):format(
                                        if verdict == "cover" then "COVERED" else "painted over",
                                        zNote
                                    )
                                )
                            end
                        end
                    end
                end
                -- OVER-COMPONENT extension (v3). The pair
                -- above walks `interactives`, so two shapes stayed invisible and shipped in the
                -- committed captures: PAIR A, a caption's ink vs a drawn ORNAMENT that is not a
                -- control at all (the panel head's brass corner fastener sat on the first letter
                -- of the eyebrow line at every size); and
                -- PAIR B below, a caption's ink vs ANOTHER free caption (the disabled tab's reason
                -- printed over a focus hint at 390x844). Both feed
                -- `overComponents`, the same defect the interactive pair feeds, and both honour
                -- the same `AllowOverComponent` escape. Dedup: a pair is skipped when either side
                -- belongs to a control (the interactive pair already grades "a caption crosses a
                -- button"), and `ornamentCollision` drops the two shapes that are not this bug: an
                -- ornament that encloses the strip (that is the plate the caption sits on, already
                -- judged by LOW-CONTRAST) and an element the ink only clips an edge of. Which side
                -- is on top is reported, not required — the fastener is unreadable either way.
                for _, ornament in ipairs(ornaments) do
                    local owner = interactiveOwner(label)
                    local outsideOwnControl = (owner == nil) or (not ornament:IsDescendantOf(owner))
                    if
                        outsideOwnControl
                        and not label:IsDescendantOf(ornament)
                        and not ornament:IsDescendantOf(label)
                    then
                        local ornamentRect = UiLayoutCheck.readRect(ornament)
                        local zText, zOrnament = UiLayoutCheck.paintOrder(label, ornament)
                        local alpha = 1 - ornament.BackgroundTransparency
                        local collides, hitArea, ornamentShare, stripShare =
                            UiLayoutCheck.ornamentCollision(strip, ornamentRect, alpha)
                        if collides then
                            local where = ("%s + %s"):format(labelPath, pathOf(ornament, root))
                            local how = if zOrnament > zText
                                then "the element paints over the ink"
                                else "the ink paints over the element"
                            local numbers = (
                                "ornament pair: the ink and a drawn element share %.0fpx^2 (%.0f%% of the caption "
                                .. "strip, %.0f%% of the element itself), z %d vs %d, element %.0fx%.0f@%.0f,%.0f, %s"
                            ):format(
                                hitArea,
                                stripShare * 100,
                                ornamentShare * 100,
                                zText,
                                zOrnament,
                                ornamentRect.w,
                                ornamentRect.h,
                                ornamentRect.x,
                                ornamentRect.y,
                                how
                            )
                            if hasFlag(label, "AllowOverComponent") or hasFlag(ornament, "AllowOverComponent") then
                                stats.infos += 1
                                emit(
                                    "OVER-COMPONENT",
                                    where,
                                    ("AllowOverComponent on the caption or the ornament; %s"):format(numbers),
                                    "INFO"
                                )
                            else
                                stats.overComponents += 1
                                emit("OVER-COMPONENT", where, numbers)
                            end
                        end
                    end
                end
                if label:IsA("TextLabel") and interactiveOwner(label) == nil then
                    -- PAIR B: every unordered caption pair is judged once, from the higher
                    -- index up, and only between FREE TextLabels — a control's own caption is
                    -- already graded against every control by the interactive pair above.
                    for other = labelIndex + 1, #labelList do
                        local second = labelList[other]
                        if
                            second:IsA("TextLabel")
                            and interactiveOwner(second) == nil
                            and second.TextTransparency < 1
                            and not label:IsDescendantOf(second)
                            and not second:IsDescendantOf(label)
                        then
                            local secondBox = UiLayoutCheck.readRect(second)
                            local secondBounds = second.TextBounds
                            local secondStrip = UiLayoutCheck.textRect(
                                secondBox,
                                secondBounds.X,
                                secondBounds.Y,
                                second.TextXAlignment.Name,
                                second.TextYAlignment.Name
                            )
                            if UiLayoutCheck.area(secondStrip) > 0 then
                                local zText, zSecond = UiLayoutCheck.paintOrder(label, second)
                                local secondAlpha = math.max(0, 1 - second.TextTransparency)
                                local verdict, covered, hitArea =
                                    UiLayoutCheck.overComponent(strip, secondStrip, zText, zSecond, secondAlpha)
                                if verdict ~= "clear" then
                                    local where = ("%s + %s"):format(labelPath, pathOf(second, root))
                                    local numbers = (
                                        "caption pair: the two inks print on each other (%.0fpx^2, %.0f%% of the first "
                                        .. "strip, z %d vs %d; %.0fx%.0f@%.0f,%.0f vs %.0fx%.0f@%.0f,%.0f)"
                                    ):format(
                                        hitArea,
                                        covered * 100,
                                        zSecond,
                                        zText,
                                        strip.w,
                                        strip.h,
                                        strip.x,
                                        strip.y,
                                        secondStrip.w,
                                        secondStrip.h,
                                        secondStrip.x,
                                        secondStrip.y
                                    )
                                    if
                                        hasFlag(label, "AllowOverComponent") or hasFlag(second, "AllowOverComponent")
                                    then
                                        stats.infos += 1
                                        emit(
                                            "OVER-COMPONENT",
                                            where,
                                            ("AllowOverComponent on either caption; %s"):format(numbers),
                                            "INFO"
                                        )
                                    else
                                        stats.overComponents += 1
                                        emit("OVER-COMPONENT", where, numbers)
                                    end
                                end
                            end
                        end
                    end
                end
            end
        end
    end

    -- SHORT-CANVAS / UNSCROLLABLE
    for _, frame in ipairs(UiLayoutCheck.scrollingFramesUnder(root)) do
        stats.scrollFrames += 1
        local canvas, view = frame.AbsoluteCanvasSize, frame.AbsoluteSize
        local contentH, rows = UiLayoutCheck.contentExtent(frame)
        if rows > 0 then
            local pad = frame:GetAttribute("CanvasPaddingBottom")
            local reaches, unreachable, scrollable, needed =
                UiLayoutCheck.scrollCoverage(canvas.Y, view.Y, contentH, if type(pad) == "number" then pad else nil)
            if not reaches then
                stats.scrollIssues += 1
                emit(
                    "SHORT-CANVAS",
                    pathOf(frame, root),
                    ("canvas %.0fpx < content %.0fpx — last %.0fpx unreachable (%d rows)"):format(
                        canvas.Y,
                        needed,
                        unreachable,
                        rows
                    )
                )
            end
            if needed > view.Y + PX_TOLERANCE and not scrollable then
                stats.scrollIssues += 1
                emit(
                    "UNSCROLLABLE",
                    pathOf(frame, root),
                    ("content %.0fpx > view %.0fpx, but canvas %.0fpx / ScrollBarThickness %.1f / direction %s"):format(
                        needed,
                        view.Y,
                        canvas.Y,
                        frame.ScrollBarThickness,
                        frame.ScrollingDirection.Name
                    )
                )
            end
        end
    end

    if stats.detailLines > maxDetails then
        table.insert(
            lines,
            string.format(
                "INFO: UI-LAYOUT %s — detail lines capped at %d, counts are complete",
                panelName,
                maxDetails
            )
        )
    end
    return stats, lines
end

-- One dense row for the baseline table (the kickoff wants numbers first); the
-- detail lines stay in the evidence log.
local SUMMARY_FORMAT = "BASELINE %s %s: labels=%d textOverflow=%d truncAllowed=%d outOfParent=%d offScreen=%d "
    .. "overlap=%d covered=%d smallTarget=%d scrollIssue=%d contrastFail=%d noBacking=%d targets=%d(reg=%d) frames=%d "
    .. "maxOver=%.0fx%.0f minTarget=%s@%.0fpx worstContrast=%s@%.2f root=%.0fx%.0f@%.0f,%.0f work=%.0fx%.0f@%.0f,%.0f "
    .. "overComponents=%d viewportClips=%d"

function UiLayoutCheck.summaryLine(sizeName, panelName, stats)
    return SUMMARY_FORMAT:format(
        sizeName,
        panelName,
        stats.labels,
        stats.textOverflow,
        stats.truncateAllowed,
        stats.outOfParent,
        stats.offScreen,
        stats.overlaps,
        stats.coveredByOpaque,
        stats.smallTargets,
        stats.scrollIssues,
        stats.contrastFails,
        stats.noBacking,
        stats.targetsMeasured,
        stats.registeredTargets,
        stats.scrollFrames,
        stats.maxTextOverW,
        stats.maxTextOverH,
        stats.minTargetName,
        stats.minTargetPx,
        stats.worstContrastName,
        stats.worstContrast,
        stats.measuredRect and stats.measuredRect.w or 0,
        stats.measuredRect and stats.measuredRect.h or 0,
        stats.measuredRect and stats.measuredRect.x or 0,
        stats.measuredRect and stats.measuredRect.y or 0,
        stats.workArea and stats.workArea.w or 0,
        stats.workArea and stats.workArea.h or 0,
        stats.workArea and stats.workArea.x or 0,
        stats.workArea and stats.workArea.y or 0,
        stats.overComponents,
        stats.viewportClips
    )
end

-- What the baseline table's defect column counts (INFO findings are excluded).
function UiLayoutCheck.defectCount(stats)
    return stats.textOverflow
        + stats.outOfParent
        + stats.offScreen
        + stats.overlaps
        + stats.coveredByOpaque
        + stats.smallTargets
        + stats.scrollIssues
        + stats.contrastFails
        + stats.overComponents
        + stats.viewportClips
end

return UiLayoutCheck
