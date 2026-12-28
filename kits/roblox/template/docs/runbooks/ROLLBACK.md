# Rollback runbook

What to do when an update goes wrong. First step every time: warn the players and, if the game has live switches, turn maintenance on (`docs/runbooks/UPDATE.md` §2), so nothing new starts on the bad build. Then pick the case below. The owner runs every LIVE line; a session never runs `publish --published`, a LIVE switch write or a LIVE data-store write.

Ids come from `game.toml` `[ids]` (LIVE universe {{LIVE_UNIVERSE_ID}}, place {{LIVE_PLACE_ID}}; TEST universe {{TEST_UNIVERSE_ID}}, place {{TEST_PLACE_ID}}).

## 1. A bad place version (code or a Config file)

`src/shared/Config/*` ships inside the place, so a bad number there is a place rollback too (or a fix forward through §4).

- **True first:** §3 says the old version can still read the saves this version wrote. If it cannot, do not roll back: fix forward (§4).
- **Which file:** the place file you kept at the last good update (`UPDATE.md` §1, named with its commit sha). If none was kept, the coordinator rebuilds it from that commit (`publish-test --release` in a checkout of that commit), which also re-checks it on TEST.
- **Run (owner, LIVE):** `python tools/assets/roblox_cloud.py publish --universe <LIVE universe> --place <LIVE place> --file <kept place file> --published --yes-owner-approved`.
- **Then:** `UPDATE.md` §5 (restart outdated servers) and §6 (check).
- **Not this way:** Creator Hub's **Version History > Restore** makes an old version the newest saved one but does not publish it; the next step there is a Studio publish, which may carry test scripts. Use it only to look up which version was live and when.
- **TEST rehearsal:** the same publish line with the TEST ids and without `--published`.

## 2. A bad live switch value

If the game has live switches (`LIVE_SWITCHES.md`): no publish is needed. Write the last good value back (keep a copy of the value before every change); every server reads it within one poll.

## 3. Saves: can the old version read them?

- A save written by a newer version may have fields or a shape the old version does not know. Before §1, check the update's summary: did it only add fields (safe: the old version ignores them), or change the shape (unsafe: the old version may fail or overwrite data)?
- Good practice, once the game saves data: each save records the version that wrote it and the oldest version allowed to read it. An older server that may not read a save refuses to load it (and tells the player) instead of overwriting it.
- **TEST rehearsal:** a Lune spec that loads a save shaped like the new one with the old code.

## 4. A bad save step (the migration wrote wrong data)

- **Never:** delete a save, or write a LIVE store by any tool.
- **Fix forward:** a new update with a repair step, proven by a Lune spec on a save shaped like the bad one, then `UPDATE.md` from §1.
- **Until then:** maintenance on, so the bad step writes nothing more; the banner says what is wrong in one line.
- **One player whose save was damaged:** `docs/runbooks/RESTORE.md`.
