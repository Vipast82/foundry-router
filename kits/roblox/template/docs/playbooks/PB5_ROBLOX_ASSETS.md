# PB5 — Putting assets into the game (Roblox integration patterns)

Principle: **gameplay never depends on art.** Hitboxes, pathing and timing stay exactly as they are; art is a *view* attached on top (ARCHITECTURE §6). Every lookup goes through one asset id table (`src/shared/Config/AssetIds.lua`) by asset id, and a missing id falls back to a placeholder — so integration can land before the art, and art can land without code changes.

## 1. `src/shared/Config/AssetIds.lua` — see `templates/AssetIds_template.lua`
Keys are the game's asset ids. Values: `model` (name under `ReplicatedStorage.Assets`), `image`, `sound`, `anims` (clip → `rbxassetid`), `faces`, sprite `Sheets`/`Rects`. `0`/`nil` ⇒ placeholder.
<!-- kit:assets:begin -->
With the asset pipeline on, `AssetIds.lua` is **generated** by `tools/assets/gen_assetids.py` from the asset records — never hand-edit it; `gen_assetids.py --check` fails on drift (`docs/ASSET_PIPELINE.md`).
<!-- kit:assets:end -->

## 2. Attaching a visual to a hitbox model
```lua
--!nonstrict
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local AssetIds = require(ReplicatedStorage.Shared.Config.AssetIds)
local Visuals = {}

-- Returns a clone of the asset id's model, or nil (the caller keeps its placeholder).
function Visuals.clone(assetId)
    local entry = AssetIds.Models[assetId]
    local folder = ReplicatedStorage:FindFirstChild("Assets")
    if not entry or not folder then return nil end
    local src = folder:FindFirstChild(entry.model, true)
    return src and src:Clone() or nil
end

-- Attach a visual on top of an existing hitbox model without changing physics.
function Visuals.attach(hitboxModel, assetId)
    local visual = Visuals.clone(assetId)
    if not visual then return nil end
    local root = hitboxModel.PrimaryPart
    visual:PivotTo(root.CFrame * (AssetIds.Models[assetId].offset or CFrame.identity))
    for _, d in ipairs(visual:GetDescendants()) do
        if d:IsA("BasePart") then
            d.Anchored = false; d.CanCollide = false; d.CanTouch = false; d.CanQuery = false
            d.Massless = true
            if d.Size.Magnitude < 4 then d.CastShadow = false end
        end
    end
    local weld = Instance.new("WeldConstraint")
    weld.Part0 = root; weld.Part1 = visual.PrimaryPart; weld.Parent = visual.PrimaryPart
    visual.Name = "Visual"; visual.Parent = hitboxModel
    root.Transparency = 1                                  -- hide the placeholder block, keep its collision
    return visual
end
return Visuals
```
- **Pooling:** attach once when the pool creates the model, never per spawn. On release, only reset face and animation state.
- **Skinned visuals that move inside a Model without a Humanoid:** Roblox recommends a Humanoid on that model for one unified render cluster — profile before and after.

## 3. Animations — client-side, driven by the existing remotes
Clients own visuals. The client controller that already receives an entity's spawn, state and death remotes plays the matching clip.
```lua
local trackCache = setmetatable({}, { __mode = "k" })          -- [Animator] = { clip = AnimationTrack }
local function play(model, clip, speed)
    local visual = model:FindFirstChild("Visual"); if not visual then return end
    local animator = visual:FindFirstChildWhichIsA("Animator", true); if not animator then return end
    local ids = AssetIds.Anims[model:GetAttribute("AssetId")]; if not ids or not ids[clip] then return end
    local cache = trackCache[animator] or {}; trackCache[animator] = cache
    local t = cache[clip]
    if not t then
        local a = Instance.new("Animation"); a.AnimationId = ids[clip]
        t = animator:LoadAnimation(a); cache[clip] = t
    end
    t:Play(0.1, 1, speed or 1)
end
-- A wind-up remote (id, kind, duration): play(model, "Telegraph", clipLength / duration) so the clip matches the server timing exactly.
```
The server sets `model:SetAttribute("AssetId", "<id>")` once (attributes are the allowed display mirror).

