--!nonstrict
--[[
VisHarness.lua - the client half of the kit's visual feedback harness (docs/VISUAL_FEEDBACK_RULE.md).
Mounted at ReplicatedStorage.TestLib.VisHarness; a suite's client legs call it. It reads the live
PlayerGui and hands the raw values to VisDiff (pure, Lune-tested). It presses a control only through
the seam a player's input goes through, never an adapter method or a model function:
    button   Harness.seams.click(name)       the game's button seam (the handler a click runs)
    verb     Harness.seams.verb(name)        the handler the bound action calls
    prompt   InputHoldBegin / InputHoldEnd on the station's ProximityPrompt
    pointer  Harness.seams.pointer(kind, x, y)   "tap:<target>" at the screen point of
             Harness.targets[target], or "drag:<anything>"
    server   nothing here: the server stage made the event, the client only looks

The kit knows nothing about the game's UI, so the game fills the seams once (a client test module):
    Harness.seams.click = function(name) -> ok, err      press the drawn button of that name
    Harness.seams.verb = function(name) -> ok, why       run the bound action's handler (ok must
                                                         be exactly true; click treats nil as done)
    Harness.seams.pointer = function(kind, x, y) -> ok, why
    Harness.seams.open = function(panel) -> ok, why      "open:<Panel>" pre words
    Harness.seams.closeAll = function() -> ok, why       every panel closed before a row
    Harness.seams.depth = function() -> number           open panels (a prompt row that must open one)
A trigger whose seam is not set fails with a line that names it. A row marked `unreachable` passes
only when the game itself refuses the press: an error, an unset seam or the wrong viewport fails it.

Rows come from Harness.plant(row), or from the game's action matrix when it has one:
TestLib.ActionMatrix (a module returning { Groups = { "<group>", ... } }) and one
TestLib.ActionMatrix_<group> per group (a list of rows). A row:
    { id, group, suite, sprint?, feedback = "intended" | "none_intended", expect, transient?,
      trigger = { kind, name, pre? }, unreachable?, known? = { grade, handover }, watch?, size?,
      captionAt? }

    Harness.before(id) -> lines   panels closed, the row's `trigger.pre` words run, the screen still,
                                  the quiet snapshots, caption "before", CAPTURE_READY frame 1
    Harness.press(id) -> lines    the trigger, +0.5 s, a snapshot, the row's one assert line
                                  (VisDiff.verdict), caption "after", CAPTURE_READY frame 2
    Harness.later(id) -> lines    +3 s, caption "later", CAPTURE_READY frame 3 (transient rows)
    Harness.reset() -> lines      caption off, panels closed, the held row dropped
    Harness.snapshot(row) -> { gui, world, info }   every drawn GuiObject of the PlayerGui but the caption
                                  and the engine's guis; world = what is drawn under each Harness.worldTags
                                  tag and each row.watch path; info = the player's and the character's
                                  attributes (nobody sees them: never a visible change)
    Harness.pre[word] = function(arg, ctx) -> ok, why       the game's own `trigger.pre` words
    Harness.targets[name] = function(ctx) -> Vector3?, why  the world point of a pointer target
    Harness.prompts[name] = function(ctx) -> ProximityPrompt?, why   a prompt the name alone does not find
    Harness.fills[key] = value    `{key}` in a trigger name or a pre word; the player attribute VisFill
                                  ("key=value;key=value", set by the server stage) is read first
    Harness.dismiss[gui] = button  an overlay closed by pressing its button before a row (unless
                                  Harness.keep[gui] is true)
--]]
local CollectionService = game:GetService("CollectionService")
local Players = game:GetService("Players")
local Workspace = game:GetService("Workspace")

local TestLib = script.Parent
local VisDiff = require(TestLib:WaitForChild("VisDiff"))

local Harness = {}

