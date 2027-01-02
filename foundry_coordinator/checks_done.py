"""Checks first, part 4: "done" asks for the agreed checks (docs/plans/CHECKS_FIRST_PLAN.md).

Before a sprint is built its checks are agreed (checks_first.py), and the building session is
held to their text (checks_lock.py). This module asks how they came out:

* Each point of the acceptance list that an agreed check names needs that check's PASS at the
  commit under review. Missing, failed, or passed at another commit is not a pass.
* A point no agreed check names stays with the reviewer, who is told so.

`[automation] checks_first`: `off`: nothing here runs. `trial`: the outcome is written down and
shown as an observation; nothing is held back and nobody is told. `on`: it is one required row of
the sprint's verification (`coordinator.checks_done`), and the reviewer is told which checks were
agreed and how they came out.

The setting is read each time, so it also holds for a sprint whose checks were agreed before it
was switched on. What is asked for comes from the record of the agreement, never from the plan or
the files as they are now: a session that shortens its plan's list shortens nothing here. A review
counts only together with an outcome that was written down for the very commit it read
(`unsettled`): a repair after the review, or a later change, brings the sprint back to its checks.

**Where the outcome comes from.** The adapter says it (`checks_outcomes`), from the checks it has
just run at this commit. A file it does not know is decided by `[automation] checks_first_command`,
which must succeed now. Nothing of both: the check cannot be run.

**A check that cannot be run** (no runner, no answer in time, no readable result) is never taken
for a pass, and no session can settle it. The owner is asked, once per list of such points: the
review judges them, or the sprint waits. No model answers that, and no timeout.

**A sprint on a parallel track** has no Studio. What only Studio can show is written down as owed,
and the track's merge is not finished before it is shown there (`merge_holds`).
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Optional

from . import checks_first as CF
from . import checks_lock as CL
from . import states as S
from .adapters.base import FAIL, PASS, UNKNOWN, VerificationResult
from .profile import matches_any

ROW = "coordinator.checks_done"
DONE = "done"                            # in the sprint's checks_first record
OWED = "OWED"                            # only the merge's Studio run can show it
UNSEEN = "NOT RUN"                       # trial: the project's command is not run for it
SILENT = "SILENT"                        # its file is green, but nothing shows this point: for the reviewer
BG_KIND = "checks-done"                  # the background run of checks_first_command
BLOCK = "checks_done"                    # what an owner's decision of this module blocks
REVIEW, WAIT = "review", "wait"          # the owner's two answers
CLS = "agreed_checks_wait"               # the stop of a sprint that waits for the owner: no retry, no Lead
NO_WAY = "nothing in this project can run it ([automation] checks_first_command is empty)"
WHY_CHARS, POINTS_SAID, LOOKS = 220, 12, 8
ADDED_CHARS = 6000                       # of the lines added to agreed files, in the reviewer's packet


# ---------------------------------------------------------------------------- what is asked for

def _files(st: dict) -> dict:
    files = st.get("files")
    return dict(files) if st.get("stage") in ("agreed", CF.CHANGING) and isinstance(files, dict) else {}


def applies(P, t: dict) -> str:
    """"on", "trial", or "" (the setting is off, or the sprint has no agreed checks)."""
    how = CF.mode(P)
    return how if how != "off" and _files(CF.state(t)) else ""


def key_of(st: dict) -> str:
    """This agreement: another list, another text or an agreed change is another one, and so is the
    same one after the sprint was opened again."""
    import json
    body = json.dumps([st.get("commit"), _files(st), st.get("file_commits"), st.get("index"),
                       st.get("labels")] + ([st["round"]] if st.get("round") else []), sort_keys=True, default=str)
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def _word(label: str):
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(label) + r"(?![A-Za-z0-9])")


def _code(path: str, text: str) -> str:
    """The text without its comments, where the language's comments are known."""
    if path.endswith((".lua", ".luau")):
        from .projects.roblox.studio_gate import strip_luau_comments
        return strip_luau_comments(text)
    if path.endswith((".py", ".sh", ".toml", ".yml", ".yaml")):
        return re.sub(r"(?m)^[ \t]*#.*$", "", text)
    if path.endswith((".js", ".ts", ".tsx", ".jsx", ".cs", ".go", ".rs", ".java", ".c", ".cpp")):
        return re.sub(r"(?m)^[ \t]*//.*$", "", text)
    return text


def _agreed_text(P, st: dict, path: str, sha: str, head: str) -> Optional[str]:
    """What the agreement added to this file, as agreed. None: it cannot be read any more."""
    at = CL.commit_of(st, path)
    for rev in (at, head):
        whole = P.ws.show_at(rev, path) if rev else None
        if whole is not None and CF._sha(whole) == sha:
            try:
                return CF._added(P, st, rev, path) if rev == at else whole
            except Exception:                                     # noqa: BLE001 (its start is gone)
                return whole
    return None


def points(P, st: dict, head: str) -> tuple:
    """([(label, {file: named in its code})], the files whose agreed text cannot be read). A
    label that stands in the code of one agreed file and only in a comment of another is checked
    by the first. The test index is a list of checks, not a check."""
    texts, lost = {}, []
    for path, sha in sorted(_files(st).items()):
        if CL._rows(P, path, "") is not None:
            continue
        text = _agreed_text(P, st, path, sha, head)
        if text is None:
            lost.append(path)
        else:
            texts[path] = (text, _code(path, text))
    out = []
    for lab in [str(x) for x in st.get("labels") or []]:
        w = _word(lab)
        hit = {p: True for p, (_, code) in texts.items() if w.search(code)} \
            or {p: False for p, (text, _) in texts.items() if w.search(text)}
        out.append((lab, hit))
    return out, lost


# ---------------------------------------------------------------------------- how they came out

def _command(P) -> list:
    from .automation import get
    try:
        return [str(x) for x in (get(P, "checks_first_command") or [])]
    except (KeyError, TypeError):
        return []


def _run_command(c, P, tid: str, head: str):
    """`[automation] checks_first_command` at the commit under review: exit code 0 is a pass."""
    import subprocess
    import sys

    from . import procjob
    argv = _command(P)
    no = lambda why: VerificationResult(ROW + "_command", UNKNOWN, False, "", why[:300], head)   # noqa: E731
    if str(getattr(P.profile, "__dict__", {}).get("lane_host") or ""):
        return no("the checkout is on a slot: the check command was not run there")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", tid):
        return no("the sprint's id cannot be given to a command")
    cmd = [x.replace("{python}", sys.executable).replace("{task}", tid) for x in argv]
    try:
        with CF.command_files(c, P, tid, argv, f"at {head[:12]}"):
            r = procjob.run(cmd, cwd=P.profile.workspace, stdout=subprocess.DEVNULL, env=CF.command_env(),
                            stderr=subprocess.DEVNULL, timeout=CF.COMMAND_S)
    except subprocess.TimeoutExpired:
        return no(f"the check command did not end in {CF.COMMAND_S // 60} minutes")
    except OSError as e:
        return no(f"the check command could not be started ({type(e).__name__})")
    if P.ws.head() != head:
        return no("the commit changed while the check command ran")
    return VerificationResult(ROW + "_command", PASS if r.returncode == 0 else FAIL, False, "",
                              f"the project's check command ended with {r.returncode}", head)


# ---- files the command left in the checkout (checks_first.command_files names them)

LEFT_STOP = "checks_left"
DIRTY_ROWS = {"clean", "unrelated_preserved"}


def running(c, P, t: dict, head: str) -> bool:
    """The command works in the checkout right now: what lies there is not looked at before it ended."""
    return CF.KEY in (t.get("data") or {}) and any(
        x["key"] == (P.id, t["task_id"], BG_KIND, head) for x in c.bg_checks.running())


def settled_left(c, P, t: dict, touched: list, dirty: list, baseline: dict) -> set:
    """Of the files that are not as they were when the session began (`baseline`: their hashes then): those
    that held only what the check command left there, and that git does not see as uncommitted any more (the
    owner had git ignore them, or took them away). Nobody's work is lost with them."""
    if not touched or CF.KEY not in (t.get("data") or {}) or CF.mode(P) == "off":
        return set()
    rec, seen = CF._left(c, P, t["task_id"]).get("files") or {}, {str(p).replace("\\", "/") for _, p in dirty}
    return {p for p in touched if (q := str(p).replace("\\", "/")) in rec and q not in seen
            and not rec[q]["somebody"] and baseline.get(p) in rec[q]["left"]}


def dirty_found(c, P, t: dict, paths: list) -> str:
    """Keeps which files the coordinator's own look at the checkout objected to; the words about
    those that the check command left ("" when it left none)."""
    key = (P.id, t["task_id"])
    c.__dict__.setdefault("_dirty_found", {})[key] = {str(p).replace("\\", "/") for p in paths}
    if CF.KEY not in (t.get("data") or {}) or CF.mode(P) == "off":
        return ""
    mine = sorted(CF.left(c, P, t["task_id"], c._dirty_found[key]))
    return (f". Left or changed by the project's check command, not by a session: {CF.left_named(mine)}. Leave "
            "those as they are and do not commit them; the owner is told") if mine else ""