## 4. Face swaps
Face = a small `Part` named `Face` with a `Decal`. `AssetIds.Faces[assetId] = { calm = "rbxassetid://…", angry = "rbxassetid://…" }`. Swap on the state change remote; reset on pool release.
- An uploaded **Decal** id renders nothing in an ImageLabel or SurfaceGui. Read the **Image** id once in Studio (`InsertService:LoadAsset(<decalId>)` → `Decal.Texture`) and record that.

## 5. Prompts on stations and NPCs — client ProximityPrompts on server-placed anchors
Each anchor is an `Attachment` tagged `"Station"` with an attribute `StationId`.
```lua
local CollectionService = game:GetService("CollectionService")
local OPENERS = {   -- StationId -> function that opens the existing panel (one entry point per UI)
    Shop = function(c) c.ShopUi:Open() end,
}
local function attach(anchor, controllers)
    local id = anchor:GetAttribute("StationId")
    local p = Instance.new("ProximityPrompt")
    p.ActionText = Strings.Stations[id] or id; p.ObjectText = ""
    p.MaxActivationDistance = 10; p.RequiresLineOfSight = false; p.HoldDuration = 0
    p.Enabled = OPENERS[id] ~= nil                        -- "coming soon" stations stay visible but disabled
    p.Triggered:Connect(function() if OPENERS[id] then OPENERS[id](controllers) end end)
    p.Parent = anchor
end
for _, a in ipairs(CollectionService:GetTagged("Station")) do attach(a, self.Controllers) end
CollectionService:GetInstanceAddedSignal("Station"):Connect(function(a) attach(a, self.Controllers) end) -- streaming
```
Prompts are a client convenience only; every purchase still goes through the server-validated remotes.

## 6. Invite friends
```lua
local SocialService = game:GetService("SocialService")
local player = game:GetService("Players").LocalPlayer
local function tryInvite()
    local ok, canSend = pcall(SocialService.CanSendGameInviteAsync, SocialService, player)
    if ok and canSend then SocialService:PromptGameInvite(player) end   -- Roblox's own UI; free
end
```
Verify signatures with the docs (§4) before shipping.

## 7. Icons from sprite sheets
Keep one `ImageLabel` per slot and only change `ImageRectOffset` / `ImageRectSize` — no new image requests.

## 8. VFX
- One VFX controller keyed by asset id; effects are pooled `Attachment`s with `ParticleEmitter`s that use `:Emit(n)` (burst) rather than toggling `Enabled` — property changes on emitters are expensive.
- Particle textures ≤ 256²; `LightEmission` for glows; short `Lifetime`; a low quality setting halves `Rate` / `Emit` counts.
- A wind-up decal: shape + colour, its fill animated over exactly the server `duration`.
- Global off-switch test: disable all VFX and prove the same match log.

## 9. Sounds
- `SoundGroup`s under `SoundService`: `Music`, `SFX`, `Voice`, `Ambience` — settings sliders set their `Volume`.
- A config table: event → asset id → `{ volume, pitchMin, pitchMax, rolloffMax }`; pitch variance on repeats.
- Pool `Sound` instances per id (no `Instance.new` per play); 3D sounds parented to an `Attachment` at the source; UI sounds 2D under `SoundService`.
- Music: one `Sound` per track, `Looped = true`, cross-fade with `TweenService` on state change.
- Audio from the Creator Store only if it is authored by Roblox itself (AGENT_RULES §27).

## 10. LOD, streaming and memory
- World models: `Model.LevelOfDetail` where available; meshes `RenderFidelity = Automatic`.
- Each large building or room is its own Model so StreamingEnabled can drop far parts.
- Never import the same mesh twice (duplicate asset ids break instancing).