Harness.CAPTION_GUI = "VIS_Caption"
Harness.CAPTION_HEIGHT = 56 -- px
Harness.QUIET_SNAPSHOTS = 5 -- 1.2 s of quiet: a 1 Hz timer always moves inside it
Harness.QUIET_STEP = 0.3
Harness.SETTLE_MAX = 3
Harness.AFTER_WAIT = 0.5
Harness.LATER_WAIT = 3
Harness.HOLD_MARGIN = 0.1 -- s a prompt hold lasts beyond its HoldDuration (raise it on a loaded client)
Harness.FILL_ATTRIBUTE = "VisFill"
Harness.seams = {}
Harness.pre = {}
Harness.targets = {}
Harness.prompts = {}
Harness.fills = {}
Harness.dismiss = {}
Harness.keep = {}
Harness.worldTags = {} -- CollectionService tags whose drawn objects are part of the world snapshot
Harness.sprint = nil -- a re-shoot sets its own sprint: its folder and caption

-- the engine's own guis: never the game's feedback
local ENGINE_GUIS = { TouchGui = true, Chat = true, BubbleChat = true, ProximityPrompts = true, Freecam = true }

local planted = {}
local matrix = nil
local held = nil -- the row between its before and its later: { row, name, quiet, ctx }

local function seam(name)
    local fn = Harness.seams[name]
    if fn == nil then
        return nil, "the game has not set Harness.seams." .. name
    end
    return fn
end

-- done, why, broken: broken = an error or a seam that is not set, never an answer of the game
local function click(name)
    local fn, why = seam("click")
    if fn == nil then
        return false, why, true
    end
    local ok, a, b = pcall(fn, name)
    if not ok then
        return false, a, true
    end
    if a == false then
        return false, b
    end
    return true
end

local function waitUntil(fn, seconds)
    local t0 = os.clock()
    while os.clock() - t0 < seconds do
        if fn() then
            return true
        end
        task.wait(0.1)
    end
    return fn()
end

local function rows()
    if matrix == nil then
        matrix = {}
        local index = TestLib:FindFirstChild("ActionMatrix")
        if index ~= nil then
            for _, group in require(index).Groups do
                for _, row in require(TestLib:WaitForChild("ActionMatrix_" .. group)) do
                    matrix[row.id] = row
                end
            end
        end
    end
    return matrix
end

function Harness.row(id)
    return planted[id] or rows()[id]
end

function Harness.plant(row)
    planted[row.id] = row
end

-- "VIS_1a" from the row's sprint or suite id: the name the harness's own lines carry
local function label(row)
    local sprint = Harness.sprint or row.sprint
    if sprint ~= nil then
        return (string.gsub(sprint, "-", "_"))
    end
    return string.match(tostring(row.suite), "^(%u+_%w+)") or "VIS"
end

local function fail(out, tag, why)
    table.insert(out, "FAIL: " .. tag .. " - " .. tostring(why))
    return out
end

-- SNAPSHOT -------------------------------------------------------------------------------------

local function rawOf(obj, group)
    local raw = {
        path = obj:GetFullName(),
        text = "",
        image = "",
        bg = obj.BackgroundTransparency,
        group = group,
        x = obj.AbsolutePosition.X,
        y = obj.AbsolutePosition.Y,
        w = obj.AbsoluteSize.X,
        h = obj.AbsoluteSize.Y,
    }
    -- only the colours that are painted: a clear fill's colour is not a change a player sees
    local colors = {}
    if raw.bg < VisDiff.CLEAR then
        table.insert(colors, obj.BackgroundColor3:ToHex())
    end
    if obj:IsA("TextLabel") or obj:IsA("TextButton") or obj:IsA("TextBox") then
        raw.text = obj.ContentText
        raw.tt = obj.TextTransparency
        if raw.text ~= "" and raw.tt < VisDiff.CLEAR then
            table.insert(colors, "t" .. obj.TextColor3:ToHex())
        end
    elseif obj:IsA("ImageLabel") or obj:IsA("ImageButton") then
        raw.image = obj.Image
        raw.it = obj.ImageTransparency
        if raw.image ~= "" and raw.it < VisDiff.CLEAR then
            table.insert(colors, "i" .. obj.ImageColor3:ToHex())
        end
    end
    raw.color = table.concat(colors, "/")
    local stroke = obj:FindFirstChildWhichIsA("UIStroke")
    if stroke and stroke.Enabled and stroke.Thickness > 0 and stroke.Transparency < VisDiff.CLEAR then
        raw.stroke = string.format("%g/%s", stroke.Thickness, stroke.Color:ToHex())
    end
    return raw