def stands_on_left(c, P, t: dict, spec, head: str, results: list) -> bool:
    """Nothing but files of the project's check command makes the checkout unclean: the sprint waits
    for the owner. A session could only remove them until the next run, and would cost a try."""
    pid, tid = P.id, t["task_id"]
    if CF.KEY not in (t.get("data") or {}) or CF.mode(P) == "off" or not CF._left(c, P, tid):
        return False
    now = c._generic_checks(P, t, spec, head, phase="verify")      # as it is since the command ended
    names = {r.check for r in now}
    last = lambda r: r.check.rsplit(".", 1)[-1]                    # noqa: E731
    bad = [r for r in now + [r for r in results if r.check not in names] if r.required and r.result == FAIL]
    found = (c.__dict__.get("_dirty_found") or {}).get((pid, tid)) or set()
    if not {last(r) for r in bad} & DIRTY_ROWS or {last(r) for r in bad} - DIRTY_ROWS - {"repair_changed"} \
            or not found or found - CF.left(c, P, tid, found):
        return False
    vid = c.store.save_verification(pid, tid, head, "verify", now + [r for r in results if r.check not in names])
    c._discard_early_review(P, t, head, "the check command left files in the checkout")
    text = CF.left_text(c, P, tid, sorted(found))
    c.store.release(pid, tid)
    data = {**((c.store.task(pid, tid) or {}).get("data") or {}), "blocker_class": CLS,
            LEFT_STOP: at_stop(c, P, tid, sorted(found))}
    data[CF.KEY] = CF.count_stop(data.get(CF.KEY) or {}, sorted(found))
    c.store.transition(pid, tid, S.BLOCKED, {"verification_id": vid, "blocker": text, "blocker_class": CLS},
                       blocker=text, verification_id=vid, head_sha=head, data=data, next_action="waits for the owner")
    return True


def at_stop(c, P, tid: str, files: list) -> dict:
    """How the checkout is when a sprint stops for such `files`: every uncommitted file, the commit, and how
    many sessions the sprint had (after_stop compares)."""
    return {"named": list(files), "files": {str(p).replace("\\", "/"): P.ws.file_hash(p) for _, p in P.ws.status()},
            "head": P.ws.head(), "sessions": len(c.store.sessions(P.id, tid))}


def after_stop(c, P, t: dict) -> dict:
    """What the sprint's data gets after such a stop. No session of it ran since, so what changed outside its own
    files is the owner's doing: no session is blamed for it, and one that changes it later is. That is an
    uncommitted file as well as a commit made by hand. A file he left as it was still counts: the same stop again."""
    from . import bookkeeping as BK
    data = t.get("data") or {}
    was, base = data.get(LEFT_STOP), dict(data.get("baseline_dirty") or {})
    if not isinstance(was, dict):
        return {}
    spec, calm = P.adapter.describe(t["task_id"]), len(c.store.sessions(P.id, t["task_id"])) == was.get("sessions")
    its = [*spec.scope, *CF.own_files(P, t, spec), *_files(CF.state(t)),
           *(str(g["path"]) for g in data.get("scope_grants") or [] if g.get("path"))]
    theirs = lambda p: calm and not matches_any(p, its)            # noqa: E731
    then, dirty = was.get("files") or {}, {str(p).replace("\\", "/") for _, p in P.ws.status()}
    for p in {*then, *dirty}:
        if p not in was.get("named", ()) and not theirs(p):
            continue
        now = P.ws.file_hash(p)
        if p not in dirty:
            base.pop(p, None)
        elif now != then.get(p):
            base[p] = now
    made, at, head = list(data.get(BK.OWNER_KEY) or []), str(was.get("head") or ""), P.ws.head()
    if calm and at and at != head and P.ws.is_ancestor(at, head):
        # a merge counts as before: what was changed in it is in no list of files
        single = set(P.ws.run("rev-list", "--no-merges", f"{at}..{head}", "--").split())
        made += [sha for sha, files in reversed(P.ws.commit_files(at, head)) if sha in single and sha not in made
                 and all(theirs(f.replace("\\", "/")) for f in files)]
    return {"baseline_dirty": base, **({BK.OWNER_KEY: made[-BK.MAX_KEPT:]} if made else {})}


def start_after_stop(c, P, t: dict) -> dict:
    """The sprint as its next session starts from it, where it stood at such a stop before."""
    if not (t.get("data") or {}).get(LEFT_STOP):
        return t
    try:
        c.store.merge_data(P.id, t["task_id"], **after_stop(c, P, t))
    except Exception:
        c.store.release(P.id, t["task_id"])                        # no lock is held across ticks
        raise
    return c.store.task(P.id, t["task_id"])


RUNNER_FILES = ("package.json", "Makefile", "makefile", "justfile", "conftest.py", "pytest.ini", "pyproject.toml",
                "tox.ini", "setup.cfg", "noxfile.py", "Cargo.toml", "build.gradle")


def _behind(P, tid: str, st: dict, head: str, by_command: bool, by_adapter: list) -> list:
    """Files that run the agreed checks and changed since the agreement: what the project's command
    names, what those files name, a test runner's usual settings, and what the adapter says. They
    are not locked; the reviewer is told, because a check whose runner changed may test something else."""
    changed = [f for f in CF._changed(P, {"base": st.get("commit")}, head) if f not in _files(st)] \
        if st.get("commit") else []
    if not changed:
        return []
    fn = getattr(P.adapter, "checks_behind", None)
    ends = [str(x) for x in fn(by_adapter) or []] if callable(fn) and by_adapter else []
    out = {f for f in changed if f in ends or f.startswith(tuple(x for x in ends if x.endswith("/")) or "\0")}
    if by_command:
        norm = lambda x: re.sub(r"^(?:\./)+", "", x.replace("{task}", tid).replace("\\", "/")).rstrip("/")   # noqa: E731
        said = {norm(x) for x in _command(P)} - {"", "."}
        said |= {x.replace(".", "/") + end for x in said if re.fullmatch(r"[A-Za-z_][\w.]*", x)
                 for end in (".py", "/__main__.py")}            # python -m tests.run
        runs = [f for f in list(said) + list(RUNNER_FILES) if P.ws.show_at(head, f) is not None]
        text = "\n".join([" ".join(_command(P)).replace("{task}", tid)] + [
            P.ws.show_at(head, f) or "" for f in runs]).replace("\\", "/")
        words = {norm(x) for x in re.findall(r"[\w./-]+", text)}
        loads = {w for x in text.splitlines() if re.search(r"\b(?:import|from|require|source|include)\b", x)
                 for w in re.findall(r"\w+", x)}
        for f in changed:
            name, dotted = f.rsplit("/", 1)[-1], re.sub(r"\.py$", "", f).replace("/", ".")
            if f in said or f in runs or f in words or dotted in words or (name in words and name != "__init__.py") \
                    or name.split(".")[0] in loads or any(f.startswith(x + "/") for x in said):
                out.add(f)
    return sorted(out)


def _not_on_disk(P, st: dict, head: str) -> list:
    """The agreed files whose text on disk is not the committed one (git can be told not to
    look): what was run is then not what is reviewed."""
    out = []
    for path in sorted(_files(st)):
        try:
            disk = P.ws.read(path)
            disk = disk.decode("utf-8", "replace") if isinstance(disk, (bytes, bytearray)) else disk
        except Exception:                                         # noqa: BLE001
            disk = None
        now = P.ws.show_at(head, path)
        if now is not None and (disk is None or CF._sha(disk) != CF._sha(now)):
            out.append(path)
    return out


def _adapter(P, spec, head: str, want: dict, results: list, track: bool, run_as: str = "") -> dict:
    """{(file, label): (result, why[, the commit a pass was carried over from])} from the
    project's adapter; {} where it knows nothing."""
    fn = getattr(P.adapter, "checks_outcomes", None)
    if not callable(fn) or not want:
        return {}
    got = fn(spec, head, want, results, track=track, **({"run_as": run_as} if run_as else {})) or {}
    return {k: v for k, v in got.items() if isinstance(v, tuple) and len(v) in (2, 3)}


