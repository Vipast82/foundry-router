# Restore one player's progress or purchase

For a support case: one player lost progress, or paid for something they do not have. **No session and no tool writes a LIVE data store**: on LIVE every step below is the owner's, by hand.

Ids come from `game.toml` `[ids]` (LIVE universe {{LIVE_UNIVERSE_ID}}; TEST universe {{TEST_UNIVERSE_ID}}).

## 1. First: does it heal itself?

- **A Game Pass:** a game should re-check pass ownership on every join (`UserOwnsGamePassAsync`). Ask the player to rejoin.
- **A Developer Product whose save did not finish** (the player paid, the server stopped before the save): if the game's receipt handler answers `NotProcessedYet` until the save holding the grant is confirmed, Roblox delivers it again on the player's next join. Ask the player to rejoin.
- **Does not heal:** a purchase already recorded in the save (never granted twice, by design), and progress lost to a bad save or a bad update. Go to §2.

## 2. Where the save is

- The save-store names are in `src/shared/Config/Environment.lua`. LIVE uses each name exactly; TEST and Studio add a suffix (`_test`, `_studio`).
- The key is usually the player's user id as text. Write the game's exact key and scope here when the game adds saves.

## 3. The owner's manual path on LIVE

- **True first:** the player is **offline** and has been for a minute. A running server may hold a session lock and write its copy over any change. If the player is in the game, ask them to leave first.
- **Open:** Creator Hub > Creations > the LIVE experience > **Configurations > Data stores manager** > the store > the entry with the player's key.
- **What the screen can do:** list the entry's earlier versions, compare versions, and **Revert** to one (it reverts the whole entry and writes a new version). Do not promise the player a single-value edit unless the screen offers it.
- **Progress lost to a bad save:** compare the last versions, pick the newest one from before the loss, **Revert**. The player loses whatever they earned after that version; tell them so.
- **Then:** ask the player to join once and confirm.
- **Log (one line per case, in your support notes):** date, user id, what was done, why. Never the save's content.

## 4. TEST rehearsal (a session may run it)

Read-only, TEST only, with the tool (`raw` refuses any data-store path outside the TEST universe):

- List an entry's versions: `python tools/assets/roblox_cloud.py raw --method GET --path "/datastores/v1/universes/<TEST universe>/standard-datastores/datastore/entries/entry/versions?datastoreName=<store>_test&scope=global&entryKey=player_<userId>&sortOrder=Descending"`
- Read one version: the same path ending `.../entries/entry/versions/version?datastoreName=<store>_test&scope=global&entryKey=player_<userId>&versionId=<version>`.
- The key is the store's format in `Environment.StoreKeys` (`src/shared/Config/Environment.lua`), here `player_<userId>`.
- Record only the field names you saw, never the save's content.

## 5. A future restore tool

A restore or grant command in `tools/assets/roblox_cloud.py` would need: a `--dry-run` that changes nothing; the version list of the entry; restore one version or add one listed item, nothing else; refuse while the player's session lock is held; `--yes-owner-approved` on LIVE each time; a read-back after the write; one audit line per case (never the save's content). It needs its own design and review because it writes LIVE saves.