end

local function walk(parent, group, screenW, screenH, gui, seen)
    for _, child in parent:GetChildren() do
        if child:IsA("GuiObject") then
            if child.Visible then
                local below = group
                if child:IsA("CanvasGroup") then
                    below = math.max(group, child.GroupTransparency)
                end
                local raw = rawOf(child, below)
                if VisDiff.drawn(raw, screenW, screenH) then
                    gui[VisDiff.snapshotKey(raw.path, seen)] = VisDiff.node(raw)
                end
                walk(child, below, screenW, screenH, gui, seen)
            end
        elseif child:IsA("Folder") then
            walk(child, group, screenW, screenH, gui, seen)
        end
    end
end

local function find(path)
    local at = game
    for _, name in string.split(path, ".") do
        at = at and at:FindFirstChild(name)
    end
    return at
end

-- Does this one object paint something in the 3D view now?
local function drawnInWorld(object)
    if object:IsA("BasePart") then
        return math.max(object.Transparency, object.LocalTransparencyModifier) < VisDiff.CLEAR
    end
    if object:IsA("Decal") then -- and Texture
        local on = object.Parent
        return object.Transparency < VisDiff.CLEAR
            and (not on or not on:IsA("BasePart") or on.LocalTransparencyModifier < VisDiff.CLEAR)
    end
    for _, class in
        { "ParticleEmitter", "Beam", "Trail", "Light", "Fire", "Smoke", "Sparkles", "Highlight", "LayerCollector" }
    do
        if object:IsA(class) then
            return object.Enabled
        end
    end
    return false
end

-- What a camera can see of `roots`: how many objects are drawn, and where and how (to 0.1 stud), so
-- a door that opens and a part that turns red both count. Two values: something that turns all the
-- time makes the second one noise, and one object more still counts in the first.
local function look(roots)
    local count, marks = 0, {}
    for _, root in roots do
        local all = root:GetDescendants()
        table.insert(all, root)
        for _, object in all do
            if object:IsDescendantOf(Workspace) and drawnInWorld(object) then
                count += 1
                if object:IsA("BasePart") then
                    local x, y, z = object.CFrame:ToOrientation()
                    local at, size, tint = object.Position, object.Size, object.Color:ToHex()
                    table.insert(
                        marks,
                        string.format(
                            "%.1f,%.1f,%.1f/%.1f,%.1f,%.1f/%.1f,%.1f,%.1f/%s/%s",
                            at.X,
                            at.Y,
                            at.Z,
                            x,
                            y,
                            z,
                            size.X,
                            size.Y,
                            size.Z,
                            tint,
                            object.Material.Name
                        )
                    )
                elseif object:IsA("Decal") then
                    table.insert(marks, object.Texture .. "/" .. object.Color3:ToHex())
                elseif object:IsA("Light") then
                    table.insert(marks, string.format("%s/%.1f", object.Color:ToHex(), object.Brightness))
                end
            elseif
                object:IsDescendantOf(Workspace)
                and (object:IsA("TextLabel") or object:IsA("TextButton"))
                and object.Visible
            then
                table.insert(marks, object.ContentText .. "/" .. object.TextColor3:ToHex()) -- a sign
            end
        end
    end
    table.sort(marks)
    local hash = 5381
    for _, mark in marks do
        for i = 1, #mark do
            hash = (hash * 33 + string.byte(mark, i)) % 4294967296
        end
    end
    return string.format("%d drawn", count), string.format("#%08x", hash)
end

local function worldOf(row)
    local world = {}
    for _, tag in Harness.worldTags do
        local key = "tag." .. tag
        world[key], world[key .. ".look"] = look(CollectionService:GetTagged(tag))
    end
    for _, path in row and row.watch or {} do
        local root, key = find(path), "watch." .. path
        if root then
            world[key], world[key .. ".look"] = look({ root })
        else
            world[key] = "not there"
        end
    end
    return world
