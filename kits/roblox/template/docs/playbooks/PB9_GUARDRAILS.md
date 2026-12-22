# PB9 — Staying on track (guard tools, `tools/guard`)

**For the sprint session** (the coordinator assigns the model). AGENT_RULES §34 is the rule; this page is the how-to. Every procedure here exists because long agent-run projects lost hours or days to the failure it prevents.

| Failure seen | Cost | Guard |
|---|---|---|
| "Done" claimed without proof → closeout chains | a dozen sessions or more for one sprint | `done_check.py` before every final report |
| Identical calls repeated, playtest start/stop cycling | hundreds of calls on one loop | the checkpoint (STOP-AND-REPLAN) |
| Whole-file re-reads | more than half of all tool output | `outline.py`, plan Notes |
| "Text not found" edits and oversized edits | hundreds of failures | `outline.py --exact`, ≤ 60-line hunks |
| Terminal "completion could not be observed" → blind re-runs | hundreds of re-runs | `run.py`, `run.py --last` |
| Whole-file LF→CRLF flips → the hook blocks the commit | lost sessions | `eol.py --fix-all` |
| Quality falls as context grows | tool errors per 100 calls rise by about half near a full context | context zones, BUILD/CLOSE split |

---

## 1. Start of a session
1. Plan exists? `docs/progress/<ID>_PLAN.md` → read it, do its STEP 0. Missing → `python tools/guard/plan_new.py <ID> --check`, then fix every `<FILL>` from the sprint block (one read of the block). The file list takes only files the block names; another file is a `SCOPE_REQUEST` (SESSION_CORE §3).
2. Resuming a sprint (new chat, or after compaction)? Read the plan's Steps + Notes + STUCK log and the last 40 lines of the evidence log (`outline.py docs/progress/<ID>_EVIDENCE_RAW.log --range <n-40>:<n>`). Do not redo `[x]` steps.
3. Check the checkpoint once (`.plan/tmp/kilo_checkpoint.txt`), so you know the session is clean.

## 2. The plan is your memory
Compaction keeps the files, not the chat. After every finished step:
- tick it: `- [x] UiLayoutCheck.textFits — 3f2a1bc, evidence log line 212`
- write each fact you verified under **Notes** as `path:line — fact` (e.g. `ServiceLoader.lua:120 — Start() runs in Priority order`). Next time you need it, read the note, not the file.
- keep exactly one `NEXT:` line at the top of Steps that says the very next action.

## 3. Checkpoints
Read `.plan/tmp/kilo_checkpoint.txt` (the coordinator audits this exact session and refreshes it about every two minutes; missing or more than 10 minutes old → note "KILO-CHECKPOINT pending (coordinator audit)" and continue). `python tools/guard/checkpoint.py` prints the same verdict. Check it when:
- two tool calls in a row failed,
- before every `git commit`, and before the final report.

Verdicts: `CONTINUE` → carry on. `CAUTION` → follow each `->` line before the next call. `STOP-AND-REPLAN` →
1. make no more calls on the current approach;
2. append to the plan's STUCK log:
   `### STUCK 2  tried: started play 3x to read the boot lines | saw: "eval thread Loaded=0" | cause: eval-thread require cache | next: GateRunner.boot() from the session's own VM`
3. do that one different approach.
4. The same STOP finding a second time → status **BLOCKED** (§10): commit safe work, report what you tried and what you need, stop. This is not failure: a BLOCKED report costs one message; a loop costs a day.

## 4. Reading
- Before reading any file over ~300 lines: `python tools/guard/outline.py <file>` (functions and sections with line numbers), then `--range a:b` for the part you need, or `--grep "<pattern>" --context 3`.
- Every outline output starts `FILE <path> lines=<n> sha=<hash>`. Same sha as your last look = unchanged → use your notes.
- STATE.md: `outline.py docs/progress/STATE.md --grep "^\| <ID>"` for ledger rows. The live API surface is `docs/memory/CONVENTIONS.md`: `outline.py docs/memory/CONVENTIONS.md --grep "<ModuleName>"`. Never read either whole.
- Test files over 500 lines: grep for the function you need; never read whole.