def look(c, P, t: dict, spec, head: str, results: list, how: str, red: bool = False) -> Optional[dict]:
    """The outcome of this sprint's agreed checks at `head`. None: the project's command runs.
    `red`: another required check failed, so the sprint goes back whatever the command says."""
    st = CF.state(t)
    pts, lost = points(P, st, head)
    want: dict = {}                      # {file: {label: named in its code}}
    for lab, hit in pts:
        for path, in_code in hit.items():
            want.setdefault(path, {})[lab] = in_code
    hidden = _not_on_disk(P, st, head)
    track = bool(c.tracks.studio_less(P))
    got = _adapter(P, spec, head, want, results, track)
    rest = [p for p in want if any((p, lab) not in got for lab in want[p])]
    more = getattr(P.adapter, "checks_missing_run", None)
    more = more(spec, head, sorted(want), results) if callable(more) else None
    todo = ([more] if more else []) + ([lambda: [_run_command(c, P, spec.task_id, head)]] if rest and _command(P) else [])
    ran = None
    if todo and how == "on" and not red:
        # always run anew: nobody can say what a command's checks cover, so no pass of it is carried over
        ran = c._bg_checks(P, t, BG_KIND, head, lambda: [r for fn in todo for r in fn()])
        if ran is None:
            return None
        if more:
            got = _adapter(P, spec, head, want, list(results) + ran, track)
    elif more:
        got = {k: v if v[0] != UNKNOWN else (UNSEEN, "its run is not made " + (
            "for the trial" if how == "trial" else "while other checks fail")) for k, v in got.items()}
    if rest:
        if not _command(P):
            r = VerificationResult(ROW, UNKNOWN, False, "", NO_WAY, head)
        elif ran is None:
            r = VerificationResult(ROW, UNSEEN, False, "", "the project's check command is not run "
                                   + ("for the trial" if how == "trial" else "while other checks fail"), head)
        else:
            r = next((x for x in ran if x.check == ROW + "_command"), None) or next(
                (x for x in ran if x.result != PASS), None) or VerificationResult(
                    ROW, UNKNOWN, False, "", "the check command gave no result", head)
        for p in rest:
            for lab, in_code in want[p].items():
                got.setdefault((p, lab), (r.result, r.detail) if in_code or r.result != PASS else
                               (SILENT, "the check command passed, but the point is only named in a comment"))
    out, none, why_none = [], [], {}
    for lab, hit in pts:
        if not hit:
            # with an agreed file that cannot be read, nobody can say this point has no check
            (out.append({"label": lab, "result": UNKNOWN, "files": lost[:4], "why":
                         "the agreed text cannot be read any more"}) if lost else none.append(lab))
            continue
        each = {p: got.get((p, lab)) or (UNKNOWN, "it gave no result") for p in hit}
        for p in hit:
            if p in hidden and each[p][0] in (PASS, OWED, SILENT):
                each[p] = (FAIL, "the file in the checkout is not the committed one")
        res = next((r for r in (FAIL, UNKNOWN, UNSEEN, OWED) if any(v[0] == r for v in each.values())), PASS)
        if any(v[0] not in (PASS, FAIL, UNKNOWN, UNSEEN, OWED, SILENT) for v in each.values()):
            res = UNKNOWN
        if res == PASS and not any(v[0] == PASS for v in each.values()):
            none.append(lab)             # green, but no line of it says so: the reviewer judges it
            why_none[lab] = "; ".join(f"{p}: {v[1]}" for p, v in each.items())[:WHY_CHARS]
            continue
        bad = [p for p, v in each.items() if v[0] != PASS] if res != PASS else sorted(hit)
        why = "; ".join(f"{p}: {each[p][1]}" for p in bad if each[p][1])[:WHY_CHARS * 2]
        no_way = res == UNKNOWN and all(v[1] == NO_WAY for v in each.values() if v[0] == UNKNOWN)
        out.append({"label": lab, "result": res, "files": sorted(hit)[:6], "why": why,
                    **({"no_way": True} if no_way else {}),
                    **({"from": src} if res == PASS and (src := _source(each)) else {}),
                    **({"owed": [p for p, v in each.items() if v[0] == OWED][:6]} if res == OWED else {})})
    now = CF._sha("\n".join(f"{lab}: {text}" for lab, text in CF.lines(P, spec)))
    more = []
    for path, sha in sorted(_files(st).items()):
        text = P.ws.show_at(head, path)
        if text is not None and CF._sha(text) != sha and CL._rows(P, path, "") is None:
            more.append(path)
    behind = _behind(P, spec.task_id, st, head, bool(rest and _command(P)), [p for p in want if p not in rest])
    return {"commit": head, "at": c.clock(), "key": key_of(st), "mode": how, "points": out,
            "none": none, **({"none_why": why_none} if why_none else {}), "result": _sum(out), **({"added": more[:6]} if more else {}),
            **({"behind": behind[:12]} if behind else {}),
            **({"plan_changed": True} if st.get("accept") and now != st["accept"] else {})}


def _source(each: dict) -> str:
    """The commit a pass was carried over from ("" = the check ran here)."""
    return next((str(v[2])[:12] for v in each.values() if v[0] == PASS and len(v) > 2 and v[2]), "")


def _sum(pts: list) -> str:
    """The worst of them. Points the owner gave to the review do not count."""
    res = [p["result"] for p in pts if not p.get("waived")]
    return next((r for r in (FAIL, UNKNOWN, UNSEEN, OWED) if r in res), PASS)


def _save(c, P, t: dict, got: dict) -> None:
    pid, tid = P.id, t["task_id"]
    st = CF._now(c, P, tid)
    old = st.get(DONE) or {}
    short = [p["label"] for p in got["points"] if p["result"] in (FAIL, UNKNOWN) and not p.get("waived")]
    looks = [x for x in old.get("looks") or [] if x.get("commit") != got["commit"]]
    looks.append({"commit": got["commit"], "result": got["result"], "short": short[:20]})
    new = {**got, "looks": looks[-LOOKS:], "held": bool(old.get("held") or short),
           **({"parked": old["parked"]} if old.get("parked") else {})}
    c.store.merge_data(pid, tid, **{CF.KEY: {**st, DONE: new}})
    last = (old.get("looks") or [{}])[-1]
    if (last.get("commit"), last.get("result"), last.get("short")) != (got["commit"], got["result"], short[:20]):
        c.store.event(pid, tid, "checks_done", detail={
            "mode": got["mode"], "commit": got["commit"][:12], "result": got["result"],
            "without_a_pass": short[:20], "points": len(got["points"]), "for_the_review": got["none"][:20]})


def rows(c, P, t: dict, spec, head: str, results: list) -> Optional[list]:
    """For the sprint's verification: [] = nothing asked (off, no agreed checks, a trial, or work
    that is not finished yet), one required row when the rule is on, None while the project's own
    command runs."""
    how = applies(P, t)
    if not how:
        return []
    bad = [r for r in results if r.required and r.result == FAIL]
    if any(r.check.rsplit(".", 1)[-1] == "plan_steps" for r in bad):
        return []                        # the build goes on by its plan: nobody says it is done
    try:
        got = look(c, P, t, spec, head, results, how, red=bool(bad))
        if got is None:
            return None
        _waive(c, P, t["task_id"], got)
        _save(c, P, t, got)
    except Exception as e:                                        # noqa: BLE001
        c.store.event(P.id, t["task_id"], "warning", detail={BLOCK: f"{type(e).__name__}: {e}"[:300]})
        if how != "on":
            return []                                             # a trial holds nothing back
        return [VerificationResult(ROW, UNKNOWN, True, "", "the agreed checks could not be looked "
                                   f"at ({type(e).__name__}); that is not a pass", head)]
    if how != "on":
        return []
    return [VerificationResult(ROW, FAIL if got["result"] == FAIL else
                               UNKNOWN if got["result"] in (UNKNOWN, UNSEEN) else PASS, True, "",
                               _say(got), head)]


# While the project's command runs, the verification's other results are kept: they would be
# made again on every tick (a finished background run is forgotten when it was read), beside the
# command and in the same checkout.

def _visit(c, P, t: dict, head: str) -> tuple:
    """This stay in VERIFYING: another commit, or the sprint having been elsewhere, is another one."""
    return head, len(c.store.history(P.id, t["task_id"]))


def keep_results(c, P, t: dict, head: str, results: list) -> None:
    c.__dict__.setdefault("_agreed_kept", {})[(P.id, t["task_id"])] = (_visit(c, P, t, head), list(results))


def kept(c, P, t: dict, head: str) -> Optional[list]:
    """What `keep_results` kept for this stay (None = nothing). Taken out: the caller uses it."""
    if (P.id, t["task_id"]) not in c.__dict__.get("_agreed_kept", {}):
        return None
    visit, results = c.__dict__["_agreed_kept"].pop((P.id, t["task_id"]))
    return list(results) if visit == _visit(c, P, t, head) else None


def _names(pts: list) -> str:
    if len(pts) > 1 and len({p["why"] for p in pts}) == 1 and pts[0]["why"]:
        return ", ".join(p["label"] for p in pts) + f" ({pts[0]['why'][:WHY_CHARS]})"
    return "; ".join(f"{p['label']} ({p['why'][:WHY_CHARS] or ', '.join(p['files'][:2])})"
                     for p in pts[:POINTS_SAID]) + (f"; and {len(pts) - POINTS_SAID} more"
                                                    if len(pts) > POINTS_SAID else "")


