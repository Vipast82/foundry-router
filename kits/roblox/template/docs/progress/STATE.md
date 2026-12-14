# {{GAME_NAME}} — Build State

**This is the hand-off file.** Every sprint reads its header and the last ledger rows at the start and adds one row at the end. It exists so a late sprint does not have to read an early sprint's source code.

Keep it dense. A long, chatty file stops being useful and starts eating context.

- One row per closed or merged sprint, **≤ 600 characters** (`tools/guard/done_check.py` checks it).
- Edit with the edit tool only, anchored on the single row you change. Never rewrite the file.
- The live API surface, decisions and known issues are not kept here: they are in `docs/memory/` (`CONVENTIONS.md`, `DECISIONS.md`, `KNOWN_ISSUES.md`), written by the coordinator from `MEMORY_NOTE` lines.
- Order and status of every sprint: `docs/MASTER_ORDER.md`.

---

## Sprint ledger

| Sprint | Title | Status | Date | Commit | Summary |
|---|---|---|---|---|---|
