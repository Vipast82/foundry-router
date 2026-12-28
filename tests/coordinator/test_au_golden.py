"""Golden AU outputs (Roblox game factory plan, section 5 item 7 and section 13).

Before the AnimalUprising adapter moved into the Roblox kit (projects/roblox/, v0.181.304),
these tests recorded what the AU adapter and its studio_gate runner produce on fixed inputs:
the implement, repair and closeout prompts, the review contract, the closeout duties, the
required checks and obligations, the session permissions, the hygiene and exempt paths, the
infra checks, the studio_gate `calls --dry-run` plans and the effective [animaluprising]
settings. The move must keep every one byte-identical, so AU's live sprints see no change.

The fixture is a `git clone --shared` of the AU repository at a pinned commit (read only,
never written). Skipped unless AU_REPO names a checkout that has the pinned commit.

Record again (only on purpose, never to make a red test green):
    AU_GOLDEN_RECORD=1 python -m pytest tests/coordinator/test_au_golden.py -n 0
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from foundry_coordinator.profile import load
from tests.coordinator.helpers import GIT_ENV

# v0.181.390: only the checkout AU_REPO names. These tests clone it and run its own guard
# tools; with no AU_REPO they found the game's working checkout on the machine by its usual
# path, where the game's sprints are at work.
AU = os.environ.get("AU_REPO") or "/nonexistent/animaluprising"
PIN = "5e57ad505ae708ce7471cf12d74041cd00a26dc2"      # AU master on 2026-12-13
_AU_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "foundry_coordinator", "projects",
                       "animaluprising")
PROFILE = os.path.join(_AU_DIR, "project.example.toml")
GOLDEN = os.path.join(os.path.dirname(__file__), "golden", "au_adapter_v303.json")
RECORD = os.environ.get("AU_GOLDEN_RECORD") == "1"

TASKS = ("UI-06a", "AS-C16", "WIRE-2", "VR-AS40")
PHASES = ("implement", "repair", "closeout", "review")


def _au_ok() -> bool:
    if not os.path.isfile(os.path.join(AU, "tools", "guard", "done_check.py")):
        return False
    r = subprocess.run(["git", "-C", AU, "cat-file", "-e", PIN], capture_output=True)
    return r.returncode == 0


pytestmark = pytest.mark.skipif(not _au_ok(), reason="AnimalUprising clone (pinned commit) "
                                                     "not available")


@pytest.fixture(scope="module")
def au_ws(tmp_path_factory):
    dst = tmp_path_factory.mktemp("au_golden") / "au"
    subprocess.run(["git", "clone", "-q", "--shared", "--no-checkout", AU, str(dst)],
                   check=True, env=GIT_ENV)
    # the big binary folders are never read by these outputs: leave them out (minutes saved)
    subprocess.run(["git", "-C", str(dst), "sparse-checkout", "set", "--no-cone", "/*",
                    "!/assets/", "!/place_backups/", "!/precode/"], check=True, env=GIT_ENV,
                   capture_output=True)
    subprocess.run(["git", "-C", str(dst), "checkout", "-q", "--detach", PIN], check=True,
                   env=GIT_ENV)
    return dst


def _norm(text: str, ws: str, state: str) -> str:
    for p in (ws, state):
        if not p:
            continue
        for form in (p, p.replace("\\", "/"), p.replace("/", "\\")):
            text = text.replace(form, "<WS>" if p == ws else "<STATE>")
    return text.replace(sys.executable, "<PY>")


def _adapter(tmp_path, ws, variant: str = ""):
    from foundry_coordinator.projects.animaluprising.adapter import AnimalUprisingAdapter
    p = load(PROFILE)
    p.workspace = str(ws)
    raw = p.raw
    if variant == "fast_lane":
        raw.setdefault("fast_lane", {}).update({"enabled": True, "tasks": ["UI-06a"]})
        p = _reload(p, raw, ws)
    elif variant == "studio_calls":
        raw.setdefault("studio_calls", {}).update({"enabled": True, "tasks": [], "tiers": ["A", "B"]})
        p = _reload(p, raw, ws)
    elif variant == "mcp_push":
        raw.setdefault("animaluprising", {})["studio_sync"] = "mcp_push"
        p = _reload(p, raw, ws)
    elif variant == "track":
        p.__dict__["track"] = "t1"
    state = tmp_path / ("state-" + (variant or "main"))
    state.mkdir(exist_ok=True)
    # v0.181.380: these four are sprints of AU's past. An earlier version started them, so they are
    # read as that version read them (plan_reading.py), and the recorded outputs stay what they were
    (state / "plans_read_before.json").write_text(json.dumps({"sprints": {p.id: list(TASKS)}}), encoding="utf-8")
    return AnimalUprisingAdapter(p, str(state)), str(state)


def _reload(p, raw, ws):
    """A profile with `raw` changed, through the real loader (a temp TOML)."""
    from foundry_coordinator.profile import from_raw
    q = from_raw(raw, p.path)
    q.workspace = str(ws)
    return q


def _ctx():
    return {"run_id": "run-1", "attempt": 2, "base": "0123456789abcdef0123",
            "assignment": {"affected_checks_to_rerun": ["done_check", "lune"]}}


def _collect(tmp_path, ws) -> dict:
    out: dict = {}
    for variant in ("", "fast_lane", "studio_calls", "mcp_push", "track"):
        a, state = _adapter(tmp_path, ws, variant)
        v = variant or "main"
        for t in TASKS:
            spec = a.describe(t)
            k = f"{v}/{t}"
            out[f"{k}/implement"] = _norm(a.implement_prompt(spec, _ctx()), str(ws), state)
            out[f"{k}/repair"] = _norm(a.repair_prompt(spec, ["finding one", "finding two"],
                                                       _ctx()), str(ws), state)
            out[f"{k}/closeout"] = _norm(a.closeout_prompt(spec, dict(_ctx(), retry_reason="x")),
                                         str(ws), state)
            if v in ("main", "track"):
                out[f"{k}/review_contract"] = a.review_contract(spec)
                out[f"{k}/closeout_duties"] = a.closeout_duties(spec)
                out[f"{k}/required_checks"] = json.loads(_norm(json.dumps(
                    a.required_checks(spec, "BUILD"), sort_keys=True, default=str), str(ws), state))
                out[f"{k}/obligations"] = json.loads(_norm(json.dumps(
                    a.obligations(spec), sort_keys=True, default=str), str(ws), state))
                for ph in PHASES:
                    out[f"{k}/perm/{ph}"] = a.session_permissions(spec, ph)
                out[f"{k}/gate_noncode"] = a.gate_noncode(spec)
                out[f"{k}/exempt_paths"] = a.exempt_paths(spec)
                out[f"{k}/intermediate_outputs"] = a.intermediate_outputs(spec)
                out[f"{k}/recovery_policy"] = a.recovery_policy(t)
        if v in ("main", "mcp_push"):
            out[f"{v}/infra_checks_default"] = a.infra_checks_default()
            out[f"{v}/studio_sync"] = a.studio_sync
    return out


def _dry_runs(ws) -> dict:
    from foundry_coordinator.projects.animaluprising import studio_gate as sg
    res = {}
    for name, args in (("calls-none", ["--suites", "S45", "--regression", "none"]),
                       ("calls-full", ["--suites", "", "--regression", "full", "--rerun", "all"]),
                       ("calls-subset", ["--suites", "S46", "--regression", "subset:ui",
                                         "--rerun", "all"])):
        lines: list = []
        rc = sg.main(["--repo", str(ws).replace("\\", "/"), "calls", "--sprint", "GOLD-1", *args,
                      "--dry-run"], out=lines.append)
        res[name] = {"rc": rc, "out": [_norm(str(x), str(ws), "") for x in lines]}
    res["constants"] = {"DEVICES": [list(d) for d in sg.DEVICES],
                        "RUN_LAST": sorted(sg.RUN_LAST), "MODULE": sg.MODULE}
    return res


def _settings() -> dict:
    p = load(PROFILE)
    return {"animaluprising": p.raw.get("animaluprising")}


def test_au_outputs_are_byte_identical(tmp_path, au_ws):
    got = {"adapter": _collect(tmp_path, au_ws), "studio_gate": _dry_runs(au_ws),
           "settings": _settings()}
    text = json.dumps(got, indent=1, sort_keys=True, ensure_ascii=False, default=str)
    if RECORD:
        os.makedirs(os.path.dirname(GOLDEN), exist_ok=True)
        with open(GOLDEN, "w", encoding="utf-8", newline="\n") as f:
            f.write(text + "\n")
        pytest.skip("recorded")
    with open(GOLDEN, encoding="utf-8") as f:
        want = json.load(f)
    got = json.loads(text)
    for part in ("adapter", "studio_gate", "settings"):
        for k in sorted(set(want[part]) | set(got[part])):
            assert got[part].get(k) == want[part].get(k), f"{part}/{k} changed"
