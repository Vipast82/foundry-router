--!strict
-- UI numbers shared by the game's UI and tests/lib/UiLayoutCheck.lua.
local Ui = {
    -- Smallest size, in px, an interactive element may have at UI scale 1.
    MinInteractiveSize = 44,
    -- Touch target base, multiplied by the live UI scale.
    TouchTargetBase = 44,
    -- WCAG 2.x AA contrast floor for body text.
    ContrastMinRatio = 4.5,
}

return table.freeze(Ui)
