# Update runbook

One page for every update after launch, in this order. Each step says what must be true first, what to run or click, and its TEST rehearsal. The owner runs every LIVE line; a session never runs `publish --published` or a LIVE write.

Ids come from `game.toml` `[ids]`: TEST universe {{TEST_UNIVERSE_ID}} / place {{TEST_PLACE_ID}}; LIVE universe {{LIVE_UNIVERSE_ID}} / place {{LIVE_PLACE_ID}} (0 = not filled in yet; fill it in before the first update, `docs/runbooks/TEST_EXPERIENCE.md` §5).

## 1. Before: the release build passes on TEST

- **True first:** the update is on the project's branch and its sprint is closed; Lune full is green.
- **Run:** `python tools/assets/roblox_cloud.py publish-test --release`. It builds `release.project.json` into a place file (no tests), runs `tools/release/check_build.luau` on it and publishes to TEST only if that passes. An `ERROR:` line = stop here. A game without the Rojo CLI saves the place from Studio (**File > Save to File**) and runs `publish-test --release --file <that file>`: the same check, then the same TEST publish (`docs/STUDIO_SYNC.md`).
- **Then:** join the TEST experience from the Roblox app, press F9, Server tab: the `[Environment] test` line is there and nothing is red. Play the first minutes of the game.
- **Save shape:** if the update changes what is saved, its migration step is in and old saves still load (`ROLLBACK.md` §3).
- **Keep the file:** copy the checked place file to a folder outside the repo, named with the commit sha and the date. `ROLLBACK.md` §1 publishes it again if the next update goes wrong.

## 2. Warn the players

- If the game has live switches (`LIVE_SWITCHES.md`), turn maintenance on with a banner ("Update soon: finish your round, servers restart in a few minutes."). Otherwise announce the update in the game's usual channel.
- **TEST rehearsal:** the same switch on the TEST experience.

## 3. Drain

- Wait until the rounds in progress have ended. The live player count is in Creator Hub's analytics for the experience.
- If you do not wait, players in a round lose that round's progress; saved progress is kept.

## 4. Publish

- **True first:** §1 passed on the same commit; the place file is the one §1 just checked (do not rebuild in between).
- **Run (owner, LIVE):** `python tools/assets/roblox_cloud.py publish --universe <LIVE universe> --place <LIVE place> --file <checked place file> --published --yes-owner-approved`. Never a Studio **File > Publish** for LIVE from a place that carries the test scripts.
- **TEST rehearsal:** the same line with the TEST universe and place and without `--published` (saved, not live).

## 5. Move the running servers to the new version

- **Click:** Creator Hub > Creations > the experience > **Configurations > Server management** > select the place > **Restart Servers** > tick **Restart only servers with outdated versions** > **Restart**.
- Players are moved to new servers (with soft shutdown, if the game has it) or must rejoin. Say which in the §2 banner.

## 6. Check and watch

- Turn maintenance off if §2 turned it on.
- Join the LIVE game once, F9 > Server: the `[Environment] live` line, no red errors.
- Watch errors and player counts for the first 15 minutes.

## 7. If it goes wrong

Warn the players again (§2), then `docs/runbooks/ROLLBACK.md`.
