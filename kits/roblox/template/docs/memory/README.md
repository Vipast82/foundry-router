# Project memory

What this game's sessions should know without reading old code or old chats. **The coordinator owns these files.** Sessions never edit them: they send `MEMORY_NOTE` lines in their report, and the coordinator writes them here after closeout (`docs/rules/SESSION_CORE.md` §12).

```
MEMORY_NOTE: file=<DECISIONS.md | CONVENTIONS.md | KNOWN_ISSUES.md | ASSETS.md | sprints/<ID>.md | tracks/<name>.md> heading="<section>" text="<one or two sentences>"
```

| File | What goes in it |
|---|---|
| `DECISIONS.md` | Choices made and why: design answers from the owner, technical choices a later sprint must not undo. |
| `CONVENTIONS.md` | How things are done here, and the live **API surface** of each module (`## API surface: <area>`). Sessions grep it for the module they touch instead of reading the code. |
| `KNOWN_ISSUES.md` | Problems found and not yet fixed: what fails, where, how to reproduce, which sprint should fix it. |
| `ASSETS.md` | Asset facts: ids, budgets, what is registered and where it is used. |
| `sprints/<ID>.md` | Notes that matter only to one sprint and its follow-ups. |
| `tracks/<name>.md` | Notes for one coordinator track. |

The files are created when the first note for them arrives. Keep entries short, dated, and in plain words. When an entry turns out to be wrong, the coordinator replaces it; it does not add a second, contradicting one.

Read with `python tools/guard/outline.py docs/memory/<file> --grep "<word>"`, never whole.
