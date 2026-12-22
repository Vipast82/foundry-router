# PB1 — How to run a sprint fast and right (short)

The short version of `docs/playbooks/PB1_WORKFLOW.md`. The rules are in `docs/rules/SESSION_CORE.md`; this is the order that works.

1. Read the plan and do its STEP 0. Read narrowly: `python tools/guard/outline.py <file> --range a:b` or `--grep`, 40 lines around what you need.
2. Look up each API you have not checked in this session, and note the page in the plan.
3. Make each new file from its template (PB2, `templates/`) with stubs marked `-- TODO(<ID>)`. Lint the skeleton. Fill one function at a time.
4. Write the test first: `templates/check_template.lua`, one check for each acceptance line. Run it once: every line FAILs. Then build until they PASS.
5. Pure modules: the Lune specs before Studio.
6. UI: `UiLayoutCheck` until PASS, then one capture set.
7. Commit explicit paths, then the gate (SESSION_CORE §5), then `done_check.py <ID> --phase build`.

## Definition of done (copy into the plan; drop the lines your tier skips, §30)
- [ ] The tier is written and matches the files changed. Every deliverable exists and lints clean.
- [ ] Boot lines first. The acceptance suite all PASS on the committed code (hashes), twice if it touches profile data. The negative control printed a FAIL.
- [ ] The regression subset the spec names is green. Pure modules: Lune, and its `-- --negative`.
- [ ] Tier C: `git diff --stat -- src tests` quoted empty, checklist and numbers.
- [ ] Visual: the capture set with one OBSERVATION per image.
- [ ] New remotes, strings, config keys and asset ids in the summary; `MEMORY_NOTE` lines for new API, decisions and known issues.

## Traps already hit elsewhere
| Trap | Fix |
|---|---|
| Passed in the Edit VM, failed in play | A fresh Server VM for anything that uses `self.Services`. |
| A second Heartbeat or `while true` loop | `Update(dt)`: ServiceLoader owns the only Heartbeat. |
| `Instance.new("RemoteEvent")` | Add one string to `Remotes.lua`; use `Net.Event(name)`. |
| A number crept into a service | `src/shared/Config/<X>.lua`, with `-- TODO(design)` if undecided. |
| Line endings changed | `git diff --stat` equals `git diff --stat --ignore-cr-at-eol`. |
| A long Studio session runs client scripts twice | A fresh play session for a long client flow. |
