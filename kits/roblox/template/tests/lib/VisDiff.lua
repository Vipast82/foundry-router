--!nonstrict
--[[
VisDiff.lua - the pure half of the kit's visual feedback harness (docs/VISUAL_FEEDBACK_RULE.md).
Rojo- or push-mounted at ReplicatedStorage.TestLib.VisDiff; tests/lib/VisHarness.lua reads the live
PlayerGui and hands the raw values to this module, and tests/lune/specs/VisDiff.spec.luau tests it
without Studio. No requires, no Instances.

A snapshot is { gui = { [key] = entry }, world = { [key] = value }, info = { [key] = value } }.
world = what is drawn in the 3D view; info = values nobody sees (attributes): named, never counted.
    VisDiff.snapshotKey(path, seen) -> key     the object's full name; "#n" for a repeated name
    VisDiff.drawn(raw, screenW, screenH) -> boolean   does the object paint pixels on the screen
    VisDiff.node(raw) -> entry                 text, image, transparency bucket, colour, outline, x y w h to 4 px
raw = { path, text, image, bg, tt?, it?, group?, color?, stroke?, x, y, w, h } (bg / tt / it =
Background, Text and Image transparency; group = the strongest GroupTransparency of the CanvasGroups
above it; color and stroke = the harness's strings for the painted colours and a visible UIStroke).

    VisDiff.diff(quietA, quietB, after, more?) -> { added, removed, text, moved, restyled, world, noise, total, info, samples }
An object or a world value that differs between two quiet snapshots is noise (a timer, an animation):
it is never counted. `more` = the quiet snapshots taken between A and B, in order; each consecutive
pair adds to the noise. Everything else is `after` held against `quietB`.
    VisDiff.changed(d) -> boolean
    VisDiff.summary(d) -> "gui +a -r text t moved m style s; world w" [ "; not visible: player.Coins ..." ]
    VisDiff.verdict(row, d) -> ok, "PASS: VIS <id> ..." | "FAIL: VIS <id> ..."   the row's one assert line
    VisDiff.phases(row) -> { "before", "after" [, "later"] }
    VisDiff.caption(row, phase, sprint?) -> "<sprint> | <id> | 2 after +0.5 s | EXPECT: <expect>"   (<= 200 characters)
    VisDiff.frameName(row, phase) -> "<id>__<n>_<phase>_1920x1080.webp"   (row.size, e.g. "390x844", replaces the size)
    VisDiff.framePath(row, phase, sprint?) -> "<VisDiff.EVIDENCE>/<sprint>/<group>/<frame name>"

The sprint is the `sprint` argument, else row.sprint, else read from the row's suite id
("VIS_1a_s1" -> "VIS-1a"). VisDiff.EVIDENCE is game.toml's [gate] evidence_folder (default
docs/evidence): a suite that uses another folder sets it.
--]]

local VisDiff = {}

VisDiff.GRID = 4 -- px: positions and sizes are rounded to it
VisDiff.BUCKETS = 4 -- transparency steps of 0.25
VisDiff.CLEAR = 0.95 -- at or above this transparency nothing is painted
VisDiff.CAPTION_MAX = 200
VisDiff.FRAME_SIZE = "1920x1080"
VisDiff.SAMPLES = 6
VisDiff.EVIDENCE = "docs/evidence" -- game.toml [gate] evidence_folder

local PHASES = {
    before = { n = 1, label = "1 before" },
    after = { n = 2, label = "2 after +0.5 s" },
    later = { n = 3, label = "3 later +3 s" },
}
local FIELDS = { "text", "image", "alpha", "color", "stroke", "x", "y", "w", "h" }

function VisDiff.snapshotKey(path, seen)
    local n = (seen[path] or 0) + 1
    seen[path] = n
    if n == 1 then
        return path
    end
    return path .. "#" .. n
end

function VisDiff.drawn(raw, screenW, screenH)
    if raw.w <= 0 or raw.h <= 0 then
        return false
    end
    if raw.x >= screenW or raw.y >= screenH or raw.x + raw.w <= 0 or raw.y + raw.h <= 0 then
        return false
    end
    if (raw.group or 0) >= VisDiff.CLEAR then
        return false
    end
    if raw.bg < VisDiff.CLEAR or raw.stroke ~= nil then
        return true
    end
    if raw.text ~= nil and raw.text ~= "" and (raw.tt or 0) < VisDiff.CLEAR then
        return true
    end
    return raw.image ~= nil and raw.image ~= "" and (raw.it or 0) < VisDiff.CLEAR