def _say(got: dict) -> str:
    pts = [p for p in got["points"] if not p.get("waived")]
    fail, unk = [p for p in pts if p["result"] == FAIL], [p for p in pts if p["result"] == UNKNOWN]
    later = [p for p in pts if p["result"] == UNSEEN]
    owed = [p for p in pts if p["result"] == OWED]
    if fail:
        return ("agreed checks have no pass at this commit: " + _names(fail)
                + (". These could not be run: " + _names(unk) if unk else "")
                + ". Build so that they pass, and have them run at the commit you hand in. The checks stay as "
                "agreed; if one of them is wrong, do not work around it: end your turn with a "
                f"{CL.FENCE} block.")
    if unk:
        return ("agreed checks could not be run, and that is not a pass: " + _names(unk)
                + ". No session can settle that: the owner decides")
    if later:
        return ("agreed checks were not run yet, and that is not a pass: they are run when the other "
                "checks pass: " + ", ".join(p["label"] for p in later[:POINTS_SAID]))
    if not got["points"]:
        return "no point of the acceptance list has an agreed check: the review judges them all"
    return (f"{len(pts) - len(owed)} of {len(pts)} points with an agreed check passed at this commit"
            + (f"; {len(owed)} wait for the merge's Studio run" if owed else ""))


# ---------------------------------------------------------------------------- the review

def _for_review(got: dict) -> str:
    """What the reviewer has to judge here because no agreed check settles it, as a hash ("" =
    nothing): points without a check, points the owner left to the review, and what changed about the
    checks themselves. An approval that was given without being told this does not stand for it."""
    import json
    what = [sorted(got.get("none") or []), sorted([p["label"], _reason(p)] for p in got.get("points") or []
                                                  if p.get("waived")),
            sorted(got.get("added") or []), sorted(got.get("behind") or []), bool(got.get("plan_changed"))]
    return CF._sha(json.dumps(what))[:16] if any(what) else ""


def _outcome(P, t: dict, head: str) -> dict:
    """The outcome written down for this very commit and agreement, with the rule on; else {}."""
    if applies(P, t) != "on":
        return {}
    st = CF.state(t)
    got = st.get(DONE) or {}
    return got if got.get("commit") == head and got.get("key") == key_of(st) else {}


def judge_key(P, t: dict, head: str) -> str:
    """Kept with a review's packet: which of these points it was told about."""
    return _for_review(_outcome(P, t, head))


def told(P, t: dict, head: str, rev: dict) -> bool:
    """May this earlier review of `head` be used again? Not an approval that was not told what
    the agreed checks leave to it."""
    need = judge_key(P, t, head)
    return not need or rev.get("verdict") != "APPROVED" or _packet_key(rev) == need


def _packet_key(rev: dict) -> str:
    return str(((rev.get("result") or {}).get("packet") or {}).get("agreed") or "")


def left_to_review(P, t: dict, head: str) -> bool:
    """The owner gave points to the review: it is then made, also where the project asks for none."""
    return any(p.get("waived") for p in _outcome(P, t, head).get("points") or [])


def approved(c, P, t: dict, rev: dict) -> None:
    """The review that approves the sprint was told these points: written down with the outcome."""
    t = c.store.task(P.id, t["task_id"]) or t
    need = judge_key(P, t, rev["reviewed_sha"])
    if need and _packet_key(rev) == need:
        st = CF.state(t)
        c.store.merge_data(P.id, t["task_id"], **{CF.KEY: {**st, DONE: {
            **st[DONE], "judged": [rev["reviewed_sha"], need]}}})


def unsettled(P, t: dict, reviewed: str, head: str) -> str:
    """Why the review of `reviewed` is not enough to go on ("" = it is): with the rule on, the
    outcome of the agreed checks must be written down for that very commit and this very
    agreement, with nothing missing; and the agreed files are still the ones it read."""
    if applies(P, t) != "on":
        return ""
    st = CF.state(t)
    got = st.get(DONE) or {}
    if got.get("commit") != reviewed or got.get("key") != key_of(st):
        return f"the agreed checks have no outcome at the reviewed commit {str(reviewed)[:12]}"
    if got.get("result") not in (PASS, OWED):
        return "agreed checks have no pass at the reviewed commit"
    need = _for_review(got)
    if need and got.get("judged") != [reviewed, need] and (
            any(p.get("waived") for p in got["points"]) or not str(t.get("review_id") or "").startswith("policy:")):
        return "the review was not told which points the agreed checks leave to it"
    if head != reviewed:
        moved = [p for p in _files(st) if P.ws.show_at(head, p) != P.ws.show_at(reviewed, p)]
        if moved:
            return "agreed check files changed after the review: " + ", ".join(sorted(moved)[:4])
    return ""


def review_note(P, t: dict, head: str) -> str:
    """What the reviewer is told ("" when the rule is not on for this sprint)."""
    if applies(P, t) != "on":
        return ""
    st = CF.state(t)
    got = st.get(DONE) or {}
    if got.get("commit") != head or got.get("key") != key_of(st):
        return ""
    of = lambda r: [p for p in got["points"] if p["result"] == r and not p.get("waived")]  # noqa: E731
    out = [f"this sprint's checks were agreed before the build (commit {str(st.get('commit') or '')[:12]}) "
           + (f"and run at {head[:12]}" if not got.get("merged") else
              "and it was reviewed before; now its track is merged, and what only Studio can show was asked "
              f"at {head[:12]}")]
    if of(PASS):
        out.append("passed: " + "; ".join(f"{p['label']} ({', '.join(p['files'][:2])}" + (
            f", carried over from {p['from']}" if p.get("from") else "") + ")" for p in of(PASS)[:CF.LINES_MAX]))
    if of(OWED):
        out.append("left to the Studio run of the merge, do not ask for them here: "
                   + ", ".join(p["label"] for p in of(OWED)))
    if got.get("none"):
        why = got.get("none_why") or {}
        bare = [x for x in got["none"] if x not in why]
        if bare:
            out.append("no agreed check, yours to judge: " + ", ".join(bare))
        if why:
            out.append("the agreed check is green but does not show these points, yours to judge: "
                       + "; ".join(f"{k} ({v})" for k, v in list(why.items())[:CF.LINES_MAX]))
    shy = [p for p in got["points"] if p.get("silent")]
    if shy:
        out.append("the agreed check is green but does not show these points, yours to judge: " + _names(shy))
    gone = [p for p in got["points"] if p.get("waived") and not p.get("silent")]
    if gone:
        out.append("could not be run, and the owner left them to you: " + _names(gone))
    if got.get("behind"):
        out.append("these files run the agreed checks, or are named by what runs them, and changed since the "
                   "agreement; look whether the checks still test the same: " + ", ".join(got["behind"]))
    if got.get("plan_changed"):
        out.append("the plan's acceptance lines are not the ones the checks were agreed against: compare them")
    return (". ".join(x[0].upper() + x[1:] for x in out) + ". What these checks say is not the whole "
            "answer: look whether the sprint's problem is really solved, also where no check looks, and "
            "not only for the cases the checks name.")[:4000] + _shown(P, st, got, head)


def _shown(P, st: dict, got: dict, head: str) -> str:
    """The lines that were added to agreed files, as they are: the agreed lines still stand, and a
    line before or around them can keep them from running."""
    import difflib
    out, room = "", ADDED_CHARS
    for path in got.get("added") or []:
        was, now = P.ws.show_at(CL.commit_of(st, path), path), P.ws.show_at(head, path)
        out += f"\n  {path}, changed after the agreement:"
        if was is None or now is None:
            out += " the agreed text cannot be shown; read this file as a whole"
            continue
        lines = [x for x in difflib.unified_diff(was.splitlines(), now.splitlines(), lineterm="", n=1)][2:]
        said = "\n".join("    " + x[:300] for x in lines)
        out += "\n" + said[:room] + ("\n    ... and more: read this file as a whole" if len(said) > room else "")
        room = max(0, room - len(said))
    return ("\n  Every agreed line still stands in these files, but lines were added. Decide whether the agreed "
            "checks still run and still test what they did: a line before or around them can switch them off, "
            "and then their pass says nothing." + out) if out else ""


# ---------------------------------------------------------------------------- the owner

ONLY_YOU = ("decision {} is about agreed checks that could not be run: it is answered on the "
            "control center's page, not from a chat or a phone button")


def is_mine(d: dict) -> bool:
    blocks = d.get("blocks")
    if isinstance(blocks, str):
        try:
            blocks = json.loads(blocks)
        except ValueError:
            blocks = [blocks]
    return d.get("kind") == CL.DECISION_KIND and any(str(b).startswith(BLOCK + ":") for b in blocks or [])