end

local function infoOf()
    local lp = Players.LocalPlayer
    local info = {}
    for key, value in lp:GetAttributes() do
        info["player." .. key] = tostring(value)
    end
    if lp.Character then
        for key, value in lp.Character:GetAttributes() do
            info["character." .. key] = tostring(value)
        end
    end
    return info
end

function Harness.snapshot(row)
    local camera = Workspace.CurrentCamera
    local size = camera and camera.ViewportSize or Vector2.new(1920, 1080)
    local gui, seen = {}, {}
    for _, screen in Players.LocalPlayer:WaitForChild("PlayerGui"):GetChildren() do
        -- the caption is the harness's own strip, never a result
        local skip = screen.Name == Harness.CAPTION_GUI or ENGINE_GUIS[screen.Name]
        if screen:IsA("ScreenGui") and screen.Enabled and not skip then
            walk(screen, 0, size.X, size.Y, gui, seen)
        end
    end
    return { gui = gui, world = worldOf(row), info = infoOf() }
end

-- CAPTION --------------------------------------------------------------------------------------

local function captionStrip()
    local playerGui = Players.LocalPlayer:WaitForChild("PlayerGui")
    local gui = playerGui:FindFirstChild(Harness.CAPTION_GUI)
    if gui == nil then
        gui = Instance.new("ScreenGui")
        gui.Name = Harness.CAPTION_GUI
        gui.DisplayOrder = 2000
        gui.IgnoreGuiInset = true
        gui.ResetOnSpawn = false
        local strip = Instance.new("TextLabel")
        strip.Name = "Strip"
        strip.Size = UDim2.new(1, 0, 0, Harness.CAPTION_HEIGHT)
        strip.BackgroundColor3 = Color3.new(0, 0, 0)
        strip.BorderSizePixel = 0
        strip.TextColor3 = Color3.new(1, 1, 1)
        strip.Font = Enum.Font.SourceSansBold
        strip.TextSize = 22
        strip.TextWrapped = true
        strip.TextXAlignment = Enum.TextXAlignment.Left
        local pad = Instance.new("UIPadding")
        pad.PaddingLeft = UDim.new(0, 16)
        pad.PaddingRight = UDim.new(0, 16)
        pad.Parent = strip
        strip.Parent = gui
        gui.Parent = playerGui
    end
    return gui, gui:FindFirstChild("Strip")
end

-- at the bottom edge, or at the top for a row whose cue is at the bottom (`captionAt = "top"`)
local function showCaption(row, phase)
    local gui, strip = captionStrip()
    local top = row.captionAt == "top"
    strip.AnchorPoint = Vector2.new(0, top and 0 or 1)
    strip.Position = UDim2.fromScale(0, top and 0 or 1)
    strip.Text = VisDiff.caption(row, phase, Harness.sprint)
    gui.Enabled = true
end

local function hideCaption()
    local gui = Players.LocalPlayer:WaitForChild("PlayerGui"):FindFirstChild(Harness.CAPTION_GUI)
    if gui then
        gui.Enabled = false
    end
end

-- THE STATE BEFORE A PRESS ---------------------------------------------------------------------

local function closePanels()
    local playerGui = Players.LocalPlayer:WaitForChild("PlayerGui")
    local closeAll = Harness.seams.closeAll
    if closeAll ~= nil then
        local ok, done, why = pcall(closeAll)
        if not ok then
            return false, "closeAll: " .. tostring(done)
        end
        if done == false then
            return false, why or "a panel is still open"
        end
    end
    for gui, button in Harness.dismiss do
        if Harness.keep[gui] ~= true and playerGui:FindFirstChild(gui, true) ~= nil then
            click(button)
            waitUntil(function()
                return playerGui:FindFirstChild(gui, true) == nil
            end, 4)
        end
    end
    return true
end

