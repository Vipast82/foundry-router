# webapp-testing

**Source:** Downloaded: `git clone --depth 1 https://github.com/anthropics/skills.git` (Anthropic's official skills repository, a trusted source under the run's download rules), commit c82f95bc9d46711013adb11f692bcd915f559ce0 (2026-12-04), into its own new folder (`skills-dl/anthropics-skills`) outside the repository. SKILL.md and every file used were read before use. Its scripts/with_server.py was read (it starts the given commands and polls a port; safe) but not run: Playwright is not installed in the project's venv, so the same method was applied with the Claude desktop app's built-in browser pane.

## What the skill is

Anthropic's skill for testing a local web app: start the server, drive the page, read the console, check the result.

## Why and how it was used

A local test router (127.0.0.1:18435, a scratch config with every backend pointing at localhost, its own data folder) was started, and all 35 tabs of the admin UI were crawled with every backend down; the fixed page was crawled again after the edits.

## What it found

- Before the fixes: 0 JS errors and no undefined/NaN/[object Object] text across 35 tabs; /ui/automation and /ui/control show their operator sign-in; /ui/setup renders.
- After the fixes: the persona delete asks first (the confirm text was captured), an error toast is role=alert, and row labels are tied to fields.