end

local function grid(value)
    return math.floor(value / VisDiff.GRID + 0.5) * VisDiff.GRID
end

local function bucket(value)
    return math.floor(math.clamp(value or 1, 0, 1) * VisDiff.BUCKETS + 0.5)
end

function VisDiff.node(raw)
    return {
        text = raw.text or "",
        image = raw.image or "",
        alpha = string.format("%d/%d/%d/%d", bucket(raw.bg), bucket(raw.tt), bucket(raw.it), bucket(raw.group or 0)),
        color = raw.color or "",
        stroke = raw.stroke or "",
        x = grid(raw.x),
        y = grid(raw.y),
        w = grid(raw.w),
        h = grid(raw.h),
    }
end

local function sameEntry(a, b)
    for _, field in FIELDS do
        if a[field] ~= b[field] then
            return false
        end
    end
    return true
end

-- the keys of both tables, sorted, so the samples of a diff do not depend on the table order
local function keysOf(a, b)
    local seen, keys = {}, {}
    for _, source in { a, b } do
        for key in source do
            if not seen[key] then
                seen[key] = true
                table.insert(keys, key)
            end
        end
    end
    table.sort(keys)
    return keys
end

function VisDiff.diff(quietA, quietB, after, more)
    local d = {
        added = 0,
        removed = 0,
        text = 0,
        moved = 0,
        restyled = 0,
        world = 0,
        noise = 0,
        total = 0,
        samples = {},
        info = {},
    }
    local function sample(text)
        if #d.samples < VisDiff.SAMPLES then
            table.insert(d.samples, text)
        end
    end

    -- the quiet snapshots in the order they were taken: A, the ones in between, B
    local quiet = { quietA }
    for _, snapshot in more or {} do
        table.insert(quiet, snapshot)
    end
    table.insert(quiet, quietB)

    local noisy = {}
    for i = 2, #quiet do
        local earlier, later = quiet[i - 1].gui, quiet[i].gui
        for _, key in keysOf(earlier, later) do
            local a, b = earlier[key], later[key]
            if not noisy[key] and (a == nil or b == nil or not sameEntry(a, b)) then
                noisy[key] = true
                d.noise += 1
            end
        end
    end
    for _, key in keysOf(quietB.gui, after.gui) do
        local was, now = quietB.gui[key], after.gui[key]
        if noisy[key] then
            continue
        elseif was == nil then
            d.added += 1
            d.total += 1
            sample("+" .. key)
        elseif now == nil then
            d.removed += 1
            d.total += 1
            sample("-" .. key)
        elseif not sameEntry(was, now) then
            d.total += 1
            if was.text ~= now.text then
                d.text += 1
                sample("text " .. key)
            end
            if was.x ~= now.x or was.y ~= now.y or was.w ~= now.w or was.h ~= now.h then
                d.moved += 1
                sample("moved " .. key)
            end
            if
                was.image ~= now.image
                or was.alpha ~= now.alpha
                or was.color ~= now.color
                or was.stroke ~= now.stroke
            then
                d.restyled += 1
                sample("style " .. key)
            end
        end
    end

    local worldNoise = {}
    for i = 2, #quiet do
        local earlier, later = quiet[i - 1].world, quiet[i].world
        for _, key in keysOf(earlier, later) do
            if not worldNoise[key] and earlier[key] ~= later[key] then
                worldNoise[key] = true
                d.noise += 1
            end
        end
    end
    for _, key in keysOf(quietB.world, after.world) do
        if not worldNoise[key] and quietB.world[key] ~= after.world[key] then
            d.world += 1
            d.total += 1
            sample(string.format("world %s %s -> %s", key, tostring(quietB.world[key]), tostring(after.world[key])))
        end
    end
    -- the action reached the data: helps to find out why nothing shows, proves nothing by itself
    local was, now = quietB.info or {}, after.info or {}
    for _, key in keysOf(was, now) do
        if was[key] ~= now[key] and #d.info < VisDiff.SAMPLES then
            table.insert(d.info, string.format("%s %s -> %s", key, tostring(was[key]), tostring(now[key])))
        end
    end
    return d