local function fillsNow()
    local map = {}
    local staged = Players.LocalPlayer:GetAttribute(Harness.FILL_ATTRIBUTE)
    if type(staged) == "string" then
        for pair in string.gmatch(staged, "[^;]+") do
            local key, value = string.match(pair, "^([%w_]+)=(.*)$")
            if key then
                map[key] = value
            end
        end
    end
    for key, value in Harness.fills do
        map[key] = tostring(value)
    end
    return map
end

local function fill(text, map)
    local missing = nil
    local filled = string.gsub(text, "{([%w_]+)}", function(key)
        if map[key] == nil then
            missing = missing or key
        end
        return map[key]
    end)
    if missing then
        return nil, "no value for {" .. missing .. "} in " .. text
    end
    return filled
end

-- "click:<Button>" and "open:<Panel>" are the harness's own words; the game adds the rest (Harness.pre).
local function runPre(word, ctx)
    local verb, arg = string.match(word, "^(%l+):(.+)$")
    if verb == "click" then
        local ok, err = click(arg)
        local deadline = os.clock() + 3
        while not ok and string.find(tostring(err), "hidden or disabled", 1, true) and os.clock() < deadline do
            task.wait(0.25)
            ok, err = click(arg)
        end
        if ok then
            task.wait(0.3)
        end
        return ok, err
    elseif verb == "open" then
        local fn, why = seam("open")
        if fn == nil then
            return false, why
        end
        local ok, opened, reason = pcall(fn, arg)
        if not ok then
            return false, opened
        end
        task.wait(0.3)
        return opened ~= false, "the game did not open " .. arg .. " (" .. tostring(reason) .. ")"
    elseif verb and Harness.pre[verb] then
        return Harness.pre[verb](arg, ctx)
    end
    return false, "no such pre word"
end

-- TRIGGERS -------------------------------------------------------------------------------------

local function promptFor(name, ctx)
    if Harness.prompts[name] then
        return Harness.prompts[name](ctx)
    end
    local named = nil
    for _, inst in Workspace:GetDescendants() do
        if inst.Name == name then
            named = named or inst
            local prompt = inst:IsA("ProximityPrompt") and inst or inst:FindFirstChildWhichIsA("ProximityPrompt")
            if prompt ~= nil then
                return prompt
            end
        end
    end
    if named == nil then
        return nil, "no instance named " .. name .. " in the Workspace"
    end
    return nil, name .. " has no ProximityPrompt"
end

local function positionOf(inst)
    if inst == nil then
        return nil
    elseif inst:IsA("Attachment") then
        return inst.WorldPosition
    elseif inst:IsA("BasePart") then
        return inst.Position
    elseif inst:IsA("Model") then
        return inst:GetPivot().Position
    end
    return nil
end

-- A prompt row: the character stands inside the prompt's reach before the "before" frame, so the
-- press is only the hold.
local function approach(name, ctx)
    local prompt, why = promptFor(name, ctx)
    if prompt == nil then
        return false, why
    end
    local at = positionOf(prompt.Parent)
    local character = Players.LocalPlayer.Character
    local root = character and character:FindFirstChild("HumanoidRootPart")
    if at == nil or root == nil then
        return false, "no place to stand at " .. name
    end
    root.AssemblyLinearVelocity = Vector3.zero
    root.CFrame = CFrame.new(at + Vector3.new(4, 3, 0))
    local near = waitUntil(function()
        return (root.Position - at).Magnitude <= prompt.MaxActivationDistance and prompt.Enabled
    end, 2)
    ctx.prompt = prompt
    return near, "the prompt " .. name .. " is not enabled within reach"
end

local function pointer(name, ctx)
    local kind, target = string.match(name, "^(%l+):(.+)$")
    if kind == nil then
        return false, "a pointer trigger reads tap:<target> or drag:<target>", true
    end
    local fn, why = seam("pointer")
    if fn == nil then
        return false, why, true
    end
    if kind == "drag" then
        local ok, done, reason = pcall(fn, "drag")
        if not ok then
            return false, done, true
        end
        return done ~= false, reason
    end
    local resolver = Harness.targets[target]
    if resolver == nil then
        return false, "no pointer target " .. target, true
    end
    local at, gap = resolver(ctx)
    if at == nil then
        return false, gap
    end
    local point, onScreen = Workspace.CurrentCamera:WorldToScreenPoint(at)
    if not onScreen then
        return false, "the pointer target " .. target .. " is off the screen"
    end
    local ok, done, reason = pcall(fn, kind, point.X, point.Y)
    if not ok then
        return false, done, true
    end
    return done ~= false, reason
