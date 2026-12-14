---
name: roblox-sprint-resume
description: Resume a named sprint of a Roblox game on the Foundry kit after a new session or a context compaction - find the recorded NEXT step and carry on without redoing finished work. Load when a session starts on a sprint that already has a plan and commits.
---

# Resume a sprint

## Steps
1. Read the checkpoint first: `.plan/tmp/kilo_checkpoint.txt` (see `docs/rules/SESSION_CORE.md`). It names the sprint, the last step and the NEXT one.
2. Read the active sprint plan: its last NEXT line, the checklist, the scope list (files this sprint may change) and the Notes.
3. Read the sprint block and only its "Read first" list. For large files use `python tools/guard/outline.py <file>` and ranged reads, not whole-file reads.
4. Check `git status` and `git log` in your workspace (the main checkout or the `.tracks/<name>` worktree the kickoff names). Keep unrelated working changes.
5. Reconcile drift against the latest committed source, not old line numbers in the plan.
6. Report the next bounded step, the files it may change and its acceptance check, then do it.

## Rules
- Do not start another sprint, and do not redo a step the plan or the commits show as done. Passed checks carry; only failed or changed work reruns.
- Run evidence-producing commands through the guard run logger (`python tools/guard/run.py ...`) so the raw output is kept.
- The game's own facts are in `game.toml`; its own rules are in `docs/rules/GAME_RULES.md`. `docs/progress/STATE.md` shows where the game stands overall.
- If the checkpoint and the plan disagree, the committed source and the plan win; say so in your report.

## References
- `references/resume-checklist.md` - what to look at, in order, and what a good resume report holds.
- `references/THIRD_PARTY_NOTICES.md` - no third-party text in this skill.
