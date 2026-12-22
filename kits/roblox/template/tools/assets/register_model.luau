--# selene: allow(undefined_variable) -- CFG is prepended by the caller (one line, see below)
--[[
register_model.luau — turn one uploaded Open Cloud Model asset (or a few, for a kit) into ONE bible-id Model
that `export_rbxm` saves as assets/roblox/<Category>/<ID>.rbxm. Run it in the Roblox_Studio MCP `execute_luau`
(datamodel Edit) under studio.lock, one call per bible id.

HOW TO CALL: send ONE line `local CFG = { ... }` followed by this whole file as the `code` argument.

  CFG.mode = "register"  insert by asset id, normalise, name per bible id, leave it selected for export.
  CFG.mode = "cleanup"   destroy workspace.__RegisterModel (ALWAYS run last: Team Create shares anything left in Workspace).

CFG fields (register)
  id         bible id = the Model name = the .rbxm stem, e.g. "TWR-CANNON_T2"
  assetId    the Model asset id of the upload (single-asset ids)
  pieces     { { name = "Piece1", assetId = 1234567890 }, ... } for a kit: one child Model per piece, named `name`
  piecePivot true = one upload with several meshes, each with its origin at its own base (mesh_report.py --piece-pivot)
  keep       true = do not wipe workspace.__RegisterModel first (batch several ids, then export each one by one)
  faceDecal  a Decal asset id; its Image twin is resolved with LoadAsset -> Decal.Texture (used when faceImage is nil)
  faceImage  the IMAGE id (not the Decal id) for the Part named `Face`, e.g. "rbxassetid://1234567890"; nil = no face
  primary    name of the MeshPart that becomes PrimaryPart (default: "Body", else the largest MeshPart)

Normalisation (why — docs/ASSET_PIPELINE.md §7.6, README in assets/roblox):
  * MeshPart.CollisionFidelity = Box and RenderFidelity = Automatic: neither is writable directly, so each MeshPart is rebuilt
    with AssetService:CreateMeshPartAsync(..., {CollisionFidelity, RenderFidelity}) + ApplyMesh (TextureID, Size, CFrame restored);
  * a PrimaryPart is set, and every MeshPart without a joint is welded to it (VisualFactory welds ONLY root -> PrimaryPart);
  * the `Face` part (if any) gets one Front Decal carrying the Image id (a Decal asset id renders nothing);
  * the BibleId attribute is written on the root.
It prints measured lines (`PASS|FAIL REG <tag> ...`) and a last `REGISTER <id> PASS|FAIL`.
]]
assert(type(CFG) == "table" and CFG.mode, 'prepend one line: local CFG = { mode = "register", ... }')
local IS = game:GetService("InsertService")
local AS = game:GetService("AssetService")
local Selection = game:GetService("Selection")
local FOLDER = "__RegisterModel"
local out, fails = {}, 0

local function say(ok, tag, text)
    if ok == nil then
        table.insert(out, ("INFO REG %s %s"):format(tag, text))
        return
    end
    if not ok then
        fails += 1
    end
    table.insert(out, ("%s REG %s %s"):format(ok and "PASS" or "FAIL", tag, text))
end

local function meshParts(root)
    local list = {}
    for _, p in ipairs(root:GetDescendants()) do
        if p:IsA("MeshPart") then
            table.insert(list, p)
        end
    end
    return list
end

-- LoadAsset returns a container Model; the upload's content is its one Model child, else the container's children.
local function load(assetId, name)
    local container = IS:LoadAsset(assetId)
    local kids = container:GetChildren()
    local m
    if #kids == 1 and kids[1]:IsA("Model") then
        m = kids[1]
        m.Parent = nil
        container:Destroy()
    else
        m = container
    end
    m.Name = name
    return m
end

if CFG.mode == "cleanup" then
    local old = workspace:FindFirstChild(FOLDER)
    if old then
        old:Destroy()
    end
    Selection:Set({})
    return "cleaned " .. FOLDER
end

assert(CFG.mode == "register", "unknown mode " .. tostring(CFG.mode))
local folder = workspace:FindFirstChild(FOLDER)
if folder and not CFG.keep then
    folder:Destroy()
    folder = nil
end
if not folder then
    folder = Instance.new("Folder")
    folder.Name = FOLDER
    folder.Parent = workspace
end
if folder:FindFirstChild(CFG.id) then
    folder[CFG.id]:Destroy()
end

