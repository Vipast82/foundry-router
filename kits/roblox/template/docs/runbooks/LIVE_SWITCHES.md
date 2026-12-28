# Live switches

Live switches let the owner turn a feature off on running servers without a publish. **The kit ships the writing tool (`roblox_cloud.py live-config`), not the server service that reads the value.** This page is the pattern to follow when the game adds that service, and the rules that keep it safe.

## How it works

- One data-store key (`Switches`) holds the switch value. A server service reads it about once a minute and applies it.
- The store is the config store named by `Environment.ConfigStores.LiveConfig` (`src/shared/Config/Environment.lua`): the exact name on LIVE, `_test` / `_studio` on TEST and in Studio. It is a config store, not a player store, so player-data tools (`erase-user`) never touch it.
- A switch is OFF only when the stored value lists it. No value, a value that cannot be read, a version the build does not know, an unknown or misspelt name: every feature keeps its shipped behaviour. A bad name is ignored alone; the good names of the same value still apply.
- A poll that fails keeps the last good value. A server that never read anything runs the shipped behaviour.
- Decide per switch when it acts: within one poll (store, maintenance, banner) or at the next round start (rules a round keeps once it started).
- Clients learn the state from ReplicatedStorage attributes (for example `LiveBanner`, `LiveMaintenance`), not a remote.
- A receipt that was already paid is still granted; a switch only stops new prompts and requests.

## The value

```json
{ "version": 1, "off": ["Store", "Item:<key>"],
  "maintenance": false, "banner": "Short message, 120 characters at most." }
```

`maintenance: true` stops new rounds (a round in progress finishes). `banner` is one line of text; empty = no banner. Writing replaces the whole value, so list everything that should be off every time.

## Writing it

- With `python tools/assets/roblox_cloud.py live-config get|set --env test|studio|live [--file F | --off A,B --maintenance on|off --banner T] [--dry-run]`. `set` replaces the whole value and reads it back.
- `--env test` and `--env studio` write the TEST experience's stores ({{TEST_UNIVERSE_ID}}); `--env live` writes the LIVE experience ({{LIVE_UNIVERSE_ID}}) and needs `--yes-owner-approved`, the owner's say each time. A session never writes LIVE.
- Before every LIVE write, keep a copy of the current value: that is the value to go back to (`ROLLBACK.md` §2).
- The Open Cloud key needs data-store entry read and write on the experience for the env it writes. A 401 or 403 means a scope is missing: the owner adds it in Creator Hub > Open Cloud > API Keys. A session never reads the key.

## Switches

List every switch here when the game adds it: its name, when it acts (poll or round), what turning it off does, and where the code reads it.

| Name | Acts | Turning it off | Read at |
|---|---|---|---|
