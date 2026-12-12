# engineering:tech-debt

**Source:** Built in (already enabled in this Claude Code session); nothing was downloaded.

## What the skill is

Categories (code, test, dependency, architecture debt) and an impact/risk/effort score per item, with a do-now or defer verdict.

## Why and how it was used

The tech-debt reviewer scored every item; only mechanical fixes with a test were taken into this release.

## What it found

- TD-1: the AU preflight's private JSONC stripper refused a BOM and rewrote strings; replaced by the shared parser (fixed, dead code removed).
- TD-7: set_servers reset every server's MCP session (fixed together with MCP-02).
- TD-2/3 (nine pid_alive copies, 67 atomic writes), TD-4, TD-5, TD-6, TD-8..11: deferred as refactors.
