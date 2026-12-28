# mcp-builder

**Source:** Downloaded: `git clone --depth 1 https://github.com/anthropics/skills.git` (Anthropic's official skills repository, a trusted source under the run's download rules), commit c82f95bc9d46711013adb11f692bcd915f559ce0 (2026-12-04), into its own new folder (`skills-dl/anthropics-skills`) outside the repository. SKILL.md and every file used were read before use.

## What the skill is

Anthropic's guide to building MCP servers: tool naming, annotations, error results, pagination, transports, and a Python server reference.

## Why and how it was used

Used as the checklist for Foundry's MCP aggregator (/mcp, profile and persona endpoints) and its MCP client. Files read: SKILL.md, reference/mcp_best_practices.md, reference/python_mcp_server.md. Its scripts/evaluation.py (calls an external API) was not run.

## What it found

- MCP-01 (high): gateway admin tools hidden from tools/list but callable by name (fixed).
- MCP-02 (high): an error reply or another server's save reset the shared session and re-ran calls in flight (fixed).
- MCP-08: editing an MCP server dropped headers and persistent_session (fixed, plus a UI control).
- MCP-03..07, 09..15: naming collisions, sync failure handling, pagination, auth on /mcp/media, error shapes (left, listed in SUMMARY.md).