def choice(answer) -> str:
    """"review", "wait", or "" for anything that names neither."""
    if isinstance(answer, dict):
        answer = answer.get("option") or answer.get("answer") or ""
    m = re.match(rf"\s*({REVIEW}|{WAIT})\b", str(answer or ""), re.I)
    return m.group(1).lower() if m else ""


def _mine(c, P, tid: str) -> list:
    """The decisions of this module about this sprint ("" = about the whole project), oldest first."""
    try:
        O = c.obligations
        ids = [r["decision_id"] for r in c.store.q(
            "SELECT decision_id FROM decisions WHERE project_id=? AND kind=? "
            "ORDER BY opened_ts, rowid", (P.id, CL.DECISION_KIND))]
        got = [O.decision(i) for i in ids] if O else []
    except Exception:                                             # noqa: BLE001
        return []
    return [d for d in got if d and is_mine(d) and (
        bool((d.get("evidence") or {}).get("project")) if not tid else
        d["task_id"] == tid and not (d.get("evidence") or {}).get("project"))]


def _at(got: dict) -> str:
    """The commit this outcome is about: the merge's, once it was looked at there."""
    return str(got.get("merged") or got.get("commit") or "")


def _same_work(P, t: dict, a: str, b: str) -> bool:
    """Commit `b` holds the same work of this sprint as `a`: between them are only commits that do
    not name it (other work in the same checkout) and the coordinator's own."""
    if not a or not b or a == b:
        return bool(a) and a == b
    from . import bookkeeping as BK
    made = BK.commits(t)
    return P.ws.is_ancestor(a, b) and not any(
        BK.sprint_owner(said) == t["task_id"] and sha not in made for sha, said in P.ws.commits(a, b))


def _about(c, P, tid: str, ev: dict, got: dict) -> bool:
    """The question was about these checks and this work of the sprint (at a merge: this very commit)."""
    if ev.get("agreement") != got["key"] or ev.get("commit") == _at(got) or got.get("merged"):
        return ev.get("agreement") == got["key"] and ev.get("commit") == _at(got)
    try:
        return _same_work(P, {**(c.store.task(P.id, tid) or {}), "task_id": tid}, str(ev.get("commit") or ""), _at(got))
    except Exception:                                             # noqa: BLE001 (then he is asked)
        return False


def _reason(p: dict) -> str:
    """Why this point's check could not be run. Numbers do not count (a duration, an exit code)."""
    return CF._sha(re.sub(r"\d+", "#", str(p.get("why") or "")))[:16]


def _open_points(got: dict) -> list:
    """The points nobody has an answer for, by who is asked: [those the project has no way to
    run (one question for the project), the others (one for this sprint at this commit)]."""
    pts = [p for p in got.get("points") or [] if p["result"] == UNKNOWN and not p.get("waived")]
    return [g for g in ([p for p in pts if p.get("no_way")], [p for p in pts if not p.get("no_way")]) if g]


def _last(c, P, tid: str, got: dict, pts: list) -> Optional[dict]:
    """The newest decision that is about exactly this: for a project without a way to run its
    checks the project's own; else this agreement, this commit, these points and these reasons."""
    if pts[0].get("no_way"):
        return next((d for d in reversed(_mine(c, P, "")) if d["status"] in ("open", "answered")), None)
    for d in reversed(_mine(c, P, tid)):
        ev = d.get("evidence") or {}
        if d["status"] in ("open", "answered") and ev.get("reasons") == {p["label"]: _reason(p) for p in pts} \
                and _about(c, P, tid, ev, got):
            return d
    return None


def _waive(c, P, tid: str, got: dict) -> None:
    """Points the owner gave to the review: only for the sprint's work he was asked about, and only
    while they cannot be run for the reason he was told (a project without any way to run them: as
    long as it has none). A check that runs again counts again, and a failed one always does."""
    for pts in _open_points(got):
        if pts[0].get("no_way"):
            d = _last(c, P, tid, got, pts)
            left = {p["label"]: _reason(p) for p in pts} if d and d["status"] == "answered" and \
                choice(d.get("answer")) == REVIEW else {}
        else:
            left = {}
            for d in _mine(c, P, tid):
                ev = d.get("evidence") or {}
                if d["status"] == "answered" and choice(d.get("answer")) == REVIEW and _about(c, P, tid, ev, got):
                    left.update(ev.get("reasons") or {})
        for p in pts:
            if left.get(p["label"]) == _reason(p):
                p["waived"] = True
    got["result"] = _sum(got["points"])


def _ask(c, P, tid: str, got: dict, pts: list, again: bool = False) -> tuple:
    """("open" | "wait" | "", decision) about these points. `again`: the sprint was let go on
    after a "wait", so that answer is used up and a new question is asked."""
    d = _last(c, P, tid, got, pts)
    if d and d["status"] == "open":
        return "open", d
    if d and choice(d.get("answer")) == WAIT and not again:
        return "wait", d
    whole = bool(pts[0].get("no_way"))
    n = len(_mine(c, P, "" if whole else tid)) + 1
    if whole:
        q = (f"{P.id}: sprints have checks that were agreed before their build, and this project has no way to "
             f"run them ([automation] checks_first_command is empty), so nobody knows whether they pass. The "
             f"first one is {tid}: {', '.join(p['label'] for p in pts[:POINTS_SAID])}. Who judges such points? "
             f"Your answer covers every sprint of this project, now and later, at every commit, and every such "
             f"check. It ends when a command is set; if that is taken out again, you are asked again. A check "
             f"that fails always counts. (question {n})")
        options = [f"{REVIEW}: the code review of each sprint judges these points without them",
                   f"{WAIT}: such sprints wait until the checks can be run"]
    else:
        q = (f"{tid}: {len(pts)} point(s) of its acceptance list have an agreed check that could not "
             f"be run at {_at(got)[:12]}, so nobody knows whether it passes: {_names(pts)}. Who judges these "
             f"points? (question {n})")
        options = [f"{REVIEW}: the code review judges these points without them",
                   f"{WAIT}: the sprint waits until they can be run"]
    try:
        did = c.obligations.open_decision(
            P.id, tid, CL.DECISION_KIND, q,
            evidence={"agreement": got["key"], "points": [p["label"] for p in pts], "commit": _at(got),
                      "reasons": {p["label"]: _reason(p) for p in pts}, **({"project": True} if whole else {})},
            options=options, recommendation=f"{WAIT} while what is missing can be put right, else {REVIEW}",
            blocks=[f"{BLOCK}:{'project' if whole else got['key']}:{n}"])
        d = c.obligations.decision(did)
    except Exception as e:                                        # noqa: BLE001
        c.store.event(P.id, tid, "warning", detail={BLOCK: f"{type(e).__name__}: {e}"[:300]})
        return "", None
    return ("open", d) if d and d["status"] == "open" else ("", None)


def _question(c, P, tid: str, got: dict) -> tuple:
    """("open", the question to wait for), ("wait", the answer): the owner said wait; or ("", None):
    there is no way to ask. A "wait" holds until something moved the sprint on (`parked` is the
    answer it stood on): then it is asked again."""
    for pts in _open_points(got):
        how, d = _ask(c, P, tid, got, pts)
        if how == "wait" and (CF._now(c, P, tid).get(DONE) or {}).get("parked") == d["decision_id"]:
            how, d = _ask(c, P, tid, got, pts, again=True)
        return how, d
    return "", None


def owner_question(c, P, t: dict, head: str, vid: str, unknown: list) -> bool:
    """Only agreed checks that cannot be run stand between the sprint and its review: the owner
    decides, and the sprint waits for it. No retry and no Lead case: neither can run a check
    that has nothing to run it. False: an ordinary stop (something else could not be run either, or
    the checks could not even be looked at)."""
    pid, tid = P.id, t["task_id"]
    if any(r.check != ROW for r in unknown) or applies(P, t) != "on":
        return False
    got = CF._now(c, P, tid).get(DONE) or {}
    if got.get("commit") != head or not _open_points(got):
        return False
    how, d = _question(c, P, tid, got) if c._lc(P) else ("", None)
    if how == "open":
        c.store.update_task(pid, tid, verification_id=vid, head_sha=head)
        c._lc_wait(P, c.store.task(pid, tid), [d["decision_id"]], "agreed checks could not be run; the owner "
                   "decides who judges those points", S.VERIFYING, {"verification_id": vid})
        return True
    _park(c, P, tid, head, vid, got, d)
    return True


def _park(c, P, tid: str, head: str, vid: str, got: dict, d: Optional[dict]) -> None:
    """BLOCKED until the owner (or a new commit) changes something."""
    c.store.release(P.id, tid)
    data = {**((c.store.task(P.id, tid) or {}).get("data") or {}), "blocker_class": CLS}
    text = (_say(got) + ". This project cannot ask you ([lifecycle] is off): put right what is missing, then "
            "press Unblock on the sprint")[:1000]
    if d:
        text, data = _stands(got, d, data)
    c.store.transition(P.id, tid, S.BLOCKED, {"verification_id": vid, "blocker": text, "blocker_class": CLS},
                       blocker=text, verification_id=vid, head_sha=head, data=data,
                       next_action="waits for the owner")