local root
if CFG.pieces then
    root = Instance.new("Model")
    root.Name = CFG.id
    for _, piece in ipairs(CFG.pieces) do
        local child = load(piece.assetId, piece.name)
        child.Parent = root
    end
    local names = {}
    for _, c in ipairs(root:GetChildren()) do
        table.insert(names, c.Name)
    end
    say(#names == #CFG.pieces, "PIECES", ("%d piece(s): %s"):format(#names, table.concat(names, ", ")))
else
    root = load(CFG.assetId, CFG.id)
end
root.Parent = folder

local parts = meshParts(root)
say(#parts > 0, "MESH", ("%d MeshPart(s), %d descendants"):format(#parts, #root:GetDescendants()))

for _, p in ipairs(parts) do
    local tex, size, cf, pivot = p.TextureID, p.Size, p.CFrame, p.PivotOffset
    local ok, err = pcall(function()
        local src = AS:CreateMeshPartAsync(Content.fromUri(p.MeshId), {
            CollisionFidelity = Enum.CollisionFidelity.Box,
            RenderFidelity = Enum.RenderFidelity.Automatic,
        })
        p:ApplyMesh(src)
        src:Destroy()
    end)
    -- The importer leaves a 90 deg X rotation in PivotOffset; keep the position, drop the rotation
    p.Size, p.CFrame, p.TextureID, p.PivotOffset = size, cf, tex, CFrame.new(pivot.Position)
    if not ok or p.CollisionFidelity ~= Enum.CollisionFidelity.Box then
        say(false, "COLL", ("%s CollisionFidelity=%s err=%s"):format(p.Name, p.CollisionFidelity.Name, tostring(err)))
    end
end
local boxed = 0
for _, p in ipairs(parts) do
    if p.CollisionFidelity == Enum.CollisionFidelity.Box and p.RenderFidelity == Enum.RenderFidelity.Automatic then
        boxed += 1
    end
end
say(boxed == #parts, "COLL", ("%d/%d MeshParts Box + RenderFidelity Automatic"):format(boxed, #parts))

local primary = CFG.primary and root:FindFirstChild(CFG.primary, true) or root:FindFirstChild("Body", true)
if not (primary and primary:IsA("BasePart")) then
    primary = nil
    local best = -1
    for _, p in ipairs(parts) do
        local vol = p.Size.X * p.Size.Y * p.Size.Z
        if vol > best then
            best, primary = vol, p
        end
    end
end
if primary then
    root.PrimaryPart = primary
end
say(root.PrimaryPart ~= nil, "PRIMARY", root.PrimaryPart and root.PrimaryPart:GetFullName() or "none")

local welded = 0
for _, p in ipairs(parts) do
    if p ~= primary and primary then
        local joined = false
        for _, d in ipairs(p:GetChildren()) do
            if d:IsA("WeldConstraint") or d:IsA("Weld") or d:IsA("Motor6D") then
                joined = true
            end
        end
        for _, j in ipairs(p:GetJoints()) do
            joined = true
        end
        if not joined then
            local w = Instance.new("WeldConstraint")
            w.Name, w.Part0, w.Part1, w.Parent = "JoinBody", primary, p, p
            welded += 1
        end
    end
end
say(nil, "WELD", ("%d part(s) welded to the PrimaryPart"):format(welded))

-- the pivot the game places the model by: the base centre, within the 5 % of mesh_report.py (a kit's
-- pieces, and an upload that mesh_report.py read with --piece-pivot, each carry their own: only printed)
if primary then
    local cf, size = root:GetBoundingBox()
    local off = (root:GetPivot().Position - (cf * CFrame.new(0, -size.Y / 2, 0)).Position).Magnitude
    local slack = math.max(0.05, 0.05 * math.max(size.X, size.Y, size.Z))
    local ok = nil
    if not (CFG.pieces or CFG.piecePivot) then
        ok = off <= slack
    end
    say(ok, "PIVOT", ("%.3f studs from the base centre (max %.3f)"):format(off, slack))
end

local face = root:FindFirstChild("Face", true)
if CFG.faceDecal and not CFG.faceImage then
    local ok, holder = pcall(function()
        return IS:LoadAsset(CFG.faceDecal)
    end)
    local dec = ok and holder:FindFirstChildWhichIsA("Decal", true)
    if dec then
        CFG.faceImage = dec.Texture
    end
    if ok then
        holder:Destroy()
    end
    say(CFG.faceImage ~= nil, "FACEIMG", ("decal %s -> %s"):format(tostring(CFG.faceDecal), tostring(CFG.faceImage)))
end
if CFG.faceImage then
    if face and face:IsA("BasePart") then
        face.Transparency = 1
        local d = face:FindFirstChildWhichIsA("Decal") or Instance.new("Decal")
        d.Face, d.Texture, d.Parent = Enum.NormalId.Front, CFG.faceImage, face
        say(d.Texture == CFG.faceImage, "FACE", ("Face decal Front = %s"):format(d.Texture))
    else
        say(false, "FACE", "faceImage given but the model has no `Face` part")
    end
else
    say(nil, "FACE", face and "model has a Face part but no faceImage was given" or "no face")
end

root:SetAttribute("BibleId", CFG.id)
local ext = root:GetExtentsSize()
say(nil, "SIZE", ("extents %.2f x %.2f x %.2f studs"):format(ext.X, ext.Y, ext.Z))
Selection:Set({ root })
table.insert(out, ("REGISTER %s %s path=Workspace.%s.%s"):format(CFG.id, fails == 0 and "PASS" or "FAIL", FOLDER, root.Name))
return table.concat(out, "\n")
