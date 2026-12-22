"""[automation] short_rules: the sessions of a kit game read the short rules; and the kit's rules do not
contradict each other."""
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_coordinator.projects.roblox.adapter import RobloxGameAdapter

KIT = Path(__file__).resolve().parents[2] / "kits" / "roblox" / "template"
PAIRS = (("AGENT_RULES.md", "docs/rules/short/AGENT_RULES.md"),
         ("docs/playbooks/PB1_WORKFLOW.md", "docs/rules/short/PB1_WORKFLOW.md"))


def text(rel):
    return (KIT / rel).read_text(encoding="utf-8")


def sections(s):
    return {m.group(1) for m in re.finditer(r"^## §?(\d+[a-z]?)[. ]", s, re.M)}


def adapter(root, short=True):
    a = object.__new__(RobloxGameAdapter)
    a.p = SimpleNamespace(workspace=str(root), raw={"automation": {"short_rules": short}}, id="game")
    a._read = lambda rel: (Path(root) / rel).read_text(encoding="utf-8")
    return a


def test_the_short_rules_keep_every_section_and_are_much_shorter():
    long, short = text(PAIRS[0][0]), text(PAIRS[0][1])
    assert sections(long) - {"1a"} == sections(short)                 # other files cite the numbers
    cut = sum(len(text(a).split()) - len(text(b).split()) for a, b in PAIRS)
    assert 5000 <= cut <= 7000
    # each hard limit is still said
    for word in ("--no-verify", "price", "credential", "TEST experience", "src/shared/Config", "negativeControl",
                 "expectedBoot", "upload_image", "SCOPE_REQUEST", "--yes-owner-approved", "BLENDER_EEVEE_NEXT"):
        assert word in short, word


def test_what_a_short_file_names_exists():
    for _, rel in PAIRS:
        for m in re.finditer(r"`((?:docs|tools|tests)/[\w./-]+\.\w+)`", text(rel)):
            if m.group(1) not in ("docs/memory/CONVENTIONS.md", "tests/place_instances.json"):
                assert (KIT / m.group(1)).is_file(), (rel, m.group(1))


def test_a_session_is_told_to_read_the_short_files_only_when_switched_on(tmp_path):
    spec = SimpleNamespace(task_id="T-1")
    told = adapter(KIT).rules_text(spec)
    assert "docs/rules/short/" in told and "AGENT_RULES.md, docs/playbooks/PB1_WORKFLOW.md" in told
    off = adapter(KIT, short=False).rules_text(spec)
    assert "short" not in off
    # a game without the short files is told nothing, also when the switch is on
    assert adapter(tmp_path).rules_text(spec) == adapter(tmp_path, short=False).rules_text(spec)


def test_the_replay_set_builds_with_either_set(tmp_path):
    a = adapter(KIT)
    full, short = a.rule_texts("full"), a.rule_texts("short")
    assert "session core" in full and "session core" in short            # the core is in both
    assert len(short) < 0.6 * len(full) and "(short)" in short and "(short)" not in full
    assert adapter(tmp_path).rule_texts("short") == "" == adapter(tmp_path).rule_texts("full")


def test_the_rules_do_not_contradict_each_other():
    core, pb9, plan = text("docs/rules/SESSION_CORE.md"), text("docs/playbooks/PB9_GUARDRAILS.md"), \
        text("tools/guard/plan_new.py")
    for s in (core, pb9, plan):                                       # what may be filled in a scaffolded file list
        assert "SCOPE_REQUEST" in s and re.search(r"only (with )?(the )?(src/ )?files the (sprint )?(block|Deliverables) name", s) \
            or "only files the block names" in s, s[:60]
    for rel in (".kilo/rules/game-adapter.md", ".opencode/rules/game-adapter.md"):
        assert "run the checkpoint tool yourself" not in text(rel)
    hook = text("tools/hooks/precommit_check.py")
    assert "line endings" in hook and "AGENT_RULES §24" in hook and "AGENT_RULES §16" not in hook
    assert "Never normalize a whole file's line endings" in text("AGENT_RULES.md").split("## 24.")[1].split("## 27.")[0]


@pytest.mark.parametrize("tool", ["checkpoint", "done_check", "eol", "plan_new", "run"])
def test_a_printed_hint_runs_on_windows_and_linux(tool):
    s = text(f"tools/guard/{tool}.py")
    code = re.sub(r'""".*?"""', "", s, count=1, flags=re.S).split("def selftest")[0]
    assert "py -3" not in code and "tools\\\\guard" not in code
    assert "G.PY" in s or "python tools/guard/" in s


def test_done_check_is_called_as_the_kit_calls_it(tmp_path):
    a = adapter(tmp_path)
    assert a._done_check_cmd("T-1") == "py -3 tools\\guard\\done_check.py T-1"     # AnimalUprising's words
    (tmp_path / ".foundry").mkdir()
    (tmp_path / ".foundry" / "kit.lock").write_text("{}")
    assert a._done_check_cmd("T-1", ("GATE",)).startswith("python tools/guard/done_check.py T-1 ")