def _stands(got: dict, d: dict, data: dict) -> tuple:
    """(the blocker, the sprint's data) of a sprint the owner said "wait" for."""
    st = CF.state({"data": data})
    return (f"you said wait ({d['decision_id']}): {_say(got)}. Press Unblock on the sprint when they can be run; you "
            "are asked again if they still cannot")[:1000], {
        **{k: v for k, v in data.items() if k != "decision_wait"}, "blocker_class": CLS,
        CF.KEY: {**st, DONE: {**(st.get(DONE) or {}), "parked": d["decision_id"]}}}


def said_wait(c, P, t: dict, answered: list) -> bool:
    """The answer a sprint waited for is "wait": it stays where it is. Nothing is checked again, and
    no session starts because the checkout moved meanwhile."""
    d = next((d for d in answered if d.get("status") == "answered" and is_mine(d)
              and choice(d.get("answer")) == WAIT), None)
    did = (CF.state(t).get(DONE) or {}).get("parked")
    if d is None or d["decision_id"] == did or applies(P, t) != "on":    # `did`: it is let go on (resume)
        return False
    text, data = _stands(CF.state(t).get(DONE) or {"points": []}, d, dict(t.get("data") or {}))
    c.store.update_task(P.id, t["task_id"], blocker=text, next_action="waits for the owner", data=data)
    return True


def waits(c, pid: str, tid: str) -> str:
    """The owner's "wait" this sprint stands on ("" = none): nothing but his own hand moves it."""
    P = c.projects.get(pid)
    if P is None or CF.mode(P) == "off":
        return ""
    t = c.store.task(pid, tid) or {}
    if t.get("state") != S.BLOCKED or (t.get("data") or {}).get("blocker_class") != CLS \
            or applies(P, t) != "on":
        return ""
    return str((CF.state(t).get(DONE) or {}).get("parked") or "")


def resume(c, P, t: dict) -> None:
    """A sprint that stands here goes back to the checks when what it stands on was changed: the
    owner pressed Unblock, its own work has a new commit, the rule is off for it now, or, where the
    project had no way to run its checks, there is a command now or he answered "review" since."""
    data, tid = t.get("data") or {}, t["task_id"]
    if data.get("blocker_class") != CLS or data.get("decision_wait"):
        return
    got = CF.state(t).get(DONE) or {}
    did, why = got.get("parked"), ""
    if data.get(LET_GO):
        why = "the owner let it go on"
    elif applies(P, t) != "on" and not (data.get(LEFT_STOP) and CF.mode(P) != "off"):
        why = "the agreed checks are not asked for now"
    elif _moved(c, P, t, str(t.get("head_sha") or got.get("commit") or "")):
        why = "the sprint has a new commit"
    elif not data.get(LEFT_STOP) and any(p.get("no_way") for p in got.get("points") or []):
        whole = _mine(c, P, "")
        if _command(P):
            why = "the checks have a command now"
        elif did and whole and whole[-1]["status"] == "answered" and choice(whole[-1].get("answer")) == REVIEW:
            did, why = whole[-1]["decision_id"], "the owner answered for the project"
    if not why:
        return
    proj = c.store.project(P.id)
    if proj and proj["paused"]:          # it leads to a paid review
        return c._note(P, t, f"project paused (goes back to the checks when unpaused): {proj.get('pause_note') or ''}")
    if c._acquire(P, t, c._workspace_locks(P)):
        return                           # when the checkout is free
    for d in _mine(c, P, tid) if c.obligations else []:          # a question about work that is no more
        if d["status"] == "open" and _moved(c, P, t, str((d.get("evidence") or {}).get("commit") or "")):
            _withdraw(c, P, tid, d, why, "engine")
    c.store.transition(P.id, tid, S.VERIFYING, {"resolution": why, "decision_id": did or "none", "actor": "engine"},
                       data={**{k: v for k, v in data.items() if k not in ("blocker_class", LET_GO, LEFT_STOP)},
                             **after_stop(c, P, t)},
                       next_action="verifying")


LET_GO = "checks_let_go"


def _moved(c, P, t: dict, at: str) -> bool:
    """The sprint's own work changed since commit `at` (asked each tick: kept while HEAD stays)."""
    head = P.ws.head()
    kept = c.__dict__.setdefault("_checks_moved", {})
    key = (P.id, t["task_id"])
    if (kept.get(key) or ("",))[:2] != (at, head):
        try:
            kept[key] = (at, head, bool(at) and not _same_work(P, t, at, head))
        except Exception:                                         # noqa: BLE001 (asked again next tick)
            return False
    return kept[key][2]


def unblocks(c, P, t: dict) -> bool:
    """Unblock on a sprint that stands here, or waits for the owner's answer: what it needs is its
    checks again, not another session."""
    data = t.get("data") or {}
    ids = (data.get("decision_wait") or {}).get("ids") or []
    if t.get("state") == S.BLOCKED and P and data.get(LEFT_STOP) and data.get("blocker_class") == CLS:
        return CF.mode(P) != "off"
    return t.get("state") == S.BLOCKED and bool(P) and applies(P, t) == "on" and (
        all(is_mine(c.obligations.decision(i) or {}) for i in ids) if ids else data.get("blocker_class") == CLS)


def let_go(c, P, t: dict, data: dict, evidence: dict, actor: str, fields: dict) -> dict:
    """`data`: what the unblock leaves of the sprint's. It goes on by `resume`, now or when its checkout
    is free."""
    pid, tid = P.id, t["task_id"]
    c.store.update_task(pid, tid, data={**data, "blocker_class": CLS, LET_GO: True},
                        next_action="goes to its checks when the checkout is free", **fields)
    c.store.event(pid, tid, "checks_let_go", detail={
        "resolution": str(evidence.get("resolution") or "")[:300], "reset_attempts": bool(evidence.get("reset_attempts")),
        "by": actor})
    return c.store.task(pid, tid)


RESET_REF = "unblock:checks:"


def reset_ref(c, pid: str, tid: str) -> str:
    """What a fresh budget of this unblock is written down under: it makes no transition to READY, so
    the event of `let_go` stands for it."""
    return RESET_REF + c.store.q("SELECT event_id FROM events WHERE project_id=? AND task_id=? AND "
                                 "kind='checks_let_go' ORDER BY id DESC LIMIT 1", (pid, tid))[0]["event_id"]


def reset_ts(store, pid: str, tid: str, but: tuple = ()) -> float:
    """When such an unblock last gave a fresh budget (0 = never): a new round for the Lead as well."""
    return max((float(r["ts"]) for r in store.q(
        "SELECT ts, detail FROM events WHERE project_id=? AND task_id=? AND kind='checks_let_go'", (pid, tid))
        if (did := json.loads(r["detail"] or "{}")).get("reset_attempts") is True and did.get("by") not in but), default=0.0)


def reset_ok(c, pid: str, tid: str, ref: str, actor: str) -> bool:
    """The reference names an unblock of this very sprint, with a reset, by this person."""
    rows = c.store.q("SELECT detail FROM events WHERE event_id=? AND project_id=? AND task_id=? AND "
                     "kind='checks_let_go'", (ref[len(RESET_REF):], pid, tid))
    did = json.loads(rows[0]["detail"] or "{}") if rows else {}
    return did.get("reset_attempts") is True and bool(actor) and did.get("by") == actor


def _withdraw(c, P, tid: str, d: dict, why: str, by: str) -> None:
    c.store.x("UPDATE decisions SET status='withdrawn' WHERE decision_id=? AND status IN ('open', 'answered')",
              (d["decision_id"],))
    c.store.event(P.id, tid, "decision_withdrawn", detail={"decision_id": d["decision_id"], "by": by, "reason": why})


def tick(c, P) -> None:
    """The project has a command for its checks: what the owner answered while it had none is over."""
    if CF.mode(P) == "off" or not _command(P) or not c._lc(P):
        return
    for d in _mine(c, P, ""):
        if d["status"] in ("open", "answered"):
            _withdraw(c, P, d["task_id"], d, "a command for the checks is set", "engine")


# ---------------------------------------------------------------------------- opened again

