# Resume checklist

Part of `roblox-sprint-resume`. Work through it in order; stop at the first thing that is unclear and report it.

## Where things are
| What | Where |
|---|---|
| Last step and NEXT | `.plan/tmp/kilo_checkpoint.txt` (the coordinator writes it; `tools/guard/checkpoint.py` reads it) |
| The sprint's plan | the plan file the kickoff names (made with `tools/guard/plan_new.py`) |
| Raw command output | the guard run logs (`tools/guard/run.py`) |
| Gate verdicts | `.plan/tmp/gate/<ID>/latest.json` |
| Game identity and ids | `game.toml` |
| The game's own rules | `docs/rules/GAME_RULES.md` |
| Overall state | `docs/progress/STATE.md` |

## Order
1. Checkpoint, then the plan's last NEXT line. They should agree.
2. `git log --oneline -10` and `git status --porcelain`. Every step the plan ticks should have its commit.
3. For each file in the scope list that the next step touches: read the current source around the place the plan names. Line numbers in the plan may be stale; find the code by name.
4. If a gate verdict exists, check that its `head` is your HEAD before you trust it.
5. Lock check: if the next step needs Studio, see whether the studio lock is free with `python tools/coord/lock.py show studio`.

## The resume report
- Sprint id and HEAD.
- Done so far (one line per finished step, with its commit).
- The next bounded step, the files it may change, and its acceptance check.
- Anything that drifted (plan vs source) and which one you follow.

## Do not
- Start a fresh plan over the old one.
- Rerun a passed check to "be sure".
- Touch files outside the scope list; ask with a `SCOPE_REQUEST` block instead.
