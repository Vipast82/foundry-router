--# selene: allow(undefined_variable) -- CFG is prepended by the caller (one line, see below)
--[[
studio_asset_check.luau — the Studio half of the one-asset loop (docs/ASSET_PIPELINE.md §7.5), one Roblox_Studio MCP
`execute_luau` call (datamodel Edit) per step. Every fix it applies was hit on a real asset.

HOW TO CALL: send ONE line `local CFG = { ... }` followed by this whole file as the `code` argument.

  CFG.mode = "prep"     load CFG.assetId (an Open Cloud Model upload of the export_fbx.py FBX) into workspace.__AssetCheck,
                        apply the import fixes + the visual-part flags, place it at CFG.at with an R15 dummy beside it,
                        wait for its textures, print the measured checks S1-S6 and `ASSET_CHECK <id> PASS|FAIL`.
  CFG.mode = "camera"   point the editor camera for an evidence capture; CFG.angle = front | side | back | q34 | face30.
                        Then run: tools\capture-window.ps1 -Process RobloxStudio -Evidence -Out docs\evidence\<SPRINT>\<file>.png
  CFG.mode = "face"     set the Face decal to CFG.faceImage and wait until the image has loaded (S7).
  CFG.mode = "cleanup"  destroy workspace.__AssetCheck. ALWAYS run it last: the place may be a Team Create session, where
                        anything left in Workspace is shared and saved.

CFG fields
  id         bible id, e.g. "PRP-CRATE" (written as the BibleId attribute)
  assetId    the Model asset id from roblox_cloud.py upload (type model)
  name       the Model name inside the asset = the FBX file stem, e.g. "PRP-CRATE"
  primary    MeshPart that becomes PrimaryPart (default "Body")
  piecePivot true = several meshes, each with its origin at its own base (mesh_report.py --piece-pivot): S4 only prints
  faceImage  the IMAGE id (not the Decal id) for the Face part, e.g. "rbxassetid://1234567890"; nil = no face
  target     {x = width, y = height, z = length} in studs, Roblox axes (Blender X, Z, Y); tol = 0.10 default
  heroRatio  {lo, hi} for model height / R15 height (e.g. 0.7x: {0.63, 0.77}); nil = print only
  front      {height = <studs above the base of the front-most point>, tol = 0.15}; proves the asset faces Front (-Z).
             nil = print only (fill it from the build spec, e.g. the height of the front-most point = 1.56)
  at         Vector3 base-centre position (default 0, 0, -150: clear of the game's map)
  distance   camera distance for front/side/back/q34 (default 2.5 x the model diagonal, min 14)

Fixes applied in prep (why — see ASSET_PIPELINE §7.6):
  * the importer leaves a 90 deg X rotation in every MeshPart.PivotOffset -> reset to position only;
  * MeshPart.CollisionFidelity cannot be written directly -> AssetService:CreateMeshPartAsync(..., {CollisionFidelity = Box})
    + ApplyMesh, then TextureID restored (ApplyMesh clears it);
  * freshly uploaded textures/images answer "Asset content representation is being generated" for a minute -> preload with
    retries before any capture.
]]
assert(type(CFG) == "table" and CFG.mode, "prepend one line: local CFG = { mode = \"prep\", ... }")
local IS = game:GetService("InsertService")
local AS = game:GetService("AssetService")
local CP = game:GetService("ContentProvider")
local Players = game:GetService("Players")
local FOLDER = "__AssetCheck"
local out, fails = {}, 0

local function say(ok, tag, text)
    if ok == nil then
        table.insert(out, ("INFO %s %s"):format(tag, text))
        return
    end
    if not ok then
        fails += 1
    end
    table.insert(out, ("%s %s %s"):format(ok and "PASS" or "FAIL", tag, text))
end
local function f3(v)
    return ("%.3f, %.3f, %.3f"):format(v.X, v.Y, v.Z)
end
local function model()
    local r = workspace:FindFirstChild(FOLDER)
    return r and r:FindFirstChild(CFG.name)
end

-- preload content ids until every one reports Success (or the timeout); returns {id = statusName}
local function waitContent(ids, timeout)
    local status, deadline = {}, os.clock() + (timeout or 90)
    while true do
        local pending = {}
        for _, id in ipairs(ids) do
            if status[id] ~= "Success" then
                table.insert(pending, id)
            end
        end
        if #pending == 0 or os.clock() > deadline then
            break
        end
        CP:PreloadAsync(pending, function(contentId, st)
            status[contentId] = st.Name
        end)
        local allOk = true
        for _, id in ipairs(pending) do
            allOk = allOk and status[id] == "Success"
        end
        if not allOk then
            task.wait(4)
        end
    end
    return status
end

if CFG.mode == "prep" then
    local old = workspace:FindFirstChild(FOLDER)
    if old then
        old:Destroy()
    end
    local folder = Instance.new("Folder")
    folder.Name = FOLDER
    folder.Parent = workspace
    local loaded = IS:LoadAsset(CFG.assetId)
    local m = loaded:FindFirstChild(CFG.name) or loaded
    m.Name = CFG.name
    m.Parent = folder
    if loaded ~= m then
        loaded:Destroy()
    end
    local parts, names = {}, {}
    for _, p in ipairs(m:GetDescendants()) do
        if p:IsA("MeshPart") then
            table.insert(parts, p)
            table.insert(names, p.Name)
        end
    end
    say(
        #parts > 0,
        "S1",
        ("%d MeshPart(s): %s (tri counts are the Blender mesh_report.py numbers)"):format(
            #parts,
            table.concat(names, ", ")
        )
    )

    -- S4b the tilt as imported (INFO: the importer always leaves one, and the loop below drops it)
    local tilted = 0
    for _, p in ipairs(parts) do
        local x, y, z = p.PivotOffset:ToOrientation()
        if math.abs(x) > 1e-3 or math.abs(y) > 1e-3 or math.abs(z) > 1e-3 then
            tilted += 1
        end
    end
    say(nil, "S4b", ("%d of %d PivotOffset(s) tilted as imported; prep drops the rotation"):format(tilted, #parts))

    -- flags + Box collision (CreateMeshPartAsync + ApplyMesh), then the pivot rotation fix
    for _, p in ipairs(parts) do
        p.Anchored = true -- edit-time only; VisualFactory.attach unanchors
        p.CanCollide, p.CanTouch, p.CanQuery, p.Massless = false, false, false, true
        p.CastShadow = p.Size.Magnitude >= 4
        local tex, size, cf = p.TextureID, p.Size, p.CFrame
        local ok, err = pcall(function()
            local src = AS:CreateMeshPartAsync(Content.fromUri(p.MeshId), {
                CollisionFidelity = Enum.CollisionFidelity.Box,
                RenderFidelity = Enum.RenderFidelity.Automatic,
            })
            p:ApplyMesh(src)
            src:Destroy()
        end)
        p.Size, p.CFrame, p.TextureID = size, cf, tex
        p.PivotOffset = CFrame.new(p.PivotOffset.Position)
        say(
            ok and p.CollisionFidelity == Enum.CollisionFidelity.Box and p.TextureID == tex,
            "COLL",
            ("%s CollisionFidelity=%s TextureID kept=%s%s"):format(
                p.Name,
                p.CollisionFidelity.Name,
                tostring(p.TextureID == tex),
                ok and "" or (" err=" .. tostring(err))
            )
        )
    end

    local primary = m:FindFirstChild(CFG.primary or "Body", true) or parts[1]
    m.PrimaryPart = primary
    local face = m:FindFirstChild("Face", true)
    if face and CFG.faceImage then
        face.Transparency = 1
        local d = face:FindFirstChildWhichIsA("Decal") or Instance.new("Decal")
        d.Face, d.Texture, d.Parent = Enum.NormalId.Front, CFG.faceImage, face
    end
    for _, p in ipairs(parts) do -- VisualFactory welds ONLY root -> PrimaryPart; the rest joins here
        if p ~= primary then
            local w = p:FindFirstChild("JoinBody") or Instance.new("WeldConstraint")
            w.Name, w.Part0, w.Part1, w.Parent = "JoinBody", primary, p, p
        end
    end
    local cf, size = m:GetBoundingBox()
    -- S4 pivot = base centre, measured on the imported position (register_model.luau keeps it) before
    -- the next line puts it right for this check only; same 5 % as mesh_report.py
    local base = cf * CFrame.new(0, -size.Y / 2, 0)
    local off = ((primary.CFrame * primary.PivotOffset).Position - base.Position).Magnitude
    local slack = math.max(0.05, 0.05 * math.max(size.X, size.Y, size.Z))
    local ok = nil
    if not CFG.piecePivot then
        ok = off <= slack
    end
    say(ok, "S4", ("imported pivot %.3f studs from the base centre (max %.3f)"):format(off, slack))
    primary.PivotOffset = primary.CFrame:ToObjectSpace(base)
    m:SetAttribute("BibleId", CFG.id)
    local at = CFG.at or Vector3.new(0, 0, -150)
    m:PivotTo(CFrame.new(at))

    -- S3 size
    local lo, hi
    for _, p in ipairs(parts) do
        local h = p.Size / 2
        for sx = -1, 1, 2 do
            for sy = -1, 1, 2 do
                for sz = -1, 1, 2 do
                    local c = p.CFrame:PointToWorldSpace(Vector3.new(h.X * sx, h.Y * sy, h.Z * sz))
                    lo = lo and lo:Min(c) or c
                    hi = hi and hi:Max(c) or c
                end
            end
        end
    end
    local ext, tol, t = hi - lo, CFG.tol or 0.10, CFG.target
    if t then
        local ex, ey, ez = math.abs(ext.X - t.x) / t.x, math.abs(ext.Y - t.y) / t.y, math.abs(ext.Z - t.z) / t.z
        say(
            ex <= tol and ey <= tol and ez <= tol,
            "S3",
            ("extents %s vs target %.2f, %.2f, %.2f (X, Y up, Z) — off %.1f%%, %.1f%%, %.1f%% (tol %d%%)"):format(
                f3(ext),
                t.x,
                t.y,
                t.z,
                ex * 100,
                ey * 100,
                ez * 100,
                tol * 100
            )
        )
    else
        say(nil, "S3", "extents " .. f3(ext))
    end
    local bcf, bsz = m:GetBoundingBox()
    local bottom = bcf.Position.Y - bsz.Y / 2
    -- S5 facing: the front-most vertex of the primary mesh (Roblox Front = -Z)
    local okEm, em = pcall(function()
        return AS:CreateEditableMeshAsync(Content.fromUri(primary.MeshId))
    end)
    if okEm then
        local lo, hi
        for _, v in ipairs(em:GetVertices()) do
            local p = em:GetPosition(v)
            if not lo or p.Z < lo.Z then
                lo = p
            end
            if not hi or p.Z > hi.Z then
                hi = p
            end
        end
        em:Destroy()
        local hFront = primary.Position.Y + lo.Y - bottom
        local hBack = primary.Position.Y + hi.Y - bottom
        local line = ("front-most vertex (-Z) %.3f studs above the base, rear-most (+Z) %.3f; LookVector %s"):format(
            hFront,
            hBack,
            f3(primary.CFrame.LookVector)
        )
        if CFG.front then
            say(
                math.abs(hFront - CFG.front.height) <= (CFG.front.tol or 0.15),
                "S5",
                line .. (" (want front %.2f)"):format(CFG.front.height)
            )
        else
            say(nil, "S5", line)
        end
    else
        say(false, "S5", "EditableMesh failed: " .. tostring(em))
    end
    if face then
        local z = primary.CFrame:PointToObjectSpace(face.Position).Z
        say(z < 0, "S5", ("Face part sits at body-space z %.3f (front is negative)"):format(z))
    end
    -- S2 R15 dummy beside it
    local okD, dummy = pcall(function()
        return Players:CreateHumanoidModelFromDescription(Instance.new("HumanoidDescription"), Enum.HumanoidRigType.R15)
    end)
    if okD then
        dummy.Name = "R15_Dummy"
        for _, p in ipairs(dummy:GetDescendants()) do
            if p:IsA("BasePart") then
                p.Anchored = true
                if p.Name ~= "HumanoidRootPart" then
                    p.Color = Color3.fromRGB(163, 162, 165)
                end
            end
        end
        local bc = dummy:FindFirstChildOfClass("BodyColors")
        if bc then
            bc:Destroy()
        end
        dummy.Parent = folder
        dummy:PivotTo(CFrame.new(at + Vector3.new(ext.X / 2 + 3, 0, 0)))
        local dcf, dsz = dummy:GetBoundingBox()
        dummy:PivotTo(dummy:GetPivot() * CFrame.new(0, at.Y - (dcf.Position.Y - dsz.Y / 2), 0))
        local ratio = ext.Y / dummy:GetExtentsSize().Y
        local line = ("height %.4f / R15 %.4f = %.4f"):format(ext.Y, dummy:GetExtentsSize().Y, ratio)
        if CFG.heroRatio then
            say(
                ratio >= CFG.heroRatio[1] and ratio <= CFG.heroRatio[2],
                "S2",
                line .. (" (window %.2f-%.2f)"):format(CFG.heroRatio[1], CFG.heroRatio[2])
            )
        else
            say(nil, "S2", line)
        end
    else
        say(false, "S2", "R15 dummy failed: " .. tostring(dummy))
    end
    -- S6 textures loaded (one atlas expected)
    local ids, seen, bare = {}, {}, {}
    for _, p in ipairs(parts) do
        if p.TextureID == "" and not (p == face and CFG.faceImage) then
            table.insert(bare, p.Name)
        elseif p.TextureID ~= "" and not seen[p.TextureID] then
            seen[p.TextureID] = true
            table.insert(ids, p.TextureID)
        end
    end
    if face and CFG.faceImage and not seen[CFG.faceImage] then
        table.insert(ids, CFG.faceImage)
    end
    local st = waitContent(ids, 120)
    local bad = {}
    for _, id in ipairs(ids) do
        if st[id] ~= "Success" then
            table.insert(bad, id .. "=" .. tostring(st[id]))
        end
    end
    say(
        #ids > 0 and #bad == 0 and #bare == 0,
        "S6",
        ("%d texture/image id(s) loaded%s; MeshParts without TextureID: %s"):format(
            #ids,
            #bad > 0 and (" — NOT loaded: " .. table.concat(bad, ", ")) or "",
            #bare > 0 and table.concat(bare, ", ") or "none"
        )
    )
    table.insert(out, ("ASSET_CHECK %s %s (%d fail(s))"):format(CFG.id or "?", fails == 0 and "PASS" or "FAIL", fails))
elseif CFG.mode == "camera" then
    local m = assert(model(), "run prep first")
    local cf, size = m:GetBoundingBox()
    local c = cf.Position + Vector3.new(1.5, 0, 0) -- between the asset and the dummy on its +X side
    local dirs = {
        front = Vector3.new(0.1, 0.25, -1),
        side = Vector3.new(-1, 0.25, 0),
        back = Vector3.new(0.1, 0.25, 1),
        q34 = Vector3.new(-0.7, 0.45, -1),
        face30 = Vector3.new(-0.26, 0.24, -0.93),
    }
    local dir = assert(dirs[CFG.angle], "angle = front | side | back | q34 | face30")
    local d = CFG.angle == "face30" and 30 or (CFG.distance or math.max(14, size.Magnitude * 2.5))
    local pos = c + dir.Unit * d
    workspace.CurrentCamera.CFrame = CFrame.lookAt(pos, c)
    say(nil, "CAMERA", ("%s at %s, %.1f studs from %s"):format(CFG.angle, f3(pos), d, f3(c)))
elseif CFG.mode == "face" then
    local m = assert(model(), "run prep first")
    local face = assert(m:FindFirstChild("Face"), "no Face part")
    local d = assert(face:FindFirstChildWhichIsA("Decal"), "no Decal on Face (prep with faceImage first)")
    d.Texture = CFG.faceImage
    local st = waitContent({ CFG.faceImage }, 120)
    say(
        st[CFG.faceImage] == "Success",
        "S7",
        ("Face decal %s load status %s"):format(CFG.faceImage, tostring(st[CFG.faceImage]))
    )
elseif CFG.mode == "cleanup" then
    local r = workspace:FindFirstChild(FOLDER)
    if r then
        r:Destroy()
    end
    say(workspace:FindFirstChild(FOLDER) == nil, "CLEANUP", "workspace." .. FOLDER .. " removed")
else
    error("unknown mode " .. tostring(CFG.mode))
end
return table.concat(out, "\n")
