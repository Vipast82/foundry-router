"""foundry-client provision: the workstation's tools from install/components.toml.

  foundry-client provision                        what is installed (detect only)
  foundry-client provision --plan [--json]        what an install would do
  foundry-client provision --apply                install the chosen components
  foundry-client provision --apply --repair       install them again, even when they look fine
  foundry-client provision --uninstall            remove what Foundry installed of them
                                                  (anything else, system packages, Git,
                                                  Python and Roblox Studio stay and say why)
  foundry-client provision --dry-run ...          print the plan and run nothing
  foundry-client provision --check-pins           install/pins.env against the manifest

  --components default | all | a,b,c | default,-blender,+rojo
  --enrollment FILE   the enrolment answer: its coding_clients pick Kilo and/or OpenCode (B7)
  --game DIR          the game checkout (Rojo, selene and StyLua come from its rokit.toml)
  --machine-only / --user-only    only the machine-wide / only the per-user steps
  --force-remove a,b  --uninstall: remove these although Foundry did not install them (never
                      Git or Python on Windows, a system package, Roblox Studio or the game's
                      tools)
  --no-elevate        never start the elevated helper (machine steps then fail and say how)
  --json              JSON progress events, one per line
  --events FILE       also append them to FILE (the elevated helper's channel)

Machine-wide steps need administrator / root. Run as yourself: Windows asks once for
administrator rights for those steps only (a short elevated helper); Linux asks through pkexec on
a desktop, or prints the exact sudo line. Per-user steps never run elevated.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from . import elevate as EL
from .engine import ACTIONS, Context, default_selection, parse_selection
from .manifest import load_manifest, manifest_path, read_pins
from .runner import Runner

SYMBOL = {"ok": " ok ", "failed": "FAIL", "skipped": "skip", "warning": "warn",
          "waiting": "wait", "running": " .. "}


def _printer(as_json: bool, events_file: str = ""):
    # the elevated helper writes into the person's folder: never through a link (open_events)
    fh = EL.open_events(events_file) if events_file else None

    def emit(ev: dict) -> None:
        line = json.dumps(ev, sort_keys=True)
        if fh:
            fh.write(line + "\n")
            fh.flush()
        if as_json:
            print(line, flush=True)
            return
        if ev.get("type") == "plan":
            return
        if ev.get("type") == "done":
            print(("\nall steps done" if ev.get("state") == "ok" else
                   "\nsome steps failed: see the FAIL lines above"), flush=True)
            return
        if ev.get("type") == "note":
            print(f"[{SYMBOL.get(ev.get('state'), ' -- ')}] {ev.get('detail', '')}", flush=True)
            return
        if ev.get("state") == "running" and ev.get("action") == "download":
            print(f"        downloading {ev.get('detail', '')}", flush=True)
            return
        print(f"[{SYMBOL.get(ev.get('state'), ' -- ')}] {ev.get('label') or ev.get('component')}: "
              f"{ev.get('detail', '')}" + (" (elevated)" if ev.get("elevated") else ""),
              flush=True)
    return emit


def coding_clients_from(path: str) -> list:
    """The enrolment answer's coding clients (foundry_client.workstation.coding_clients)."""
    if not path:
        return []
    try:
        with open(path, encoding="utf-8-sig") as f:
            enr = json.load(f)
    except (OSError, ValueError):
        return []
    kinds = {str(k) for k in (enr.get("coding_clients") or []) if k in ("kilo", "opencode")}
    if enr.get("client_kind") in ("kilo", "opencode"):
        kinds.add(enr["client_kind"])
    return sorted(kinds) or ["kilo"]


def project_facts_from(path: str) -> dict:
    """The enrolment answer's studio_sync and asset_pipeline (v0.181.314)."""
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8-sig") as f:
            enr = json.load(f)
    except (OSError, ValueError):
        return {}
    from .engine import project_from
    return project_from(enr)


def _table(ctx: Context, ids: list) -> list[dict]:
    rows = []
    for cid in ids:
        c = ctx.m.components[cid]
        d = ctx.detect(cid)
        rows.append({"id": cid, "label": c.label, "state": d["state"], "version": d["version"],
                     "want": d["want"], "detail": d["detail"], "scope": c.scope(ctx.os)})
    return rows


