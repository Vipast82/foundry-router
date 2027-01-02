"""The plan of a project, or of sprints, that was agreed in the operator chat (v0.181.434).

The router keeps it, the card shows it, and the machine that makes it gets it word for word. Here is
what all of them need: how a plan is checked, what the files of a sprint look like, and the hash that
ties the card to what is made. Nothing here reads or writes a file.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Any

PROJECT_ID = re.compile(r"[a-z][a-z0-9_-]{1,40}\Z")
SPRINT_ID = re.compile(r"S-(\d{1,6})\Z")
MAX_SPRINTS, MAX_FILES, MAX_POINTS = 12, 30, 12
TITLE, WHAT, POINT, PATH, NAME = 120, 5000, 400, 200, 80
TASK_FILE, SPECS = "foundry/tasks.json", "docs/sprints"
# a folder with one of these names cannot be made on Windows, with any ending
DEVICES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))}


class PlanError(ValueError):
    """A plan that cannot be used, in words for the one who reads the chat."""


def no_name_here(name: str) -> str:
    """Why `name` cannot be a file's or folder's name on every system ("" = it can)."""
    if name.split(".", 1)[0].strip().lower() in DEVICES:
        return f"{name} is a name Windows keeps for itself"
    if name != name.rstrip(" ."):
        return f"{name!r} ends with a dot or a space, which Windows leaves out"
    return ""


def id_problem(pid: str) -> str:
    if not PROJECT_ID.match(pid or ""):
        return ("the project's short name needs 2 to 41 characters: lower-case letters, digits, _ and -, "
                "starting with a letter")
    return no_name_here(pid)


def id_from(name: str) -> str:
    """A short name made from the name, or "" when none can be."""
    flat = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    pid = re.sub(r"[^a-z0-9]+", "-", flat.lower()).strip("-")[:41].rstrip("-")
    return "" if id_problem(pid) else pid


def _text(v: Any, what: str, most: int, lines: bool = False) -> str:
    if not isinstance(v, str):
        raise PlanError(f"{what}: a text is needed")
    s = v.replace("\r\n", "\n").strip()
    if not s:
        raise PlanError(f"{what} is empty")
    if len(s) > most:
        raise PlanError(f"{what} is over {most} characters")
    for ch in s:
        if ch == "\n" and lines:
            continue
        # control characters, and the invisible ones that make a text look other than it is
        if unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"):
            raise PlanError(f"{what} has a character that cannot be seen (U+{ord(ch):04X})"
                            if lines or ch != "\n" else f"{what}: one line only")
    return s


def name_of(v: Any) -> str:
    s = _text(v, "the project's name", NAME)
    if re.search(r'["\\{}`$]', s):
        raise PlanError("the project's name: no quotes, backslashes, braces, ` or $")
    return s


def path_of(v: Any) -> str:
    p = _text(v, "a file of a sprint", PATH)
    parts = p.split("/")
    if "\\" in p or ":" in p or p.startswith("/") or any(x in ("", ".", "..") for x in parts):
        raise PlanError(f"{p}: write a file inside the project, with / between folders")
    if re.search(r'[*?\[\]<>|"]', p):
        raise PlanError(f"{p}: name each file by itself, without * or ?")
    why = next((w for w in map(no_name_here, parts) if w), "")
    if why:
        raise PlanError(f"{p}: {why}")
    return p


def _list(v: Any, what: str, most: int) -> list:
    if v is None:
        return []
    if not isinstance(v, list):
        raise PlanError(f"{what}: a list is needed")
    if len(v) > most:
        raise PlanError(f"{what}: at most {most}")
    return v


def sprint_of(a: dict) -> dict:
    """One sprint of a plan, checked. Its id comes later and from code: `after` names sprints of the
    same plan by their number (1, 2, ...) or sprints the project has (S-4)."""
    what = _text(a.get("what"), "what is built", WHAT, lines=True)
    if any(ln.lstrip().startswith("#") for ln in what.split("\n")):
        raise PlanError("what is built: no line may start with #; the headings are written by Foundry")
    done = [_text(x, "a point of the acceptance list", POINT) for x in _list(a.get("done_when"), "done_when", MAX_POINTS)]
    if not done:
        raise PlanError("a sprint needs at least one point that says when it is done")
    files = list(dict.fromkeys(path_of(x) for x in _list(a.get("files"), "files", MAX_FILES)))
    if not files:
        raise PlanError("a sprint needs the files it may change, each by its path")
    after = [str(x).strip() for x in _list(a.get("after"), "after", MAX_SPRINTS)]
    for x in after:
        if not (x.isdecimal() or SPRINT_ID.match(x)):
            raise PlanError(f"after: {x!r} is no sprint; give its number in this plan, or an id such as S-4")
    judges = list(dict.fromkeys(path_of(x) for x in _list(a.get("changes_checks"), "changes_checks", MAX_FILES)))
    if [x for x in judges if x not in files]:
        raise PlanError("changes_checks may only name files that are in files too")
    return {"title": _text(a.get("title"), "the sprint's title", TITLE), "what": what, "done_when": done,
            "files": files, "after": list(dict.fromkeys(after)), "changes_checks": judges}


def plan_of(doc: Any) -> dict:
    """The whole plan, checked again. What the machine that makes it gets goes through this too."""
    if not isinstance(doc, dict) or doc.get("kind") not in ("project", "sprints"):
        raise PlanError("that is no plan of a project or of sprints")
    sprints = [sprint_of(s if isinstance(s, dict) else {}) for s in _list(doc.get("sprints"), "sprints", MAX_SPRINTS)]
    if doc["kind"] == "project":
        out = {"kind": "project", "id": str(doc.get("id") or ""), "name": name_of(doc.get("name"))}
        why = id_problem(out["id"])
        if why:
            raise PlanError(why)
    else:
        out = {"kind": "sprints", "project": str(doc.get("project") or "")}
        if not out["project"] or not sprints:
            raise PlanError("a plan for sprints needs the project and at least one sprint")
    for n, s in enumerate(sprints, 1):
        for x in s["after"]:
            if x.isdecimal() and not 0 < int(x) < n:
                raise PlanError(f"sprint {n} can only wait for an earlier one of this plan, not for {x}")
    return {**out, "sprints": sprints}


def made_sprints(sprints: list, first: int, acceptance: str = "") -> list:
    """The sprints with their ids, S-<first> and on: [{id, entry, spec, text}]. `acceptance`: the folder
    for acceptance tests; then each sprint may write one test file of its own there."""
    ids = [f"S-{first + n}" for n in range(len(sprints))]
    out = []
    for sid, s in zip(ids, sprints):
        files = list(s["files"])
        if acceptance:
            own = f"{acceptance.strip('/')}/{sid}/test_{sid.lower().replace('-', '_')}.py"
            files += [own] if own not in files else []
        spec = f"{SPECS}/{sid}.md"
        entry = {"id": sid, "title": s["title"], "spec_file": spec, "scope": files,
                 "deps": [ids[int(x) - 1] if x.isdecimal() else x for x in s["after"]]}
        if s["changes_checks"]:
            entry["changes_checks"] = list(s["changes_checks"])
        text = (f"# {sid}: {s['title']}\n\n{s['what']}\n\n## Done when\n\n"
                + "".join(f"- {x}\n" for x in s["done_when"]))
        out.append({"id": sid, "entry": entry, "spec": spec, "text": text, "done_when": list(s["done_when"])})
    return out


def rows(entries: list) -> str:
    """The entries as they stand in the task file, without the brackets around them."""
    return ",\n".join(" " + json.dumps(e, indent=1, ensure_ascii=False).replace("\n", "\n ") for e in entries)


def with_entries(text: str, entries: list) -> str:
    """The task file with the entries at its end; what was there stays as it is, byte for byte."""
    try:
        had = json.loads(text)
    except ValueError as e:
        raise PlanError(f"{TASK_FILE} cannot be read: {e}") from None
    if not isinstance(had, list):
        raise PlanError(f"{TASK_FILE} is not a plain list of sprints, so nothing is added to it here")
    cut = text.rindex("]")
    before = text[:cut].rstrip()
    out = before + (",\n" if had else "\n") + rows(entries) + "\n" + text[cut:]
    if json.loads(out) != had + entries:
        raise PlanError(f"{TASK_FILE} would not hold the old sprints and the new ones: nothing is added")
    return out


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def made_hash(parts: dict) -> str:
    """One hash over everything that is made. Two that are alike make the same, to the byte."""
    return sha(json.dumps(parts, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def lists_for_card(made: list) -> list:
    """What the card shows of each sprint."""
    return [{"id": m["id"], "title": m["entry"]["title"], "text": m["text"], "files": m["entry"]["scope"],
             "after": m["entry"]["deps"], "changes_checks": m["entry"].get("changes_checks") or []} for m in made]
