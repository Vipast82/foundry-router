--!nonstrict
-- clip_to_rbxm.luau — a clip JSON -> a KeyframeSequence clip file.
--
-- The middle file of the clip tool:
--   tools/blender/export_clip_json.py writes `<Stem>_<Clip>.clip.json` (poses in each joint's parent space),
--   this tool writes the KeyframeSequence tree Roblox can publish, and
--   `tools/assets/roblox_cloud.py upload --type animation` turns that file into an Animation asset id.
--
-- Why the file is rbx_xml TEXT: Studio's `export_rbxm` writes the RBX v3 BINARY container
-- (`<roblox!` + META/INST/PROP/DATA chunks), which no external tool can write reliably. The rbx_xml v4 text
-- document holds the same tree; the default output name stays `.rbxm` (the extension the Open Cloud upload and
-- `roblox_cloud.py --type animation` take), and `.rbxmx` is accepted too (KIND_EXTS). The tree is
-- the one the engine was measured to play: one Keyframe per clip frame, a root Pose
-- with Weight 0 carrying the moved joints' Poses (flat Poses apply nothing - measured), each Pose holding the
-- joint's absolute CFrame, and a KeyframeMarker under the Keyframe it lands on (a KeyframeMarker has no
-- Time property - measured).
--
-- Usage (Lune only; never Studio):
--   lune run tools/lune/clip_to_rbxm.luau -- --file assets/exports/rigs/Sample_Idle.clip.json
--   lune run tools/lune/clip_to_rbxm.luau -- --all --dir assets/exports/rigs      (every *.clip.json)
--   lune run tools/lune/clip_to_rbxm.luau -- --selftest                          (round-trips a known clip)
local fs = require("@lune/fs")
local serde = require("@lune/serde")
local process = require("@lune/process")
local roblox = require("@lune/roblox")

local CFrame, Vector3 = roblox.CFrame, roblox.Vector3
local EPS = 1e-9

-- ---- the clip JSON is the input contract (written by tools/blender/export_clip_json.py) --------------

local function readClip(path_: string)
    local ok, buf = pcall(fs.readFile, path_)
    if not ok then
        return nil, "cannot read " .. path_
    end
    local ok2, clip = pcall(serde.decode, "json", buf :: any)
    if not ok2 or type(clip) ~= "table" then
        return nil, ("not a clip JSON (%s)"):format(tostring(clip))
    end
    return clip
end

local function rootBoneNames(clip: any): { string }
    -- JSON null decodes to nil, so the root is the one name some bone names as parent that has no parent itself.
    local roots, seen = {}, {}
    for bone, parent in pairs(clip.parents) do
        local top = type(parent) == "string" and parent or bone
        while type(clip.parents[top]) == "string" do
            top = clip.parents[top]
        end
        if not seen[top] then
            seen[top] = true
            table.insert(roots, top)
        end
    end
    table.sort(roots)
    return roots
end

local function rootBoneName(clip: any): string
    return rootBoneNames(clip)[1]
end