end

--- a pre word taps a world target through the same pointer seam: Harness.tap("free_pad")
function Harness.tap(target, ctx)
    return pointer("tap:" .. target, ctx or {})
end

local function depth()
    local fn = Harness.seams.depth
    if fn == nil then
        return nil
    end
    local ok, n = pcall(fn)
    return ok and n or nil
end

local function fire(row, name, ctx)
    local kind = row.trigger.kind
    if kind == "button" then
        local ok, err, broken = click(name)
        local deadline = os.clock() + 4
        while not ok and string.find(tostring(err), "button not found", 1, true) and os.clock() < deadline do
            task.wait(0.25)
            ok, err, broken = click(name)
        end
        return ok, err, broken
    elseif kind == "verb" then
        local fn, why = seam("verb")
        if fn == nil then
            return false, why, true
        end
        local ok, live, reason = pcall(fn, name)
        if not ok then
            return false, live, true
        end
        return live == true, reason or ("no live handler for the verb " .. name)
    elseif kind == "prompt" then
        local prompt = ctx.prompt
        if prompt == nil or not prompt.Enabled then
            return false, "the prompt is not enabled"
        end
        local was = row.unreachable ~= nil and depth() or nil
        prompt:InputHoldBegin()
        task.wait(math.max(0.1, prompt.HoldDuration + Harness.HOLD_MARGIN))
        prompt:InputHoldEnd()
        task.wait(1)
        if was ~= nil and depth() == was then
            return false, "the prompt hold opened no panel"
        end
        return true
    elseif kind == "pointer" then
        return pointer(name, ctx)
    elseif kind == "server" then
        return true
    end
    return false, "no such trigger kind " .. tostring(kind), true
end

-- THE LEGS -------------------------------------------------------------------------------------

-- wait until two snapshots in a row agree (bounded: a timer never agrees, the noise takes it)
local function settle(row)
    local prev = Harness.snapshot(row)
    local t0 = os.clock()
    while os.clock() - t0 < Harness.SETTLE_MAX do
        task.wait(Harness.QUIET_STEP)
        local now = Harness.snapshot(row)
        if not VisDiff.changed(VisDiff.diff(prev, prev, now)) then
            return
        end
        prev = now
    end
end

local function capture(out, row, phase)
    showCaption(row, phase)
    task.wait(0.1)
    table.insert(out, "INFO: VIS " .. row.id .. " " .. phase .. " ms=" .. DateTime.now().UnixTimestampMillis)
    table.insert(out, "CAPTURE_READY " .. VisDiff.framePath(row, phase, Harness.sprint) .. " runtime=playtest")
end

-- A row with a `size` ("390x844") is shot at that viewport; the simulator is the runner's, so the
-- harness only reads the viewport back. nil = the row has no size or the viewport is that size.
local function sizeGap(row)
    if row.size == nil then
        return nil
    end
    local camera = Workspace.CurrentCamera
    local view = camera and camera.ViewportSize or Vector2.new(0, 0)
    local have = string.format("%dx%d", math.floor(view.X + 0.5), math.floor(view.Y + 0.5))
    if have == row.size then
        return nil
    end
    return string.format("the viewport is %s, the row needs %s", have, row.size)
end