def main(argv=None, runner=None, elevate=None) -> int:
    ap = argparse.ArgumentParser(prog="foundry-client provision", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--plan", nargs="?", const=True, default=None,
                    help="print the plan; with --apply/--uninstall: a plan file (the elevated "
                         "helper's)")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--uninstall", action="store_true")
    ap.add_argument("--repair", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--check-pins", action="store_true")
    ap.add_argument("--components", default="default")
    ap.add_argument("--enrollment", default="")
    ap.add_argument("--game", default="")
    ap.add_argument("--manifest", default="")
    ap.add_argument("--machine-only", action="store_true")
    ap.add_argument("--user-only", action="store_true")
    ap.add_argument("--force-remove", default="",
                    help="--uninstall: components removed although Foundry did not install them")
    ap.add_argument("--no-elevate", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--events", default="")
    ap.add_argument("--yes", action="store_true", help="accepted for scripts; nothing asks")
    a = ap.parse_args(argv)
    plan_file = a.plan if isinstance(a.plan, str) else ""
    try:
        m = load_manifest(a.manifest or None)
    except (OSError, ValueError) as e:
        print(f"error: cannot read the component manifest ({a.manifest or manifest_path()}): {e}",
              file=sys.stderr)
        return 2
    probs = m.validate()
    if a.check_pins:
        pins = os.path.join(os.path.dirname(m.path), "pins.env")
        probs += m.check_pins(read_pins(pins)) if os.path.isfile(pins) else [f"no {pins}"]
        print("\n".join(probs) if probs else f"ok: {m.path} and {pins} agree")
        return 1 if probs else 0
    if probs:
        print("error: install/components.toml: " + "; ".join(probs), file=sys.stderr)
        return 2
    r = runner or Runner()
    try:
        emit = _printer(a.json, a.events)
    except OSError as e:
        print(f"error: the events file {a.events}: {e}", file=sys.stderr)
        return 2
    action = "uninstall" if a.uninstall else "repair" if a.repair else "install"
    game = a.game
    if plan_file:                      # the elevated helper: ids and action from the file only
        with open(plan_file, encoding="utf-8") as f:
            pf = json.load(f)
        ids = [i for i in pf.get("components") or [] if i in m.components]
        action = pf.get("action") if pf.get("action") in ACTIONS else action
        game = game or str(pf.get("game") or "")
        force = [i for i in pf.get("force") or [] if i in ids]
    else:
        try:
            ids = parse_selection(m, r.os, a.components, coding_clients_from(a.enrollment),
                                  project_facts_from(a.enrollment))
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        force = [w.strip() for w in a.force_remove.split(",") if w.strip()]
        bad = [w for w in force if w not in m.components]
        if bad:
            print(f"error: --force-remove: no component {', '.join(bad)}", file=sys.stderr)
            return 2
        if force and not a.uninstall:
            print("error: --force-remove goes with --uninstall", file=sys.stderr)
            return 2
        ids += [w for w in force if w not in ids]
    ctx = Context(m, r, game=game, emit=emit)
    try:
        if not (a.apply or a.uninstall) or a.dry_run or a.plan is True:
            if not (a.apply or a.uninstall or a.plan):
                rows = _table(ctx, [i for i in m.ids() if m.components[i].recipe(r.os)])
                if a.json:
                    print(json.dumps({"os": r.os, "components": rows,
                                      "default": default_selection(
                                          m, r.os, coding_clients_from(a.enrollment) or None,
                                          project_facts_from(a.enrollment))}, indent=1))
                else:
                    for row in rows:
                        v = row["version"] or ""
                        print(f"{row['state']:<14} {row['label']:<22} {v:<12} {row['detail']}")
                return 0
            plan = ctx.plan(ids, action, force=force)
            if a.json:
                print(json.dumps(plan, indent=1, default=str))
            else:
                print(f"plan: {action} on {r.os}" + (" (dry run: nothing runs)" if a.dry_run else ""))
                for s in plan["steps"]:
                    flag = " [administrator]" if s["elevated"] and s["action"] in ACTIONS else ""
                    print(f"  {s['action']:<9} {s['label']:<22} {s['detail']}{flag}")
                for w in plan["warnings"]:
                    print(f"  ! {w}")
            return 0
        plan = ctx.plan(ids, action, force=force)
        if r.is_admin() and not a.machine_only and r.os == "windows" and any(
                s["scope"] == "user" and s["action"] in ACTIONS for s in plan["steps"]):
            emit({"type": "note", "state": "warning", "component": "", "action": action,
                  "detail": f"running elevated: the per-user steps install for the account "
                            f"{r.env('USERNAME') or 'in use'} (run this without 'Run as "
                            f"administrator' to install them for yourself)"})
        lift = None
        if not a.no_elevate and not a.machine_only:
            lift = elevate or (lambda ids_, act, force=(): EL.run_elevated(
                ids_, act, emit, game=game, os_name=r.os, force=force))
        res = ctx.apply(plan, machine_only=a.machine_only, user_only=a.user_only, elevate=lift)
        return 0 if res["ok"] else 1
    finally:
        r.cleanup() if hasattr(r, "cleanup") else None
