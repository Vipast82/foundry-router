# Sprint <ID> — <Title>

**Status:** DONE | NOT DONE | COMPLETE-PENDING-VISUAL-REVIEW | BLOCKED  (AGENT_RULES §9; done_check.py checks this word)
**Tier:** A | B | C  (AGENT_RULES §30)
**Date:** YYYY-MM-DD
**Commit:** <short sha>

Write this file last, with the committed source open. Every signature below is quoted from the file, not from the plan.

## What was built
Two to four sentences, plain language. What can the game do now that it couldn't before?

## Files created
- `path/to/file.lua` — one line on what it is

## Files modified
- `path/to/file.lua` — one line on what changed and why

## Public API added
The next sprint reads this instead of reading your code. Be exact. Also send each entry as a `MEMORY_NOTE` (file `CONVENTIONS.md`).

```
ServiceName:MethodName(arg: type, arg2: type) -> returnType
    one line on what it does
```

## Signals / remotes added
- `SignalName(args)` — fired when
- `RemoteName` (Event | Function) — direction, payload

## Config keys added
- `Config/File.lua` → `Key.SubKey` = value — what it controls

## Test results
The verdict lines quoted verbatim, and the raw log cited as `path:first-last` (AGENT_RULES §13).

```
GATE <ID> PASS
PASS: ...
```

- Studio check: `tests/checks/<ID>_check.lua` (negative control printed FAIL once).
- Lune: `lune run tests/lune/run.luau` result line.

## Visual check (UI or visual sprints)
One line per capture: path + what you see vs the intent. Grade each player action (present, weak, absent, wrong — `docs/VISUAL_FEEDBACK_RULE.md`).

## Deviations from spec
Anything you did differently from the sprint block, and why. Also list any file you read that wasn't in `Read first:` — that means the sprint spec needs fixing.

## New player-facing strings
Every player-visible string you added, for moderation review. Write "none" if none.

## TODOs left behind
- `-- TODO(design):` markers you added, with the open question each one stands for

## Blocked / issues
What stopped you, precisely what you tried, and precisely what you need. Write "none" if none.

## Notes for the next sprint
Anything the next agent would be worse off not knowing. Gotchas, assumptions, things that looked right but weren't.