-- Refuse anything the writer would have to invent: every value in the output comes from the clip JSON.
local function checkClip(clip: any)
    if type(clip) ~= "table" or type(clip.samples) ~= "table" or type(clip.bones) ~= "table" then
        return false, "not a clip JSON (samples/bones)"
    end
    if type(clip.frames) ~= "number" or clip.frames < 1 or type(clip.fps) ~= "number" or clip.fps < 1 then
        return false, ("frames/fps unusable (frames=%s fps=%s)"):format(tostring(clip.frames), tostring(clip.fps))
    end
    if type(clip.clip) ~= "string" or clip.clip == "" or #clip.bones == 0 then
        return false, "no clip name or no bones"
    end
    if type(clip.parents) ~= "table" then
        return false, "no parents map (re-export with tools/blender/export_clip_json.py)"
    end
    local bones, seen = {}, {}
    for _, n in ipairs(clip.bones) do
        bones[n] = true
    end
    local roots = rootBoneNames(clip)
    if #roots ~= 1 then
        return false, ("parents map has %d roots, need exactly 1"):format(#roots)
    end
    for _, n in ipairs(clip.bones) do
        local cur, hops = n, 0
        while type(clip.parents[cur]) == "string" and hops < 1000 do
            cur, hops = clip.parents[cur], hops + 1
        end
        if cur ~= roots[1] then
            return false, ("bone %q does not reach the root %q through the parents map"):format(n, roots[1])
        end
    end
    for _, s in ipairs(clip.samples) do
        if type(s.f) ~= "number" or s.f % 1 ~= 0 or s.f < 0 or s.f > clip.frames or seen[s.f] then
            return false, ("sample frame %s is not a unique integer in 0..%d"):format(tostring(s.f), clip.frames)
        end
        seen[s.f] = true
        for joint, pose in pairs(s.poses or {}) do
            if not bones[joint] then
                return false, ("pose for %q is not a bone of %s"):format(tostring(joint), tostring(clip.family))
            end
            if type(pose.c) ~= "table" or #pose.c ~= 3 or type(pose.r) ~= "table" or #pose.r ~= 4 then
                return false, ("pose %q has no c[3]/r[4]"):format(tostring(joint))
            end
        end
    end
    for f = 0, clip.frames do
        if not seen[f] then
            return false, ("no sample for frame %d of %d"):format(f, clip.frames)
        end
    end
    for name, frames in pairs(clip.markers or {}) do
        for _, f in ipairs(type(frames) == "table" and frames or { frames }) do
            if type(f) ~= "number" or f % 1 ~= 0 or f < 0 or f > clip.frames then
                return false,
                    ("marker %s at frame %s is outside 0..%d"):format(tostring(name), tostring(f), clip.frames)
            end
        end
    end
    return true
end

-- ---- Pose values: the JSON quaternion becomes the engine's own CFrame components --------------------

-- A unit quaternion (x,y,z,w) -> the rotation's basis vectors, which are the COLUMNS of a Roblox CFrame
-- rotation (row-vector convention: p' = p * R, so R[i][j] = basis_j[i]).
local function basisVectors(x: number, y: number, z: number, w: number)
    local n = x * x + y * y + z * z + w * w
    if n < EPS then
        return nil
    end
    local s = 2 / n
    local xr, yr, zr = x * s, y * s, z * s
    local xx, yy, zz = x * xr, y * yr, z * zr
    local xy, xz, yz = x * yr, x * zr, y * zr
    local xw, yw, zw = xr * w, yr * w, zr * w
    return Vector3.new(1 - (yy + zz), xy + zw, xz - yw),
        Vector3.new(xy - zw, 1 - (xx + zz), yz + xw),
        Vector3.new(xz + yw, yz - xw, 1 - (xx + yy))
end

-- The 12 numbers a CoordinateFrame property holds, taken from the engine's own CFrame so the matrix
-- convention is never this file's guess.
local function cframeNumbers(c: { number }, r: { number }): { number }?
    local x, y, z = basisVectors(r[1], r[2], r[3], r[4])
    if x == nil then
        return nil
    end
    local cf = CFrame.fromMatrix(Vector3.new(c[1], c[2], c[3]), x, y, z)
    local out = {}
    for _, v in ipairs({ cf:GetComponents() }) do
        table.insert(out, v)
    end
    return out
end

local function num(v: number): string
    return ("%.9f"):format(v)
end

local function xmlEsc(s: string): string
    return (s:gsub("&", "&amp;"):gsub("<", "&lt;"):gsub(">", "&gt;"):gsub("\"", "&quot;"))
end

-- The root Pose anchors the joint hierarchy under each Keyframe (measured in Studio: Poses parented
-- flat under a Keyframe apply nothing). Its name is the family's root bone - the same naming rule as every
-- other Pose (Pose names are the family bone names).
local function markersAt(clip: any, f: number)
    local names = {}
    for name, frames in pairs(clip.markers or {}) do
        for _, mf in ipairs(type(frames) == "table" and frames or { frames }) do
            if mf == f then
                table.insert(names, name)
            end
        end
    end
    table.sort(names)
    return names
end

local function buildXml(clip: any): string
    local byFrame = {}
    for _, s in ipairs(clip.samples) do
        byFrame[s.f] = s.poses or {}
    end
    local out, ref = {}, 0
    local function emit(line: string)
        table.insert(out, line)
    end
    local function nextRef(): string
        ref += 1
        return ("RBX%d"):format(ref)
    end
    emit("<roblox xmlns:xmime=\"http://www.w3.org/2005/05/xmlmime\" version=\"4\">")
    emit(("\t<Item class=\"KeyframeSequence\" referent=\"%s\">"):format(nextRef()))
    emit("\t\t<Properties>")
    emit(("\t\t\t<bool name=\"Loop\">%s</bool>"):format(clip.loop and "true" or "false"))
    emit(("\t\t\t<string name=\"Name\">%s</string>"):format(xmlEsc(clip.clip)))
    emit("\t\t</Properties>")
    local rootName = rootBoneName(clip)
    local parents, children = clip.parents, {}
    for child, parent in pairs(parents) do
        if parent ~= nil then
            children[parent] = children[parent] or {}
            table.insert(children[parent], child)
        end
    end
    for _, list in pairs(children) do
        table.sort(list)
    end
    for f = 0, clip.frames do
        emit(("\t\t<Item class=\"Keyframe\" referent=\"%s\">"):format(nextRef()))
        emit("\t\t\t<Properties>")
        emit(("\t\t\t\t<float name=\"Time\">%s</float>"):format(num(f / clip.fps)))
        emit("\t\t\t</Properties>")
        local poses = byFrame[f] or {}
        -- A Pose moves a Bone only when the Poses nest along the Bone's full parent chain (measured on a
        -- cloned EN-WOLF: Root>Pelvis>Spine1>Spine2>Neck moves it, flat or skipping an ancestor gives 0).
        -- So the tree follows the parents map: a Weight-0 identity pass-through for every unposed ancestor.
        local needed = {}
        for joint in pairs(poses) do
            local cur = joint
            while cur ~= nil and not needed[cur] do
                needed[cur] = true
                cur = parents[cur]
            end
        end
        needed[rootName] = true
        local function emitPose(name: string, depth: number)
            local pad = ("\t"):rep(depth)
            emit(("%s<Item class=\"Pose\" referent=\"%s\">"):format(pad, nextRef()))
            local pose = poses[name]
            emit(pad .. "\t<Properties>")
            if pose then
                local n = cframeNumbers(pose.c, pose.r)
                if n == nil then
                    error(("pose %q at frame %d has a zero quaternion"):format(name, f))
                end
                local cf = {}
                for i, v in ipairs(n) do
                    local key = ({ "X", "Y", "Z", "R00", "R01", "R02", "R10", "R11", "R12", "R20", "R21", "R22" })[i]
                    table.insert(cf, ("<%s>%s</%s>"):format(key, num(v), key))
                end
                emit(("%s\t\t<CoordinateFrame name=\"CFrame\">%s</CoordinateFrame>"):format(pad, table.concat(cf, "")))
            end
            emit(("%s\t\t<string name=\"Name\">%s</string>"):format(pad, xmlEsc(name)))
            emit(("%s\t\t<float name=\"Weight\">%s</float>"):format(pad, pose and "1" or "0"))
            emit(pad .. "\t</Properties>")
            for _, child in ipairs(children[name] or {}) do
                if needed[child] then
                    emitPose(child, depth + 1)
                end
            end
            emit(pad .. "</Item>")
        end
        emitPose(rootName, 3)
        for _, name in ipairs(markersAt(clip, f)) do
            emit(("\t\t\t<Item class=\"KeyframeMarker\" referent=\"%s\">"):format(nextRef()))
            emit("\t\t\t\t<Properties>")
            emit(("\t\t\t\t\t<string name=\"Name\">%s</string>"):format(xmlEsc(name)))
            emit("\t\t\t\t</Properties>")
            emit("\t\t\t</Item>")
        end
        emit("\t\t</Item>")
    end
    emit("\t</Item>")
    emit("</roblox>")
    return table.concat(out, "\n") .. "\n"
end

-- ---- a reader for exactly the subset this file writes, so the selftest can round-trip ----------------
-- Line-oriented on purpose: this tool emits one property per line and indents by tabs, so depth is the
-- nesting and no XML parser is needed to prove the round trip.

local function parseXml(text: string)
    local root, stack = nil, {}
    for line in (text .. "\n"):gmatch("([^\n]*)\n") do
        local tabs = #(line:match("^\t*") or "")
        local cls = line:match("<Item class=\"(%w+)\"")
        if cls then
            local node = { class = cls, props = {}, children = {} }
            while #stack > tabs - 1 do
                table.remove(stack)
            end
            if #stack == 0 then
                root = node
            else
                table.insert(stack[#stack].children, node)
            end
            table.insert(stack, node)
        else
            local node = stack[#stack]
            if node then
                local name, value = line:match("<%w+ name=\"([%w%.]+)\">(.-)</%w+>")
                if name and not line:find("<CoordinateFrame", 1, true) then
                    node.props[name] = { text = value }
                else
                    for key, v in line:gmatch("<(%w+)>([-%d%.]+)</%w+>") do
                        node.props[key] = { text = v }
                    end
                end
            end
        end
    end
    return root
end

local function propNumber(node: any, name: string): number?
    local p = node.props[name]
    return p and tonumber(p.text) or nil
end

local function cframeOf(node: any): { number }?
    local out = {}
    for _, key in ipairs({ "X", "Y", "Z", "R00", "R01", "R02", "R10", "R11", "R12", "R20", "R21", "R22" }) do
        local v = propNumber(node, key)
        if v == nil then
            return nil
        end
        table.insert(out, v)
    end
    return out
end

-- ---- the two modes ---------------------------------------------------------------------------------

local function convert(inPath: string, outPath: string?)
    local clip, why = readClip(inPath)
    if not clip then
        print("CLIP_RBXM FAIL " .. inPath .. " — " .. tostring(why))
        return false
    end
    local ok
    ok, why = checkClip(clip)
    if not ok then
        print("CLIP_RBXM FAIL " .. inPath .. " — " .. tostring(why))
        return false
    end
    local out = outPath or (inPath:gsub("%.clip%.json$", ".rbxm"))
    local okW = pcall(fs.writeFile, out, buildXml(clip))
    if not okW then
        print("CLIP_RBXM FAIL " .. inPath .. " — cannot write " .. out)
        return false
    end
    local joints = 0
    for _, s in ipairs(clip.samples) do
        for _ in pairs(s.poses or {}) do
            joints += 1
        end
    end
    print(
        ("CLIP_RBXM PASS %s -> %s family=%s clip=%s frames=%d fps=%d loop=%s keys=%d poses=%d markers=%d"):format(
            inPath:gsub("\\", "/"),
            out:gsub("\\", "/"),
            tostring(clip.family),
            tostring(clip.clip),
            clip.frames,
            clip.fps,
            tostring(clip.loop and "true" or "false"),
            clip.frames + 1,
            joints,
            (function()
                local n = 0
                for _, frames in pairs(clip.markers or {}) do
                    n += #(type(frames) == "table" and frames or { frames })
                end
                return n
            end)()
        )
    )
    return true
end

local function convertAll(dir: string)
    local files = {}
    for _, name in ipairs(fs.readDir(dir)) do
        if name:match("%.clip%.json$") then
            table.insert(files, dir .. "/" .. name)
        end
    end
    table.sort(files)
    local ok = #files > 0
    for _, f in ipairs(files) do
        ok = convert(f) and ok
    end
    print(("CLIP_RBXM_ALL %s: %d file(s) in %s"):format(ok and "PASS" or "FAIL", #files, dir))
    return ok
end

-- ---- selftest: round-trip a known clip, and prove each check can fail ------------------------------

local function selfClip()
    local function yaw(deg: number, tx: number, ty: number, tz: number)
        local h = math.rad(deg) / 2
        return { c = { tx, ty, tz }, r = { 0, math.sin(h), 0, math.cos(h) } }
    end
    return {
        _what = "selftest fixture",
        family = "R4",
        clip = "SelfTest",
        fps = 30,
        frames = 3,
        loop = true,
        bones = { "Root", "Pelvis", "Neck", "Tail_1" },
        parents = { Pelvis = "Root", Neck = "Pelvis", Tail_1 = "Root" },
        markers = { Impact = { 1, 3 }, Shriek = 2 },
        samples = {
            { f = 0, poses = {} },
            { f = 1, poses = { Neck = yaw(24, 0.1, 0.2, 0.3) } },
            { f = 2, poses = { Tail_1 = yaw(0, 0, 0, 0) } },
            { f = 3, poses = { Neck = yaw(-30, 0, 0, 0), Tail_1 = yaw(7, 0, -0.25, 0) } },
        },
    }
end

local function sameList(a: { number }, b: { number }, tol: number): boolean
    if #a ~= #b then
        return false
    end
    for i = 1, #a do
        if math.abs(a[i] - b[i]) > tol then
            return false
        end
    end
    return true
end

local function selfChildren(node: any, class: string)
    local out = {}
    for _, c in ipairs(node.children) do
        if c.class == class then
            table.insert(out, c)
        end
    end
    return out
end

local function selftest(): boolean
    local n = 0
    local function say(ok: boolean, label: string, detail: string?)
        n += 1
        print(("%s SELFTEST %s%s"):format(ok and "PASS" or "FAIL", label, detail and (" — " .. detail) or ""))
        return ok
    end
    local ok = true
    local clip = selfClip()
    ok = say(checkClip(clip), "the fixture clip is accepted") and ok

    local tmp = ".plan/tmp/clip_selftest"
    fs.writeDir(tmp)
    local jsonPath, outPath = tmp .. "/R4_SelfTest.clip.json", tmp .. "/R4_SelfTest.rbxmx"
    local encoded = serde.encode("json", clip :: any)
    fs.writeFile(jsonPath, typeof(encoded) == "buffer" and buffer.tostring(encoded :: any) or tostring(encoded))
    ok = say(convert(jsonPath, outPath), "the fixture clip converts") and ok

    local text: string = fs.readFile(outPath)
    local seq = parseXml(text)
    ok = say(seq ~= nil and seq.class == "KeyframeSequence", "the file parses as one KeyframeSequence") and ok
    ok = say(seq.props["Loop"] and seq.props["Loop"].text == "true", "the loop flag survives") and ok
    ok = say(seq.props["Name"] and seq.props["Name"].text == "SelfTest", "the clip name survives") and ok

    local keys = selfChildren(seq, "Keyframe")
    ok = say(#keys == clip.frames + 1, "one Keyframe per clip frame", ("keys=%d"):format(#keys)) and ok
    local allTimes, allPoses, allNested, allMarkers = true, true, true, {}
    for f, kf in ipairs(keys) do
        local t = propNumber(kf, "Time")
        if t == nil or math.abs(t - (f - 1) / clip.fps) > 1e-6 then
            allTimes = false
        end
        local roots = selfChildren(kf, "Pose")
        if #roots ~= 1 or propNumber(roots[1], "Weight") ~= 0 or roots[1].props["Name"].text ~= "Root" then
            allPoses = false
        end
        local want = clip.samples[f].poses
        local seenPosed = 0
        local function walk(node: any, parentName: string?)
            local name = node.props["Name"].text
            if clip.parents[name] ~= parentName then
                allNested = false
            end
            local w = propNumber(node, "Weight")
            local wantPose = want[name]
            if wantPose then
                seenPosed += 1
                local wantN = cframeNumbers(wantPose.c, wantPose.r)
                local gotN = cframeOf(node)
                if w ~= 1 or not wantN or not gotN or not sameList(gotN, wantN, 1e-6) then
                    allPoses = false
                end
            elseif node.props["X"] ~= nil or (w ~= 0) then
                allPoses = false
            end
            for _, c in ipairs(selfChildren(node, "Pose")) do
                walk(c, name)
            end
        end
        walk(roots[1], nil)
        local wantCount = 0
        for _ in pairs(want) do
            wantCount += 1
        end
        if seenPosed ~= wantCount then
            allPoses = false
        end
        for _, mk in ipairs(selfChildren(kf, "KeyframeMarker")) do
            table.insert(allMarkers, { frame = f - 1, name = mk.props["Name"].text })
        end
    end
    ok = say(allTimes, "every Keyframe.Time is frame/fps") and ok
    ok = say(allPoses, "every posed joint is Weight 1 with the clip's CFrame; pass-through Poses are Weight 0, no CFrame") and ok
    ok = say(allNested, "every Pose sits under its parent bone's Pose (no ancestor skipped, none flat under Root)") and ok
    local frame3 = selfChildren(keys[4], "Pose")[1]
    local nestedTail = selfChildren(frame3, "Pose")
    local depth = 0
    do
        local node = frame3
        while true do
            local kids = selfChildren(node, "Pose")
            local pelvis
            for _, k in ipairs(kids) do
                if k.props["Name"].text == "Pelvis" then
                    pelvis = k
                end
            end
            if not pelvis then
                break
            end
            depth += 1
            node = pelvis
        end
    end
    ok = say(#nestedTail == 2 and depth == 1, "Neck's unposed parent Pelvis is a Weight-0 pass-through under Root",
        ("rootKids=%d pelvisDepth=%d"):format(#nestedTail, depth)) and ok
    local wantMarkers, gotMarkers = {}, {}
    for name, frames in pairs(clip.markers) do
        for _, f in ipairs(type(frames) == "table" and frames or { frames }) do
            wantMarkers[("%d:%s"):format(f, name)] = true
        end
    end
    for _, m in ipairs(allMarkers) do
        gotMarkers[("%d:%s"):format(m.frame, m.name)] = true
    end
    local nWant, nGot, same = 0, 0, true
    for k in pairs(wantMarkers) do
        nWant += 1
        if not gotMarkers[k] then
            same = false
        end
    end
    for k in pairs(gotMarkers) do
        nGot += 1
        if not wantMarkers[k] then
            same = false
        end
    end
    ok = say(
        same and nWant == nGot and nWant == 3,
        "each KeyframeMarker sits on its own Keyframe",
        ("want=%d got=%d"):format(nWant, nGot)
    ) and ok

    -- the quaternion -> basis-vector math, against the engine's own CFrame
    local h = math.rad(45)
    local mine = cframeNumbers({ 0, 0, 0 }, { 0, math.sin(h), 0, math.cos(h) })
    local wantCf = {}
    for _, v in ipairs({ (CFrame.new(0, 0, 0) * CFrame.Angles(0, math.rad(90), 0)):GetComponents() }) do
        table.insert(wantCf, v)
    end
    ok = say(
        mine ~= nil and sameList(mine :: any, wantCf, 1e-6),
        "a 90 deg yaw equals the engine's own CFrame",
        mine and table.concat(mine, ",") or "nil"
    ) and ok
    local bx, by, bz = basisVectors(0.2, -0.4, 0.1, 0.89)
    local unit = math.abs((bx :: any).Magnitude - 1) < 1e-6
        and math.abs((by :: any).Magnitude - 1) < 1e-6
        and math.abs((bz :: any).Magnitude - 1) < 1e-6
    local right = math.abs(bx:Cross(by):Dot(bz) - 1) < 1e-6
    ok = say(unit and right, "the basis vectors are orthonormal and right-handed") and ok

    -- refusals (each is a value the writer would otherwise have to invent)
    local function without(f: (any) -> ())
        local c = selfClip()
        f(c)
        return not checkClip(c)
    end
    ok = say(
        without(function(c)
            c.markers = { Late = 9 }
        end),
        "selftest NEGATIVE a marker outside the clip is refused"
    ) and ok
    ok = say(
        without(function(c)
            c.samples[2].poses = { NotABone = { c = { 0, 0, 0 }, r = { 0, 0, 0, 1 } } }
        end),
        "selftest NEGATIVE a pose for a bone the family does not have is refused"
    ) and ok
    ok = say(
        without(function(c)
            table.remove(c.samples, 3)
            c.frames = 3
        end),
        "selftest NEGATIVE a clip with a missing frame is refused"
    ) and ok

    ok = say(
        without(function(c)
            c.parents = nil
        end),
        "selftest NEGATIVE a clip without a parents map is refused"
    ) and ok
    ok = say(
        without(function(c)
            c.parents.Tail_1 = "Ghost"
        end),
        "selftest NEGATIVE a parents map whose chain does not reach the root is refused"
    ) and ok

    -- the round-trip check must be able to fail: one tampered matrix element breaks it
    local function neckOf(sequence: any)
        local pelvis = selfChildren(selfChildren(selfChildren(sequence, "Keyframe")[2], "Pose")[1], "Pose")[1]
        return selfChildren(pelvis, "Pose")[1]
    end
    local before = cframeOf(neckOf(seq))
    local bad = text:gsub("(<R00>)([-%d%.]+)", "%1" .. "9.5", 1)
    local moved = cframeOf(neckOf(parseXml(bad)))
    ok = say(
        before ~= nil and moved ~= nil and not sameList(before, moved, 1e-6),
        "selftest NEGATIVE a tampered Pose matrix breaks the round-trip check",
        ("tampered=%d"):format(#bad)
    ) and ok
    local poseCount = select(2, text:gsub("<R00>", "<R00>"))
    ok = say(poseCount == 4, "every moved joint writes exactly one CoordinateFrame", ("R00=%d"):format(poseCount))
        and ok

    print(("CLIP_TO_RBXMX SELFTEST %s (%d checks, %s)"):format(ok and "PASS" or "FAIL", n, tmp))
    return ok
end

local function main()
    -- Lune puts the `--` separator itself into process.args, so drop it before reading the flags.
    local a = {}
    for _, v in ipairs(process.args) do
        if v ~= "--" then
            table.insert(a, v)
        end
    end
    if #a == 0 or a[1] == "--selftest" then
        process.exit(selftest() and 0 or 1)
    end
    local function flag(name: string)
        for i, v in ipairs(a) do
            if v == name then
                return a[i + 1]
            end
        end
        return nil
    end
    if a[1] == "--all" then
        process.exit(convertAll(flag("--dir") or "assets/exports/rigs") and 0 or 1)
    end
    if a[1] == "--file" then
        local f = flag("--file")
        process.exit(f and convert(f, flag("--out")) and 0 or 1)
    end
    print("usage: --file <clip.clip.json> [--out <out.rbxm>] | --all [--dir <dir>] | --selftest")
    process.exit(2)
end

main()