function Harness.before(id)
    local out = {}
    held = nil
    local row = Harness.row(id)
    if row == nil then
        return fail(out, "VIS before " .. tostring(id), "no such row in the matrix")
    end
    local tag = label(row) .. " before " .. id
    -- a row the frame path cannot be made for fails here, never as an error mid-capture
    if type(row.group) ~= "string" or row.group == "" then
        return fail(out, tag, "the row has no group")
    end
    local named, pathWhy = pcall(VisDiff.framePath, row, "before", Harness.sprint)
    if not named then
        return fail(out, tag, "no sprint for the frame path (set row.sprint or Harness.sprint): " .. tostring(pathWhy))
    end
    hideCaption()
    local closed, why = closePanels()
    if not closed then
        return fail(out, tag, why)
    end
    local map, ctx = fillsNow(), { row = row }
    local name, missing = fill(row.trigger.name, map)
    if name == nil then
        return fail(out, tag, missing)
    end
    for _, word in row.trigger.pre or {} do
        local filled, gap = fill(word, map)
        if filled == nil then
            return fail(out, tag, gap)
        end
        local ok, err = runPre(filled, ctx)
        if not ok then
            return fail(out, tag, filled .. ": " .. tostring(err))
        end
    end
    if row.trigger.kind == "prompt" then
        local near, err = approach(name, ctx)
        if not near then
            return fail(out, tag, err)
        end
    end
    settle(row)
    local quiet = { Harness.snapshot(row) }
    for _ = 2, Harness.QUIET_SNAPSHOTS do
        task.wait(Harness.QUIET_STEP)
        table.insert(quiet, Harness.snapshot(row))
    end
    held = { row = row, name = name, quiet = quiet, ctx = ctx, sizeGap = sizeGap(row) }
    local objects = 0
    for _ in quiet[#quiet].gui do
        objects += 1
    end
    table.insert(out, string.format("PASS: %s the screen is still (%d drawn objects)", tag, objects))
    capture(out, row, "before")
    return out
end

function Harness.press(id)
    local out = {}
    if held == nil or held.row.id ~= id then
        return fail(out, "VIS " .. tostring(id), "press without its before leg")
    end
    local row, quiet = held.row, held.quiet
    local fired, why, broken = nil, nil, nil
    if held.sizeGap ~= nil then
        why, broken = held.sizeGap, true
    else
        fired, why, broken = fire(row, held.name, held.ctx)
    end
    if not fired and row.unreachable ~= nil and not broken then
        table.insert(
            out,
            string.format(
                "PASS: VIS %s cannot be triggered through the real path here: %s (hand-over, %s)",
                id,
                row.unreachable,
                tostring(why)
            )
        )
    elseif not fired then
        table.insert(
            out,
            string.format("FAIL: VIS %s could not press %s %s - %s", id, row.trigger.kind, held.name, tostring(why))
        )
    else
        task.wait(Harness.AFTER_WAIT)
        local more = table.move(quiet, 2, #quiet - 1, 1, {})
        local d = VisDiff.diff(quiet[1], quiet[#quiet], Harness.snapshot(row), more)
        held.diff = d
        local _, line = VisDiff.verdict(row, d)
        table.insert(out, line)
        if #d.samples > 0 then
            table.insert(out, "INFO: VIS " .. id .. " first changes: " .. table.concat(d.samples, " | "))
        end
    end
    capture(out, row, "after")
    return out
end

function Harness.later(id)
    local out = {}
    if held == nil or held.row.id ~= id then
        return fail(out, "VIS " .. tostring(id), "later without its before and press legs")
    end
    local row, quiet = held.row, held.quiet
    task.wait(Harness.LATER_WAIT)
    local more = table.move(quiet, 2, #quiet - 1, 1, {})
    local d = VisDiff.diff(quiet[1], quiet[#quiet], Harness.snapshot(row), more)
    table.insert(out, "INFO: VIS " .. id .. " later (" .. VisDiff.summary(d) .. ")")
    capture(out, row, "later")
    return out
end

--- the game's restore hooks, run first by reset (camera, input mode)
Harness.restorers = {}

function Harness.reset(tag)
    local out = {}
    held = nil
    for _, restore in Harness.restorers do
        pcall(restore)
    end
    hideCaption()
    local closed, why = closePanels()
    if closed then
        table.insert(out, "PASS: " .. tostring(tag or "VIS") .. " restore: the caption is off and no panel is open")
    else
        fail(out, tostring(tag or "VIS") .. " restore", why)
    end
    return out
end

return Harness
