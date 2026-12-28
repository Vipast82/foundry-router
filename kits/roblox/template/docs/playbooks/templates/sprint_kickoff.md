# Sprint kickoff — for a manual run (the coordinator writes its own kickoffs; fill the <…>)

In a manual run there is no coordinator, so the owner plays its part: the owner answers BLOCKED reports, approves visuals and pushes. Everything else in `docs/rules/SESSION_CORE.md` applies unchanged.

```
{{GAME_NAME}} — <SPRINT ID> <title>. One sprint only (AGENT_RULES §1).
NEEDS: the plan's `## Needs` block (none | audio | images …; images = the owner decides first). Always on: the official Studio MCP, robloxstudio-mcp, a Roblox docs lookup; no web tools. Before step 1, confirm each needed server answers (one cheap call each); if one is missing, report BLOCKED `tooling` in one line; do not work around it.
Read, in this order and nothing else unless the sprint's Read-first list names it:
  1. docs/rules/SESSION_CORE.md and docs/rules/GAME_RULES.md. Read the AGENT_RULES.md sections SESSION_CORE's trigger table names for this sprint, and §30 to set the tier (A/B/C) — write the tier in the plan file.
  2. docs/progress/STATE.md — header and the last 5 ledger rows; docs/memory/CONVENTIONS.md "API surface" entries for the modules you touch.
  3. The <SPRINT ID> block in docs/SPRINTS.md (or docs/SPRINTS_<TRACK>.md).
  4. docs/playbooks/PB1_WORKFLOW.md, then ONLY the playbook section for this sprint (docs/playbooks/README.md table).
Roblox code: check every API you use with the Studio `skill` / `http_get` tools or a Roblox docs MCP first (§27). Write code only in src/; it reaches Studio through the game's Studio sync (docs/STUDIO_SYNC.md); never multi_edit/Assistant/subagent edits in the place.
First action: read docs/progress/<SPRINT ID>_PLAN.md (or `python tools/guard/plan_new.py <SPRINT ID>` if none exists) and do its STEP 0. Never create or widen its "Files this sprint may change" list (the commit-msg hook enforces it); a missing file is a SCOPE_REQUEST.
Guardrails (§34, PB9): files over 300 lines: `python tools/guard/outline.py <file>` then `--range`. Long commands: `python tools/guard/run.py --name <n> -- <cmd>`; a command whose completion was not observed is never re-run blind (`run.py --last`). Tick the plan's steps as you go; it is your memory after compaction. The final report pastes the full output of `python tools/guard/done_check.py <SPRINT ID>`; DONE-CHECK FAIL = NOT DONE.
Pure modules (Config/Util): `lune run tests/lune/run.luau` before any Studio run (§32). Commits run tools/hooks — fix what they block, never --no-verify. Then templates → skeleton → test → implement. UI work: run tests/lib/UiLayoutCheck at the game.toml device sizes before any capture. Close through tools/gate.ps1.
Machine rules: the owner may use the PC at the same time. Never move/resize/focus Studio or Blender windows. Capture only with tools/capture-window.ps1.
Automation first: use tools/assets/roblox_cloud.py (uploads, status, place versions) + the Studio MCP; list for the owner only what no tool can do. Only when the owner alone can do a step, and after all independent work: status BLOCKED, `blocker_kind: user_action`, with why + numbered clicks + expected end state (§10).
STATE.md: one ledger row ≤ 600 chars; new API, decisions and known issues as MEMORY_NOTE lines in the report (never edit docs/memory).
Final report: status word (§9); evidence = the verdict lines quoted verbatim + the raw log cited as `path:first-last` (§13); commits as short sha + subject (§18). Never push, tag or touch remotes (§24).
```

## RESUME kickoff — same sprint, new chat (after a long session, or BUILD → CLOSE, PB9 §8)

```
{{GAME_NAME}} — <SPRINT ID> <title> — RESUME (<BUILD|CLOSE>). Same sprint, new chat; read docs/rules/SESSION_CORE.md first. One sprint only.
1. Read docs/progress/<SPRINT ID>_PLAN.md: the NEXT: line, Steps, Notes and STUCK log. Do not redo [x] steps or STEP 0 (first session only). Facts the Notes already record need no re-check; read a file again before you edit it.
2. Run `python tools/guard/run.py --last` (the last logged command and its EXIT) and read the last 40 lines of docs/progress/<SPRINT ID>_EVIDENCE_RAW.log with `python tools/guard/outline.py docs/progress/<SPRINT ID>_EVIDENCE_RAW.log --range <a>:<b>`.
3. `git status --porcelain` and `git log --oneline -5`; check they match the plan's ticks. A mismatch goes in the plan's Notes before anything else.
4. Continue from NEXT:. BUILD = code + tests + gate (-Finish → GATE <SPRINT ID> PASS) until tests/checks/<SPRINT ID>_check.lua is all PASS on committed code (with its negative control), then `done_check.py <SPRINT ID> --phase build`, status NOT DONE + `NEXT: CLOSE` and stop (BUILD never writes the summary or STATE row). CLOSE = captures if UI (one set) → summary from shipped code + STATE row → commit `<SPRINT ID>: closeout` → `python tools/guard/done_check.py <SPRINT ID>` → report (paste DONE-CHECK verbatim). Never push (§24).
Guardrails (§34): checkpoint after 2 failed calls, before commits and before the report; obey its VERDICT. Automation first; only what no tool can do → BLOCKED `user_action` (§10).
```
