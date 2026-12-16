# Runbook: the TEST experience

**Who:** the owner. **Time:** about 20 minutes the first time.
**Why:** testing must never touch live player saves. Studio's local place has placeId 0, so its saves are fake, but anything that needs real saves, badges, products or private servers needs a published place. That place is a separate TEST experience.

**Ids live in two files:** `game.toml` `[ids]` (for the repo's tools) and `src/shared/Config/GameConfig.lua` (for Luau in the place, which cannot read files). Keep them in step. Today they say: TEST universe {{TEST_UNIVERSE_ID}}, TEST place {{TEST_PLACE_ID}}, LIVE universe {{LIVE_UNIVERSE_ID}}, LIVE place {{LIVE_PLACE_ID}} (0 = not known yet).

**What the code does:** `src/shared/Config/Environment.lua` (with `src/shared/Util/Environment.lua`) decides whether a server is Studio, TEST or LIVE. A server whose ids are not filled in yet is treated as **test**, never live. Save-store names get a suffix outside LIVE (for example `PlayerProfile_test`, `PlayerProfile_studio`), so a test or Studio server never reads or writes a live save.

Menu names below come from Roblox's documentation. If a menu has moved, look for the same words nearby.

---

## 1. Create the TEST experience (a second experience, not a second place)

Use a **separate experience**. All places in one experience share the same save data, so a test place inside the live experience would sit right next to live saves.

1. Open Roblox Studio with the place you normally work in.
2. **Check the title bar first.** If it shows your LIVE game, stop: use **File > Publish As** in step 3, never plain **Publish**.
3. **File > Publish As** (or **File > Publish** if the place has never been published). Choose **Create new experience**.
4. Name it so you can't mix it up, for example **"{{GAME_NAME}} [TEST]"**. Write "Internal test build - not for players" as the description, and click **Create**.
5. From now on, **File > Publish** in this Studio window updates the TEST experience.

## 2. Keep it private

1. Creator Hub: **Creations** → the TEST experience.
2. **Publish settings > Manage Audience** → **Manage access**. Leave the game **not public**; add playtesters only if you want them.
3. **Save Changes**.

## 3. Studio access to saves: TEST experience only

1. In Studio, with the **TEST** place open (title bar says [TEST]): **File > Experience Settings > Security** → turn on **Enable Studio Access to API Services** → **Save**.
2. Studio then reads and writes the TEST experience's real data stores. That is why you do this only on TEST.

## 4. HTTP Requests (games that use `mcp_push`, and every game on a Studio slot)

With the TEST place open: **File > Game Settings > Security > Allow HTTP Requests** → on → **Save**. The push fetches scripts from a local bridge, so without this nothing reaches Studio (`docs/STUDIO_SYNC.md`). A Studio slot's doctor checks this setting for every game, whatever its sync mode, and fails without it, so turn it on before **Assign to** gives the game a slot. TEST place only.

## 5. Fill in the ids

**Read the ids:** in Studio with the place open, paste this into **View > Command Bar** and press Enter:

```lua
print("GameId (Universe ID) =", game.GameId, "  PlaceId =", game.PlaceId)
```

Do it once with the TEST place open, and once with the LIVE place open when the live game exists. Then put the numbers in `game.toml` `[ids]` and `src/shared/Config/GameConfig.lua` (or send them to a session and it commits them). Until the ids are in, every server is treated as test, so nothing can hit live. Run the Lune specs afterwards (`lune run tests/lune/run.luau`).

## 6. Badges, developer products and passes (only when a sprint needs them)

A badge, product or pass belongs to one experience, so the live ones don't work on TEST. Make TEST copies only when a sprint needs them.

- Store items: `python tools/assets/roblox_cloud.py store-batch --universe <TEST universe> --manifest <M.json> --out <ids.json> --yes-owner-approved` (the owner's flag; items are created off-sale unless the manifest says otherwise). `store-list --universe <TEST universe>` reads them back.
- Badges have no API: Creator Hub → the TEST experience → **Create Badge**. A few are free per experience per day; extra ones cost Robux.
- Buying in **Studio** is a test purchase. Buying on a **published** server spends real Robux, even on TEST.

## 7. Automated publish and server checks

Sessions do these themselves; the owner is not asked.

- **Publish TEST:** `python tools/assets/roblox_cloud.py publish-test` (refuses any other universe; a Rojo game builds the place itself, a game without Rojo passes `--file` with a place saved from Studio).
- **Publish TEST without test code:** `python tools/assets/roblox_cloud.py publish-test --release` (builds `release.project.json`, runs `tools/release/check_build.luau`, publishes only if it passes).
- **Read a published TEST server:** `python tools/assets/roblox_cloud.py luau-test --code-file F.luau` (Open Cloud Luau execution on the TEST place).
- The Open Cloud key needs the publish and Luau-execution scopes on the TEST experience. Foundry passes it in `ROBLOX_OPEN_CLOUD_KEY`; a session never reads the key.

## 8. How to tell which environment a server is in

- **Studio:** the Output window at boot shows the `[Environment]` line with `studio`.
- **A published server:** join it, press **F9** → **Server** tab → the `[Environment]` line says `test (…)` or `live (…)` and the store name it uses.

## 9. Do NOT do these on the LIVE experience

- **Never** turn on **Enable Studio Access to API Services** for the live experience.
- **Never** use **File > Publish** from a Studio window whose title bar shows the live game while you meant to test.
- **Never** put the TEST universe id where the LIVE one goes, or the other way round. An id on both sides counts as test, so live saves would vanish from view until it is fixed.
- **Never** rename a save-store name. Live saves are stored under it exactly.
- **Never** create test products, passes or badges in the live experience, or run drills and test purchases there.
- **Before the live game opens:** the LIVE universe id must be filled in. If it isn't, live players save into the test store and their progress seems to disappear once the id is added.
