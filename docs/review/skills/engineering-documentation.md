# engineering:documentation

**Source:** Built in (already enabled in this Claude Code session); nothing was downloaded.

## What the skill is

Document types and their parts: a README (what, quick start, config) and a runbook (when, prerequisites, steps, rollback, escalation).

## Why and how it was used

Used as the checklist for README.md, OPERATIONS.md, INSTALL_* and CLIENT_MANAGER.md; mechanical scripts compared config fields, links and documented API paths with the code.

## What it found

- D1: no rollback procedure for router or workstation (fixed: INSTALL_ROUTER "Rolling back", CLIENT_MANAGER "Rolling back an update").
- D9, D10, D12 (TRAINING_DATA path): wrong config version, wrong default, wrong path (fixed).
- D4-D8, D11, rest of D12: config reference, main-model mode docs, database runbook, CONVENTIONS release gate, README first page (left).