## 5. Editing
1. `old_text` must come from a read made **after** the file's last change. Never retype it from memory.
2. Check the anchor first when unsure: `python tools/guard/outline.py <file> --exact "<first line of old_text>"`. `count=1` is good; `0` = it will fail; `>1` = add a neighbouring line.
3. One hunk per edit, ≤ 60 lines of `new_text`. New files over ~300 lines: write the skeleton, then add functions in separate edits.
4. A failed edit → `outline.py <file> --range a:b` around the anchor, copy fresh, retry once. Two fails on the same file → checkpoint.
5. STATE.md: edit tool only, anchor on the single row you change. Never edit `docs/memory/*` (the coordinator's; use `MEMORY_NOTE`).
6. Before any commit: `python tools/guard/eol.py`. `EOL FLIP` → `eol.py --fix-all` (puts each file back to its HEAD line endings, keeps your edits). Never rewrite a tracked file with a shell redirect or `Set-Content`.

## 6. Commands and the terminal
- Anything that may take more than ~20 s (gate, Lune, Blender, audio, self-tests) or whose output you must keep:
  `python tools/guard/run.py --name gate --timeout 1800 -- pwsh -NoProfile -File tools/gate.ps1 -Sprint <ID> ...`
  It prints `LOG tmp/guard/cmd/<time>_<name>.log`, the tail, and `EXIT=<code>`.
- If the terminal says "completion could not be observed" or "output could not be captured": **do not re-run**. Run `python tools/guard/run.py --last`. `STATUS RUNNING` means it is still going: wait, then `--last` again. `EXIT=` is the truth.
- Evidence: quote from the log file (it is raw output), never from memory (§13).

## 7. Context zones (the request size the model receives)
| Zone | Size | Do |
|---|---|---|
| Green | < 75% of the usable window (`.plan/tmp/context_window.json`; `checkpoint.py` prints it) | normal work |
| Amber | 75–90% | ranged reads only; no new captures unless the step needs one; keep the plan current |
| Red | ≥ 90% | finish the current step, tick it, commit, write `NEXT:`, then end the turn NOT DONE with `next` in the report. The coordinator hands off to a fresh session at 95%, which resumes from the plan; never work on into compaction |

Images are expensive: one capture per question; refer to an image by its path afterwards.

## 8. Long sprints: BUILD and CLOSE sessions
UI and evidence-heavy sprints spend most of their sessions on closeout. Split them on purpose:
- **BUILD session**: code + tests + the gate (SESSION_CORE §5) until `tests/checks/<ID>_check.lua` is all PASS on committed code (with its negative control) and the plan's build steps are `[x]`. Commit, run `python tools/guard/done_check.py <ID> --phase build` (it ignores `(CLOSE)` / closeout steps and the summary/STATE rows). Stop with status NOT DONE, `NEXT: CLOSE`. BUILD never writes the summary or the STATE row.
- **CLOSE session** (a fresh session started by the coordinator, or the RESUME kickoff from `templates/sprint_kickoff.md` in a manual run): captures (UI) → summary from shipped code + STATE row → commit `<ID>: closeout` → `done_check.py <ID>` → report (SESSION_CORE §5 close order). Sessions never push; the coordinator pushes after verification.

Each starts with a small context, and the CLOSE session can't "remember" a passing run that never happened.

## 9. Finishing
1. Commit the closeout files (`<ID>: closeout`, explicit paths) first, then `python tools/guard/done_check.py <ID>` (tier from the plan; `--tier C` for asset or doc sprints; track and fast-lane sprints add `--skip-rows GATE,BOOT,EVIDENCE`). Uncommitted `docs/progress/<ID>_*` files and `docs/memory/**` never fail CLEAN; never touch `docs/memory/**` to make it pass.
2. Every `FAIL` row is a real defect in the closeout. Fix it, commit, re-run. Typical: an API line in the summary that the code doesn't have, a path that doesn't exist, an unticked step, a dirty file, a STATE row over 600 chars, no `GATE <ID> PASS`.
3. The final report pastes the full DONE-CHECK output verbatim, after the status line (in the report, not in the evidence log, which would dirty it again). `DONE-CHECK <ID> FAIL` → status is NOT DONE, whatever else looks green.
4. done_check is mechanical. It doesn't replace the configured visual approval, the coordinator's review, or AGENT_RULES §13–§18; it stops a report claiming what the repo doesn't show.

## 10. Tool reference
| Tool | One line |
|---|---|
| `tools/guard/plan_new.py <ID> [--check] [--set-next "<text>"]` | plan (+ failing test stubs) from the sprint block; never overwrites |
| `tools/guard/checkpoint.py` | prints the coordinator's audit of this session (`.plan/tmp/kilo_checkpoint.txt`) and the context zone |
| `tools/guard/outline.py <file> [--range a:b] [--grep re] [--exact text]` | cheap reads + edit-anchor check |
| `tools/guard/run.py --name n -- <cmd>` / `--last` / `--bg` / `--wait <log>` | command with log + EXIT code on disk |
| `tools/guard/done_check.py <ID> [--phase build] [--tier C] [--skip-rows GATE,BOOT,EVIDENCE]` | mechanical closeout gate |
| `tools/guard/known_bad.py` | every checker still refuses its known-bad sample (the hook runs it when a checker changes) |
| `tools/guard/eol.py` / `--fix-all` | finds / undoes whole-file line-ending flips vs HEAD (keeps your edits) |
