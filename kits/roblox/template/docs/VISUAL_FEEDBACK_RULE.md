# Visual feedback rule

People are visual. A sprint that adds or changes a player action (a button, a menu item, a key or pad binding, a prompt on a station or NPC, or a client-to-server remote a player can cause) does four things in the same sprint.

1. It writes the action's intended feedback in plain words (what the player sees and hears right after the action), or an explicit `none_intended` line with the reason. A game that keeps an action matrix (`tests/lib/ActionMatrix_<group>.lua`) puts it there.
2. Its Studio suite fires the action through the real input path (the button's click handler, the input binding, the prompt's `InputHoldBegin`; never an adapter or model call) and stages frames with `CAPTURE_READY`: one before, one right after, one a few seconds later when the cue is brief, in the evidence folder (`game.toml` `[gate] evidence_folder`), with a code assert that something visible changed. The kit's harness does this: `tests/lib/VisHarness.lua` (the client legs `before`, `press`, `later`, `reset`; it snapshots the drawn GuiObjects and prints the `CAPTURE_READY` lines) and `tests/lib/VisDiff.lua` (the pure diff and the one assert line, tested by `tests/lune/specs/VisDiff.spec.luau`). The kit knows nothing about your UI: set `Harness.seams.click`, `verb`, `pointer`, `open`, `closeAll` and `depth` once in a client test module (the file's header lists them), so a press goes through the same handler a player's input runs.
3. The session reads its own frames and writes the grade (present, weak, absent, wrong) in its summary. A weak, absent or wrong row is fixed in the same sprint or written into the hand-over list with an owner.
4. The sprint asks for the coordinator's visual review of those frames.

Once the game has an action matrix, add a Lune spec that fails when a new binding, remote or panel has no row, and keep it green. The final gate before a release re-shoots the whole matrix.
