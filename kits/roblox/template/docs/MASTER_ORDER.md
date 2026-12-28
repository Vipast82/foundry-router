# {{GAME_NAME}} — Master build order (all tracks)

**This file is the one sprint order for every track.** The coordinator runs sprints in the order of the table below. Sprint *specs* stay in their spec files: `docs/SPRINTS.md` (or `docs/SPRINTS_<TRACK>.md`), one `### <ID>` block per sprint.

Read together with:
- `docs/COORDINATOR_GUIDE.md` — how the coordinator runs a sprint here: branches, tracks, locks, Studio sync, gates, owner actions.
- `docs/PIPELINE_RUNBOOK.md` — the exact commands for each kind of sprint.
- `docs/progress/STATE.md` — one ledger row per closed sprint.

## 1. Status words (use exactly these)

Each row's **What** cell starts with its status word, for example `NOT STARTED — Shop panel`. At closeout the coordinator replaces the word with DONE (or COMPLETE-PENDING-VISUAL-REVIEW for a visual sprint).

| Word | Meaning |
|---|---|
| **NOT STARTED** | Spec only, sometimes with a plan. |
| **QUEUED** | Next in line; its inputs are ready. |
| **IN PROGRESS** | Started, not closed. |
| **NOT DONE** | A session ended without closing it; the next session resumes from its plan. |
| **DONE** | Closed, Studio-verified where the tier needs it, merged into the project's branch. |
| **COMPLETE-PENDING-VISUAL-REVIEW** | Closed; waits for the visual approval. Counts as DONE for ordering. |
| **BLOCKED** | Waits for the owner or for another sprint; the **Why** cell says on what. |
| **SUPERSEDED** | Replaced or cancelled; kept for history. |

One row per sprint, and the sprint id appears on only one line that carries a status word, so the closeout can find it.

## 2. Order

| ID | Track | What | Why |
|---|---|---|---|
