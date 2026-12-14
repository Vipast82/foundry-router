--!nonstrict
-- SampleController.lua — the kit's sample client module, so the client boot gate has one module
-- on day one. Replace or delete it with the game's first real controller, and update
-- tests/GateData.lua (EXPECTED_BOOT.client) in the same commit.
local SampleController = {}
SampleController.Priority = 50

function SampleController:Init()
    self.started = false
end

function SampleController:Start()
    self.started = true
end

return SampleController