def keep(c, pid: str, t: dict, base: str = "", repair: bool = False) -> dict:
    """{checks_first: record} that a sprint keeps when it is opened again ({} = nothing). The
    agreement holds for the repair too; its outcome does not: that is asked for anew. `repair`: a
    finished sprint. What later sprints made of its check files since then is not this sprint's
    doing: such a file is taken as it is now, and the event says so. A cancelled sprint whose
    plan now asks for something else, or whose agreed text is gone, agrees its checks anew."""
    st = CF.state(t)
    P = c.projects.get(pid)
    if P is None or CF.mode(P) == "off" or not _files(st):
        return {}
    old = st.get(DONE) or {}
    if st.get("change") or st.get("stage") != "agreed":
        st = CL.not_made(st, "the sprint was opened again before the change was made")
    st = {**{k: v for k, v in st.items() if k != DONE}, "round": int(st.get("round") or 0) + 1}
    try:
        spec = P.adapter.describe(t["task_id"])
        head = base or P.ws.head()
        if repair:
            st = _taken_again(c, P, t, spec, st, head)
        else:
            now = CF._sha("\n".join(f"{lab}: {text}" for lab, text in CF.lines(P, spec)))
            if now != st.get("accept") or any(_agreed_text(P, st, p, sha, head) is None
                                              for p, sha in _files(st).items()):
                return {}
    except Exception as e:                                        # noqa: BLE001 (then as it stands)
        c.store.event(pid, t["task_id"], "warning", detail={BLOCK: f"{type(e).__name__}: {e}"[:300]})
    if not _files(st):
        return {}
    if old.get("looks"):
        st[DONE] = {"looks": old["looks"], "held": bool(old.get("held"))}
    return {CF.KEY: st}


def _taken_again(c, P, t: dict, spec, st: dict, head: str) -> dict:
    files, at, took = dict(_files(st)), dict(st.get("file_commits") or {}), []
    for path, sha in sorted(files.items()):
        one = {"data": {CF.KEY: {**st, "files": {path: sha}, "index": None}}}
        if not CL.findings(P, one, spec, head):
            continue
        now = P.ws.show_at(head, path)
        took.append(path)
        if now is None:
            files.pop(path)
            at.pop(path, None)
        else:
            files[path], at[path] = CF._sha(now), head
    out = {**st, "files": files, **({"file_commits": at} if at else {})}
    if isinstance(st.get("index"), dict) and CL._row_findings(P, spec, st, head):
        took.append("the sprint's row of the test index")
        row = P.adapter.checks_index_row(spec, head)
        out["index"] = row if isinstance(row, dict) else None
    if took:
        c.store.event(P.id, t["task_id"], "checks_taken_again", detail={
            "why": "later work changed them after this sprint was finished", "files": took[:12],
            "commit": head[:12]})
    return out


# ---------------------------------------------------------------------------- a track's merge

def merge_holds(mm, P, row: dict) -> bool:
    """Before a track's merge is finished: what its sprints left to the merge's Studio run must
    have passed there. True: it is not finished now (the sprint is repaired, or the owner is
    asked)."""
    c, how = mm.c, CF.mode(P)
    if how == "off":
        return False
    data = row.get("data") or {}
    # the commit the merge's checks ran at. While the owner is asked the main checkout may have gone
    # back to main (a merge that is tested before main moves): the commit looked at first stays
    want = str((data.get("candidate") or {}).get("tip") or data.get("merge_head") or "")
    head = next((h for h in (str(data.get("agreed_at") or ""), P.ws.head()) if h and (
        not want or h == want or P.ws.is_ancestor(want, h))), want)
    red, asked, stuck = [], [], []
    waited = [str(x) for x in data.get("agreed_wait") or []]
    for sid in row.get("sprints") or []:
        t = c.store.task(P.id, sid) or {}
        st = CF.state(t)
        was = dict(st.get(DONE) or {})
        if not _files(st) or not any(p["result"] == OWED for p in was.get("points") or []):
            continue
        try:
            got = _at_merge(c, P, {**t, "task_id": sid}, st, was, data, head)
        except Exception as e:                                    # noqa: BLE001
            why = f"the merge's outcome could not be looked at ({type(e).__name__})"
            if (was.get("at_merge") or [""])[:2] != [head, why]:
                c.store.event(P.id, sid, "warning", detail={BLOCK: f"{type(e).__name__}: {e}"[:300],
                                                            "at_the_merge": row["name"], "mode": how})
                c.store.merge_data(P.id, sid, **{CF.KEY: {**CF._now(c, P, sid), DONE: {
                    **was, "at_merge": [head, why, []]}}})
            if how != "on":
                continue                 # a trial holds nothing back
            got = _unseen_at_merge(was, head, why)
        else:
            why = ""
        _waive(c, P, sid, got)
        short = [p for p in got["points"] if p["result"] in (FAIL, UNKNOWN) and not p.get("waived")]
        seen = [head, why or got["result"], [p["label"] for p in short][:20]]
        if not why and was.get("at_merge") != seen:
            c.store.event(P.id, sid, "checks_done", detail={
                "mode": how, "commit": head[:12], "result": got["result"], "at_the_merge": row["name"],
                "without_a_pass": seen[2]})
        given = [p["label"] for p in got["points"] if p.get("waived")
                 and any(x["label"] == p["label"] and x["result"] == OWED for x in was["points"])]
        judged, said = _judged_at_merge(mm, P, row, t, st, got, head) if how == "on" and given and not short \
            else ("yes", "")
        # with something missing the points stay owed: the merge is tried again, and looks again
        keeps = got if how != "on" or not short and judged == "yes" else was
        c.store.merge_data(P.id, sid, **{CF.KEY: {**CF._now(c, P, sid), DONE: {
            **keeps, "at_merge": seen, "held": bool(was.get("held") or short)}}})
        if judged == "wait":
            asked.append(f"{sid}: {said}")
        elif judged == "no":
            red.append({"sprint": sid, "key": sid, "covers": [sid], "result": FAIL, "head": head,
                        "failures": [f"the review of {', '.join(given[:POINTS_SAID])}, which was left to it: "
                                     f"{said}"[:600]]})
        elif judged == "none":
            stuck.append(f"{sid}: {', '.join(given[:POINTS_SAID])}: {said}")
        if how != "on" or not short:     # a trial says it and holds nothing back
            continue
        if any(p["result"] == FAIL for p in short):
            red.append({"sprint": sid, "key": sid, "covers": [sid], "result": FAIL, "head": head,
                        "failures": [f"agreed check {p['label']}: {p['why']}"[:300] for p in short][:12]})
            continue
        which, d = _at_merge_question(c, P, sid, got, waited) if c._lc(P) else ("", None)
        if which == "wait" and d["decision_id"] not in waited:
            waited.append(d["decision_id"])
        if which:
            asked.append((f"{sid}: you said wait ({d['decision_id']}): {_names(short)}. Press Merge on this track "
                          "when they can be run") if which == "wait" else
                         f"{sid}: the owner decides about agreed checks that could not be run: {_names(short)} "
                         f"({d['decision_id']})")
        else:
            stuck.append(f"{sid}: {_names(short)} (they cannot be run, and nobody decided about them)")
    if red or stuck:
        _merge_red(mm, P, row, red, stuck)
        return True
    if asked:
        mm._set(P, row, agreed_at=head, agreed_wait=waited or None)
        mm._wait(P, mm.store.track(P.id, row["name"]) or row, " | ".join(asked))
    return bool(asked)


JUDGE_TRIES, JUDGE_AGAIN_S, JUDGE_LATE_S = 3, 60, 6 * 3600


class AtMerge:
    """Given to engine._review_prepare as `early` for a review at a merge. There is no later step that
    makes up for it: it may be made in parts, and `why` says what kept it from being made (`later`: that
    ends by itself)."""
    why, later = "", False


def not_now(early, why: str, later: bool = False) -> None:
    """A review that is not made: a merge that waits for it is told why."""
    if isinstance(early, AtMerge):
        early.why, early.later = why, later


def _judge_said(c, P, tt: dict, head: str, need: str) -> tuple:
    """(the verdict of the merge's own review, None = not there yet; how many of its parts are in)."""
    mine = [r for r in c.store.reviews(P.id, tt["task_id"], head) if r["valid"] and _packet_key(r) == need]
    part = c._split_of(mine[-1]) if mine else {}
    if not part:
        return (mine[-1] if mine else None), 0
    seen = c._split_parts_reviewed(P, tt, head, int(part["of"]))
    return (c._split_verdict(seen) if len(seen) >= int(part["of"]) else None), len(seen)


