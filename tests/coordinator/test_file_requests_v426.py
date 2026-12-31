"""File requests: with scope_unlisted_default = "approve" a sprint gets the file at once, without a question."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from foundry_automation import role_rules as RR
from foundry_coordinator import scope as SC
from foundry_coordinator import states as S
from foundry_coordinator.telemetry import TelemetryBridge
from tests.coordinator.test_revamp_scope import env, report, req_block, run_until


def setting(c, value):
    c.projects["game"].profile.automation["scope_unlisted_default"] = value


def asks(*paths):
    """A session that asks for the files once, then builds."""
    prompts = []

    def script(ctx):
        prompts.append(ctx["prompt"])
        if len(prompts) == 1:
            return {"final": req_block([{"path": p, "reason": f"needs {p}"} for p in paths]) + report("BLOCKED")}
        return {"writes": {"src/a.txt": "OK\n"}, "commit": "T1: done", "final": report("DONE")}
    return prompts, script


def questions(c):
    return [d for d in c.obligations.all_decisions("game", "T1") if d["kind"] == SC.DECISION_KIND]


def done(c):
    return run_until(c, lambda: c.store.task("game", "T1")["state"] == S.COMPLETE, 60)


def files(root):
    return json.loads((root / "tasks.json").read_text())[0]["scope"]


def test_approve_grants_every_file_of_the_message_without_a_question(tmp_path):
    prompts, script = asks("src/b.txt", "src/new/c.txt")
    c, root = env(tmp_path, script)
    setting(c, "approve")
    assert done(c)
    assert questions(c) == [] and len(prompts) == 2
    assert {"src/b.txt", "src/new/c.txt"} <= set(files(root))
    got = c.store.task("game", "T1")["data"]["scope_grants"]
    assert [(g["path"], g["reason"], g["actor"], bool(g["commit"])) for g in got] == [
        (p, f"needs {p}", "policy:scope_unlisted_default", True) for p in ("src/b.txt", "src/new/c.txt")]
    # the bridge tells the page, newest first
    br = TelemetryBridge(list(c.projects.values()), c.store.path, None)
    P = c.projects["game"]
    shown = br._task_obs(P, c.store.task("game", "T1"), [], [])["scope_grants"]
    assert shown["total"] == 2 and [f["path"] for f in shown["files"]] == ["src/new/c.txt", "src/b.txt"]
    assert shown["files"][1]["reason"] == "needs src/b.txt" and shown["files"][1]["ts"]
    assert "waiting for scope" not in json.dumps([dict(h) for h in c.store.history("game", "T1")], default=str)


def test_deny_is_a_question_as_before(tmp_path):
    prompts, script = asks("src/b.txt")
    c, root = env(tmp_path, script)
    setting(c, "deny")
    for _ in range(6):
        c.tick()
    [d] = questions(c)
    assert d["status"] == "open" and len(prompts) == 1 and "src/b.txt" not in files(root)


@pytest.mark.parametrize("path", [".env", "conf/secrets.json", "kilo.jsonc", ".kilo", ".git", "tools/hooks", "tools/hooks/x.py"])
def test_secrets_and_the_agents_settings_are_refused_with_approve_too(tmp_path, path):
    prompts, script = asks(path, "src/b.txt")
    c, root = env(tmp_path, script)
    setting(c, "approve")
    assert run_until(c, lambda: len(prompts) >= 2, 30)
    assert questions(c) == [] and path not in files(root) and "src/b.txt" in files(root)
    assert "NOT granted" in prompts[1] and "Granted: src/b.txt" in prompts[1]
    # the granted file needs a session whose permissions have it
    assert c.store.task("game", "T1")["sessions"] == 2


PICTURES = ["docs/evidence/AB-5/**/*.png", "docs/evidence/AB-5/*.png", "docs/evidence/CD-1/*.png",
            "docs/evidence/CD-2/*.png", "docs/progress/REPORTS/**", "docs/progress/REPORTS/*CD1_*.md",
            "docs/progress/REPORTS/*CD2_*"]


def test_patterns_for_pictures_and_reports_are_granted(tmp_path):
    prompts, script = asks(*PICTURES)
    c, root = env(tmp_path, script)
    setting(c, "approve")
    assert done(c)
    assert questions(c) == [] and set(PICTURES) <= set(files(root)) and len(prompts) == 2


def test_which_patterns_are_for_pictures_and_reports():
    P = SimpleNamespace(adapter=SimpleNamespace(_evidence_folder=lambda t: "shots/" + t))
    assert all(SC.output_pattern(P, p) for p in PICTURES + ["shots/AB-1/*.png", "docs/evidence/AB-1/x.*"])
    for p in ("docs/evidence/**", "docs/progress/*", "docs/evidence/*/a.png", "docs/evidence/AB*/a.png", "shots/**",
              "docs/evidence/AB-1", "docs/evidence/AB-1/a.png", "docs/evidence/AB-1/[a]*.png", "docs/evidenceX/a/*",
              "src/**", "tests/*", "docs/**", "docs/evidence/AB-1./*"):
        assert not SC.output_pattern(P, p), p
    P.adapter._evidence_folder = lambda t: t                     # no folder before {task}: opens nothing
    assert not SC.output_pattern(P, "src/a/*")


@pytest.mark.parametrize("root", ["docs/evidence/../../src/**", "docs/evidence/AB-1/../../../src/*"])
def test_a_path_that_climbs_out_is_no_request(root):
    assert SC.parse_requests(req_block({"path": root, "reason": "x"})) == []


@pytest.mark.parametrize("path", ["docs/evidence/AB-1/*.env", "docs/evidence/AB-1/secrets/*", "docs/evidence/AB-1/.kilo/*",
                                  "docs/progress/R/.git/**"])
def test_a_pattern_that_names_a_protected_file_is_refused(tmp_path, path):
    prompts, script = asks(path)
    c, root = env(tmp_path, script)
    setting(c, "approve")
    assert run_until(c, lambda: len(prompts) >= 2, 30)
    assert questions(c) == [] and "NOT granted" in prompts[1] and files(root) == ["src/a.txt"]


def last_match(rules, perm, path):
    got = [r for r in rules if RR.wildcard(perm, r["permission"]) and RR.wildcard(path, r["pattern"])]
    return got[-1]["action"] if got else ""


@pytest.mark.parametrize("deployed", [True, False])
def test_the_session_rules_hold_protected_files_back_below_a_granted_pattern(deployed):
    make = RR.session_rules if deployed else RR.floor_rules
    args = ("implementer", None, "C:/g") if deployed else ("implementer", "C:/g")
    rules = make(*args, scope=["docs/evidence/AB-1/**"])
    assert last_match(rules, "edit", "docs/evidence/AB-1/a.png") == "allow"
    for f in (".env", "x.env", "secrets/a.png", "my_secret.json", "credentials.txt", ".kilo/a", ".git/config", "kilo.jsonc"):
        for perm in ("edit", "write"):
            assert last_match(rules, perm, "docs/evidence/AB-1/" + f) == "deny", (perm, f)


def test_a_protected_file_below_a_granted_pattern_is_not_the_sprints(tmp_path):
    c, root = env(tmp_path, asks()[1])
    P = c.projects["game"]
    pat = "docs/evidence/AB-1/**"
    t = {**c.store.task("game", "T1"), "data": {"scope_grants": [{"path": pat, "actor": "policy:scope_unlisted_default"}]}}
    spec = SimpleNamespace(scope=["src/a.txt", pat], task_id="T1")
    head = P.ws.head()
    outside = lambda *f: c._outside_scope(P, t, spec, head, head, list(f), [], [])                       # noqa: E731
    assert outside("docs/evidence/AB-1/a.png", "src/a.txt") == []
    assert outside("docs/evidence/AB-1/.env", "docs/evidence/AB-1/a.png") == ["docs/evidence/AB-1/.env"]
    spec.scope.append("docs/evidence/AB-1/.env")                 # the plan names the file itself
    assert outside("docs/evidence/AB-1/.env") == []


@pytest.mark.parametrize("path", ["src", "src/*.txt", "**", "docs/evidence/**", "docs/progress/*", "tests/*", "src/**", "src/b.txt.", "SRC~1/b.txt"])
def test_a_folder_or_a_pattern_is_still_a_question(tmp_path, path):
    prompts, script = asks(path)
    c, root = env(tmp_path, script)
    setting(c, "approve")
    for _ in range(6):
        c.tick()
    [d] = questions(c)
    assert d["status"] == "open" and files(root) == ["src/a.txt"]


def test_a_question_from_before_is_granted_and_closed(tmp_path):
    prompts, script = asks("src/b.txt")
    c, root = env(tmp_path, script)
    setting(c, "deny")
    for _ in range(6):
        c.tick()
    assert [d["status"] for d in questions(c)] == ["open"]
    setting(c, "approve")
    assert done(c)
    assert [d["status"] for d in questions(c)] == ["withdrawn"] and "src/b.txt" in files(root)
    [g] = c.store.task("game", "T1")["data"]["scope_grants"]
    assert g["actor"] == "policy:scope_unlisted_default"


def test_a_persons_no_stands(tmp_path):
    def script(ctx):
        return {"final": req_block({"path": "src/b.txt", "reason": "x"}) + report("BLOCKED")}
    c, root = env(tmp_path, script)
    setting(c, "deny")
    for _ in range(4):
        c.tick()
    [d] = questions(c)
    c.obligations.answer(d["decision_id"], "deny: keep the file list", "admin", "operator", channel="control")
    setting(c, "approve")
    assert run_until(c, lambda: c.store.task("game", "T1")["state"] == S.BLOCKED, 30)
    assert "src/b.txt" not in files(root)


def test_the_sprints_page_gets_the_granted_files():
    from foundry_router.control_center import ControlCenter
    v = ControlCenter._grants_view({"total": 41, "files": [
        {"path": "src/b.txt", "reason": "r", "rule": "x", "actor": "a", "ts": 5.0, "commit": "c"}, "no", {"ts": "bad"}]})
    assert v["total"] == 41 and v["files"][0] == {"path": "src/b.txt", "reason": "r", "rule": "x", "actor": "a", "ts": 5.0}
    assert v["files"][1]["ts"] is None and len(v["files"]) == 2
    assert ControlCenter._grants_view(None) == {"total": 0, "files": []}


def test_the_help_text_says_what_approve_does():
    from foundry_automation import schema
    text = schema._AUTO_DESC["scope_unlisted_default"]
    assert "at once, without a question" in text and "Secrets" in text


@pytest.mark.parametrize("path", [".claude/settings.json", "sub/.mcp.json", ".vscode/tasks.json", ".github/workflows/ci.yml",
                                  "deploy/site.pem", ".npmrc", ".pre-commit-config.yaml", ".gitattributes", ".vscode"])
def test_keys_and_tool_settings_are_a_question_with_approve_too(tmp_path, path):
    _prompts, script = asks(path)
    c, root = env(tmp_path, script)
    setting(c, "approve")
    for _ in range(6):
        c.tick()
    [d] = questions(c)
    assert d["status"] == "open" and path not in files(root) and not SC.never_grant(path)
    assert "deny" in str(d["recommended"])                       # what a time limit would say


def test_ordinary_files_with_such_names_are_no_question():
    assert not any(SC.ask_first(p) for p in ("src/hooks/useData.ts", "src/keys.luau", "docs/git.md", "src/Idea.luau"))
