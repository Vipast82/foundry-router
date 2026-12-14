--!strict
-- AssetIds.lua — asset id -> Roblox asset references (TEMPLATE; the first asset sprint copies this to
-- src/shared/Config/AssetIds.lua). Pure data (ARCHITECTURE §5). Keys are the game's asset ids exactly.
-- 0 / nil = not uploaded yet -> callers keep placeholders.
-- With the asset pipeline on, the real file is generated (docs/ASSET_PIPELINE.md); never hand-edit it.
local AssetIds = {
    -- 3D models: `model` = name of the model under ReplicatedStorage.Assets
    Models = {
        ["EX-CRATE"] = { model = "EX-CRATE", offset = CFrame.new(0, -1.5, 0) }, -- offset: visual vs hitbox root
    },
    -- Animation ids per asset id (clip names = the rig family's clip names)
    Anims = {
        ["EX-CRATE"] = { Idle = 0 },
    },
    -- Face decals (Image ids, not Decal ids)
    Faces = {
        ["EX-CRATE"] = { calm = 0, angry = 0 },
    },
    -- Single images (badges, logo, panels)
    Images = {
        ["EX-LOGO"] = 0,
    },
    -- Sprite sheets + rects: { x, y, w, h }
    Sheets = {
        ItemIcons1 = 0,
    },
    Rects = {
        ["EX-ICON-COIN"] = { sheet = "ItemIcons1", x = 0, y = 0, w = 256, h = 256 },
    },
    -- Sounds (SFX, voice, music)
    Sounds = {
        ["EX-SFX-CLICK"] = 0,
    },
}
return AssetIds