def _judged_at_merge(mm, P, row: dict, t: dict, st: dict, got: dict, head: str) -> tuple:
    """The owner left points to the review, and the sprint's own review is over: a code review of
    this sprint at the merge's commit is made, which is told these points. ("yes", ""), ("no", its
    findings), ("wait", why), or ("none", why there is no such review). Each try counts, whatever
    came of it, and after JUDGE_LATE_S it is over in any case."""
    from . import review as R
    c, sid = mm.c, t["task_id"]
    data = dict(t.get("data") or {})
    tt = {**t, "head_sha": head, "data": {**data, CF.KEY: {**st, DONE: {**got, "commit": head}}}}
    need = judge_key(P, tt, head)
    now, key = c.clock(), f"{sid}:{head}:{need}"
    mark = dict(((row.get("data") or {}).get("agreed_review") or {}).get(sid) or {})
    if mark.get("key") != key:
        mark = {"key": key, "since": now, "tries": 0, "again": 0, "parts": 0, "why": ""}
    was, ask, running = dict(mark), AtMerge(), False
    try:
        base = str(data.get("task_base") or t.get("base_sha") or "")
        merged = str((row.get("data") or {}).get("merge_base") or "")
        if merged and not (base and P.ws.is_ancestor(base, head)):
            base = merged                # the track was put on top of main again: its old start is gone
        tt["data"]["task_base"] = base
        running = c.early_review_collect(P, tt, head) == "running"
        rev, parts = _judge_said(c, P, tt, head, need)
        if rev:
            if rev["verdict"] == "APPROVED":
                return "yes", ""
            return "no", "; ".join(R.findings_for_repair(rev["result"]))[:500] or "it did not approve"
        if parts > mark["parts"]:
            mark.update(parts=parts, tries=0, again=0)           # one part is in: on to the next
        if not running and mark["tries"] < JUDGE_TRIES and now >= float(mark["again"]):
            mark["again"] = now + JUDGE_AGAIN_S
            prep = c._review_prepare(P, tt, head, early=ask)
            if prep and not prep.get("apply"):
                c._review_submit(P, tt, head, prep, early=True)
                running = True
            if not ask.later:
                mark["tries"] += 1
            mark["why"] = ask.why
            if ask.why and not ask.later:
                mark["tries"] = JUDGE_TRIES                      # asking again changes nothing
    except Exception as e:                                        # noqa: BLE001
        mark.update(tries=mark["tries"] + 1, again=now + JUDGE_AGAIN_S,
                    why=f"it could not be made ({type(e).__name__}: {e})"[:300])
        c.store.event(P.id, sid, "warning", detail={BLOCK: f"review at the merge: {mark['why']}",
                                                    "at_the_merge": row["name"], "try": mark["tries"]})
    if mark != was:
        cur = (mm.store.track(P.id, row["name"]) or row).get("data") or {}
        mm._set(P, row, agreed_review={**(cur.get("agreed_review") or {}), sid: mark})
    why = f": {mark['why']}" if mark["why"] else ""
    if now - float(mark["since"]) > JUDGE_LATE_S:
        return "none", f"the code review of these points was not done within {JUDGE_LATE_S // 3600} hours{why}"
    if mark["tries"] >= JUDGE_TRIES and not running:
        last = c.store.q("SELECT detail FROM events WHERE project_id=? AND task_id=? AND kind='early_review_failed' "
                         "ORDER BY id DESC LIMIT 1", (P.id, sid)) if not why else []
        return "none", f"the code review of these points failed{why}" + "".join(f": {r['detail']}"[:300] for r in last)
    return "wait", "the code review has to judge the points that were left to it" + why


def _at_merge_question(c, P, sid: str, got: dict, waited: list) -> tuple:
    """As `_question`, for a merge: a "wait" this merge already stands on is never asked again. It
    is when the owner asked for the merge again (`agreed_wait` is gone from the track then)."""
    for pts in _open_points(got):
        how, d = _ask(c, P, sid, got, pts)
        if how != "wait" or d["decision_id"] in waited:
            return how, d
        st = CF._now(c, P, sid)
        if (st.get(DONE) or {}).get("parked") == d["decision_id"]:
            return _ask(c, P, sid, got, pts, again=True)
        c.store.merge_data(P.id, sid, **{CF.KEY: {**st, DONE: {**(st.get(DONE) or {}), "parked": d["decision_id"]}}})
        return how, d
    return "", None


def _unseen_at_merge(was: dict, head: str, why: str) -> dict:
    """What the sprint left to the merge, when the merge's outcome cannot even be looked at: no
    pass, and the owner is asked."""
    pts = [p if p["result"] != OWED else {**{k: v for k, v in p.items() if k != "owed"}, "result": UNKNOWN, "why": why}
           for p in was["points"]]
    return {**was, "points": pts, "merged": head, "result": _sum(pts)}


def _at_merge(c, P, t: dict, st: dict, got: dict, data: dict, head: str) -> dict:
    """The sprint's outcome with its owed points looked up in the merge's Studio run: the
    sprint's own run, or the one that was made for several sprints together."""
    sid = t["task_id"]
    runs = [sid] + [str(r.get("sprint")) for r in (data.get("studio_batch") or {}).get("results") or []
                    if sid in (r.get("covers") or []) and r.get("sprint") != sid]
    spec = P.adapter.describe(sid)
    hits = dict(points(P, st, head)[0])
    out = []
    for p in got["points"]:
        if p["result"] != OWED:
            out.append(p)
            continue
        each = {}
        for path in p.get("owed") or p["files"]:
            want = {path: {p["label"]: bool((hits.get(p["label"]) or {}).get(path, True))}}
            for run in dict.fromkeys(runs):
                r = _adapter(P, spec, head, want, [], False, run).get((path, p["label"])) \
                    or (UNKNOWN, "it gave no result in the merge's Studio run")
                if path not in each or r[0] == PASS:
                    each[path] = r
                if r[0] == PASS:
                    break
        res = next((r for r in (FAIL, UNKNOWN) if any(v[0] == r for v in each.values())), PASS)
        # green, and nothing shows the point: the merge's own review judges it, nobody has to be asked
        silent = res == PASS and not any(v[0] == PASS for v in each.values())
        out.append({**{k: v for k, v in p.items() if k != "owed"}, "result": UNKNOWN if silent else res,
                    **({"waived": True, "silent": True} if silent else {}), "why": "; ".join(
            f"{f}: {v[1]}" for f, v in each.items() if v[1] and (res == PASS or v[0] != PASS))[:WHY_CHARS * 2],
                    **({"from": src} if res == PASS and not silent and (src := _source(each)) else {})})
    new = {**got, "points": out, "merged": head}
    new["result"] = _sum(out)
    return new


def _merge_red(mm, P, row: dict, red: list, stuck: list) -> None:
    from .tracks import candidate as CD
    name = row["name"]
    said = [f"{r['sprint']}: " + "; ".join(r["failures"]) for r in red] + stuck
    gate = {**((row.get("data") or {}).get("gate") or {}), "result": FAIL, "findings": said[:20]}
    mm._set(P, row, gate=gate, merge_stage=None, merge_bg=None, agreed_at=None)
    mm.store.event(P.id, "", "track_agreed_checks_red", detail={"track": name, "said": said[:10]})
    row = mm.store.track(P.id, name)
    cand = bool(CD.of(row))
    if red and cand and CD.reopen(mm, P, row, red):
        return
    repaired = mm._repair_red(P, row, red) if red and not cand else []
    mm.tm.fail(P, mm.store.track(P.id, name) or row,
               "agreed checks have no pass in the merge: " + " | ".join(said[:4])
               + (" (main does not have this code)" if cand else "")
               + (f" (repaired by: {', '.join(repaired)})" if repaired else ""))


# ---------------------------------------------------------------------------- what is shown

def view(st: dict) -> Optional[dict]:
    """For the sprint's page: bounded, only what was recorded."""
    got = st.get(DONE)
    if not isinstance(got, dict) or not got.get("points") and not got.get("none"):
        return None
    return {"mode": str(got.get("mode") or ""), "result": str(got.get("result") or ""),
            "commit": str(got.get("commit") or "")[:64], "held": bool(got.get("held")),
            "looks": len(got.get("looks") or []), **({"behind": [str(x)[:300] for x in got["behind"][:12]]} if got.get("behind") else {}),
            **({"added": [str(x)[:300] for x in got["added"][:6]]} if got.get("added") else {}),
            **({"none_why": {str(k)[:20]: str(v)[:300] for k, v in list(got["none_why"].items())[:40]}} if got.get("none_why") else {}),
            "none": [str(x)[:20] for x in (got.get("none") or [])[:40]],
            "points": [{"label": str(p.get("label") or "")[:20], "result": str(p.get("result") or "")[:10],
                        "why": str(p.get("why") or "")[:300], "waived": bool(p.get("waived")),
                        **({"from": str(p["from"])[:12]} if p.get("from") else {}),
                        "files": [str(f)[:300] for f in (p.get("files") or [])[:4]]}
                       for p in (got.get("points") or [])[:CF.LINES_MAX]]}


def counted(store, P, tasks: list) -> Optional[dict]:
    """The Quality tab's line: of the finished sprints whose agreed checks were looked at, those
    where one had no pass at some point. An observation: these sprints were not picked at random,
    and a check that stops a sprint can also be wrong."""
    n = held = 0
    for tid in tasks:
        got = CF.state(store.task(P.id, tid) or {}).get(DONE) or {}
        if got.get("looks"):
            n, held = n + 1, held + bool(got.get("held"))
    if not n:
        return None
    return {"n": n, "held": held}
