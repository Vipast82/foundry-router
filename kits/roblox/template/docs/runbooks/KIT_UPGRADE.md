# Kit upgrade runbook

{{GAME_NAME}} was seeded from Foundry's Roblox kit. `.foundry/kit.lock` says which kit version it has, and the sha256 of every kit file as the kit wrote it. When Foundry ships a newer kit, the owner (or the coordinator's operator) brings it in. A session never runs these commands.

## 1. See what would change

- **Run:** `python -m foundry_coordinator kit status --repo <this checkout>`. Nothing is written.
- **Read:** `TAKE` lines are kit files this game never edited (they are replaced); `DELETE` lines are kit files the kit dropped and this game never edited; `MERGED` lines are files this game edited where only the kit's version line changed (that line is updated, the game's edits stay); `SPRINT` lines are kit files this game edited (they go to a sprint); `LEFT` lines are kit files this game deleted (they stay deleted); `IGNORED` lines are lock entries that are not kit files (never deleted).

## 2. Make the upgrade branch

- **Run:** `python -m foundry_coordinator kit upgrade --repo <this checkout> --queue {{PROJECT_ID}}`.
- **What it does:** one branch, `kit/upgrade-<version>-<id>`, on top of HEAD, queued as a Repo change. The working tree is not touched and nothing is pushed. The coordinator lands it at its next safe point, through this repo's hooks. Automation → Repo changes must be on.
- **If it stops:** the game is on a newer kit than this Foundry, the lock cannot be read, or the new kit needs a value the lock lacks. Nothing was written; the line says which.
- **If the Repo change fails to land** (a file it changes was edited on the branch meanwhile): remove the failed entry in Automation → Repo changes (a failed entry holds back the ones after it), then run `kit upgrade` again. It starts from the new HEAD.

## 3. The KIT sprint (only when there were SPRINT lines)

- The branch adds a `KIT-<version>` block to `docs/SPRINTS.md`, a NOT STARTED row to `docs/MASTER_ORDER.md`, and `docs/progress/KIT-<version>_UPGRADE.md`: for each edited file, the kit's own change (a diff from the kit file this game had to the new one), or the whole new kit file when the older one is not known.
- The sprint brings each kit change into this game's version of the file and keeps the game's own edits. When a file is done, it sets that file's hash under `files` in `.foundry/kit.lock` to the hash the notes give, and removes the file from `pending` when `pending` holds that same hash. A newer KIT sprint replaces an older one for any file both list.
- Approve the row in the queue like any sprint. It runs the full regression.

## 4. Later upgrades

- A file still in `pending` waits for its sprint; `kit upgrade` with the same kit only says so. A newer kit diffs from the base the lock still holds, so nothing is lost if a sprint is late.