end

function VisDiff.changed(d)
    return d.total > 0
end

function VisDiff.summary(d)
    return string.format(
        "gui +%d -%d text %d moved %d style %d; world %d",
        d.added,
        d.removed,
        d.text,
        d.moved,
        d.restyled,
        d.world
    ) .. (if #d.info > 0 then "; not visible: " .. table.concat(d.info, ", ") else "")
end

-- The row's one assert line. An ungraded row is strict: `intended` needs a change,
-- `none_intended` needs none. A graded row asserts what was recorded, so its suite can be pinned:
-- `absent` holds while nothing changes; `weak` and `wrong` hold while the change is still there.
function VisDiff.verdict(row, d)
    local id = row.id
    local changed = VisDiff.changed(d)
    local counts = " (" .. VisDiff.summary(d) .. ")"
    local trigger = row.trigger.kind .. " " .. row.trigger.name
    local known = row.known
    if known ~= nil and known.grade == "absent" then
        if changed then
            return false, string.format("FAIL: VIS %s now visible: re-grade (%s)%s", id, known.handover, counts)
        end
        return true, string.format("PASS: VIS %s recorded absent (%s)", id, known.handover)
    end
    if known ~= nil then
        local recorded = string.format("recorded %s (%s)", known.grade, known.handover)
        if changed then
            return true, string.format("PASS: VIS %s a visible change followed the action, %s%s", id, recorded, counts)
        end
        return false,
            string.format(
                "FAIL: VIS %s nothing visible changed after %s: %s, re-grade%s",
                id,
                trigger,
                recorded,
                counts
            )
    end
    if row.feedback == "none_intended" then
        if changed then
            local first = d.samples[1] or "?"
            return false,
                string.format(
                    "FAIL: VIS %s something visible changed after %s, the row says none is intended%s first: %s",
                    id,
                    trigger,
                    counts,
                    first
                )
        end
        return true, string.format("PASS: VIS %s nothing visible changed, as intended%s", id, counts)
    end
    if changed then
        return true, string.format("PASS: VIS %s a visible change followed the action%s", id, counts)
    end
    return false,
        string.format("FAIL: VIS %s nothing visible changed after %s%s noise %d", id, trigger, counts, d.noise)
end

function VisDiff.phases(row)
    if row.transient then
        return { "before", "after", "later" }
    end
    return { "before", "after" }
end

-- the override, else row.sprint, else the suite id's first two parts: "VIS_1a_s1" -> "VIS-1a"
local function sprintOf(row, override)
    if override ~= nil then
        return override
    end
    if row.sprint ~= nil then
        return row.sprint
    end
    local a, b = string.match(tostring(row.suite), "^(%u+)_(%w+)_")
    assert(a, "VisDiff: row " .. tostring(row.id) .. " has no sprint and no <SPRINT>_<n>_ suite id")
    return a .. "-" .. b
end

local function phaseOf(phase)
    return assert(PHASES[phase], "VisDiff: unknown phase " .. tostring(phase))
end

-- The reviewer sees only the frame, so the caption repeats the row's expectation.
function VisDiff.caption(row, phase, sprint)
    local head = string.format("%s | %s | %s | EXPECT: ", sprintOf(row, sprint), row.id, phaseOf(phase).label)
    local text = head .. row.expect
    if #text > VisDiff.CAPTION_MAX then
        text = string.sub(text, 1, VisDiff.CAPTION_MAX - 3) .. "..."
    end
    return text
end

function VisDiff.frameName(row, phase)
    return string.format("%s__%d_%s_%s.webp", row.id, phaseOf(phase).n, phase, row.size or VisDiff.FRAME_SIZE)
end

function VisDiff.framePath(row, phase, sprint)
    return string.format(
        "%s/%s/%s/%s",
        VisDiff.EVIDENCE,
        sprintOf(row, sprint),
        row.group,
        VisDiff.frameName(row, phase)
    )
end

return VisDiff
