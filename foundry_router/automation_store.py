"""Automation config store: versioned coordinator settings and role rules.

One draft per project (edited by the GUI) and an append-only list of
revisions; the highest revision is the deployed one. Rollback appends a copy
of an older revision. The coordinator pulls the deployed revision
(GET /v1/foundry/control/config) and reports what it applied.

Documents are validated with the shared schema (foundry_automation), the same
code the coordinator's profile loader uses. Secrets and machine bootstrap
values (URLs, env-var names, workspace path) are never stored here.

Contract: side-session notes revamp/config_api.md.
"""

from __future__ import annotations

import copy
import json
import re
import threading
import time
import tomllib
from typing import Any, Optional

from foundry_automation import FORMAT, ROUTER_DOC
from foundry_automation import document as D
from foundry_automation import role_rules as RR
from foundry_automation.schema import schema_json

from .configops import REDACTED

_PROJECT = re.compile(r"^(_router|[a-z0-9][a-z0-9._-]{0,63})\Z")

DDL = (
    """CREATE TABLE IF NOT EXISTS automation_drafts (
      project TEXT PRIMARY KEY, doc TEXT, etag TEXT, base_rev INTEGER,
      updated_ts REAL, actor TEXT)""",
    """CREATE TABLE IF NOT EXISTS automation_revisions (
      project TEXT, rev INTEGER, doc TEXT, hash TEXT, ts REAL, actor TEXT, note TEXT,
      source TEXT, rollback_of INTEGER, PRIMARY KEY (project, rev))""",
    """CREATE TABLE IF NOT EXISTS automation_audit (
      id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, project TEXT, actor TEXT, action TEXT,
      rev INTEGER, detail TEXT)""",
    "CREATE INDEX IF NOT EXISTS idx_automation_audit ON automation_audit(project, id)",
    """CREATE TABLE IF NOT EXISTS automation_applied (
      id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, project TEXT, source_id TEXT,
      rev INTEGER, hash TEXT, status TEXT, detail TEXT, restart_needed TEXT)""",
    "CREATE INDEX IF NOT EXISTS idx_automation_applied ON automation_applied(project, id)",
)


class StoreError(ValueError):
    def __init__(self, message: str, code: str = "invalid", status: int = 400, **extra):
        super().__init__(message)
        self.code = code
        self.status = status
        self.extra = extra


def _j(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, default=str)


def _uj(v: Optional[str], default: Any = None) -> Any:
    try:
        return json.loads(v) if v else default
    except ValueError:
        return default


def slot_place_conflict(doc: dict, slot: str) -> str:
    """v0.181.367: why this slot cannot have the place it is given ('' = it can): its gates use
    that place as the TEST place, so it is never LIVE or on a never-sync or never-publish list."""
    from foundry_automation import roblox_settings as RS
    s = (doc or {}).get("settings") or {}
    row = ((s.get("slots") or {}).get(slot)) or {}
    if not RS.place_ids({}, row).get("test_place"):
        return ""
    ids = RS.place_ids(s, {**row, "id": slot})
    if ids["test_place"] in (ids.get("never") or []):
        return (f"{slot}: place {ids['test_place']} is on the never-publish list (the project's "
                "or the slot's own): give the slot a place of its own")
    if ids.get("test_universe") and ids["test_universe"] == ids.get("live_universe"):
        return (f"{slot}: universe {ids['test_universe']} is the project's LIVE universe: give "
                "the slot a private experience of its own")
    return ""


def check_project(project: str) -> str:
    p = str(project or "").strip()
    if not _PROJECT.match(p):
        raise StoreError(f"bad project id {p[:40]!r}", "bad_project")
    return p


def _marks(old: Any, new: Any, path: str = "") -> list[str]:
    """Where `new` holds the mark of a hidden value and `old` does not have that same text."""
    if isinstance(new, dict):
        old = old if isinstance(old, dict) else {}
        return [p for k, v in new.items() for p in _marks(old.get(k), v, f"{path}.{k}" if path else str(k))]
    if isinstance(new, list):
        old = old if isinstance(old, list) else []
        return [p for i, v in enumerate(new)
                for p in _marks(old[i] if i < len(old) else None, v, f"{path}[{i}]")]
    return [path] if isinstance(new, str) and REDACTED in new and new != old else []


def _refuse_marks(old: Any, new: Any) -> None:
    at = _marks(old, new)
    if at:
        raise StoreError(f"{', '.join(at[:5])}: this holds {REDACTED}, the mark of a hidden value, so "
                         "nothing was stored. Type the value there, or reload the page", "hidden_value", 422)


class AutomationStore:
    def __init__(self, db, clock=time.time):
        self.db = db
        self.clock = clock
        self._lock = threading.RLock()
        for stmt in DDL:
            db.execute(stmt)

    # -- audit ---------------------------------------------------------------------

    def _audit(self, project: str, actor: str, action: str, rev: Optional[int] = None,
               detail: Any = "") -> None:
        self.db.execute("INSERT INTO automation_audit (ts, project, actor, action, rev, detail) "
                        "VALUES (?,?,?,?,?,?)",
                        (self.clock(), project, (actor or "")[:80], action, rev,
                         detail if isinstance(detail, str) else _j(detail)[:4000]))

    def audit(self, project: str, limit: int = 100) -> list[dict]:
        rows = self.db.query("SELECT ts, actor, action, rev, detail FROM automation_audit "
                             "WHERE project=? ORDER BY id DESC LIMIT ?",
                             (check_project(project), max(1, min(int(limit), 1000))))
        for r in rows:
            r["detail"] = _uj(r["detail"], r["detail"]) if r["detail"] else ""
        return rows

    # -- revisions -----------------------------------------------------------------

    def _latest(self, project: str) -> Optional[dict]:
        r = self.db.query_one("SELECT * FROM automation_revisions WHERE project=? "
                              "ORDER BY rev DESC LIMIT 1", (project,))
        if r:
            r["doc"] = _uj(r["doc"], {})
        return r

    def deployed(self, project: str) -> Optional[dict]:
        """The deployed revision {rev, hash, ts, actor, note, source, doc} or None."""
        return self._latest(check_project(project))

    def revisions(self, project: str, limit: int = 50) -> list[dict]:
        return self.db.query("SELECT rev, hash, ts, actor, note, source, rollback_of FROM "
                             "automation_revisions WHERE project=? ORDER BY rev DESC LIMIT ?",
                             (check_project(project), max(1, min(int(limit), 500))))

    def revision(self, project: str, rev: int) -> dict:
        r = self.db.query_one("SELECT * FROM automation_revisions WHERE project=? AND rev=?",
                              (check_project(project), int(rev)))
        if not r:
            raise StoreError(f"{project} has no revision {rev}", "not_found", 404)
        r["doc"] = _uj(r["doc"], {})
        return r

    def _append(self, project: str, doc: dict, actor: str, note: str, source: str,
                rollback_of: Optional[int] = None) -> dict:
        with self._lock:
            last = self._latest(project)
            rev = (last["rev"] if last else 0) + 1
            h = D.doc_hash(doc)
            ts = self.clock()
            self.db.execute("INSERT INTO automation_revisions (project, rev, doc, hash, ts, actor, "
                            "note, source, rollback_of) VALUES (?,?,?,?,?,?,?,?,?)",
                            (project, rev, _j(doc), h, ts, (actor or "")[:80], (note or "")[:500],
                             source, rollback_of))
            try:
                # v0.181.351 (C-3): who switched a slot off (or on again), kept on its machine
                # for a Windows slot's /ready; every deployed revision comes through here
                from .machines import note_slot_switches
                note_slot_switches(self.db, project, last["doc"] if last else None, doc,
                                   actor, rev, ts)
            except Exception as e:                               # noqa: BLE001
                # a store on its own has no machines table; anything else is logged
                if "no such table" not in str(e):
                    import logging
                    logging.getLogger(__name__).warning(
                        "slot switch-off marker not kept for %s rev %s: %s", project, rev, e)
        return {"rev": rev, "hash": h, "ts": ts}

    # -- drafts --------------------------------------------------------------------

    def _draft_row(self, project: str) -> Optional[dict]:
        r = self.db.query_one("SELECT * FROM automation_drafts WHERE project=?", (project,))
        if r:
            r["doc"] = _uj(r["doc"], {})
        return r

    def _write_draft(self, project: str, doc: dict, base_rev: Optional[int], actor: str) -> str:
        etag = D.doc_hash({"draft": doc, "n": time.time_ns()})
        self.db.execute(
            "INSERT INTO automation_drafts (project, doc, etag, base_rev, updated_ts, actor) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(project) DO UPDATE SET doc=excluded.doc, "
            "etag=excluded.etag, base_rev=excluded.base_rev, updated_ts=excluded.updated_ts, "
            "actor=excluded.actor",
            (project, _j(doc), etag, base_rev, self.clock(), (actor or "")[:80]))
        return etag

    def draft(self, project: str, actor: str = "") -> dict:
        project = check_project(project)
        with self._lock:
            row = self._draft_row(project)
            if row is None:
                dep = self._latest(project)
                doc = copy.deepcopy(dep["doc"]) if dep else D.empty(project)
                self._write_draft(project, doc, dep["rev"] if dep else None, actor or "system")
                row = self._draft_row(project)
        dep = self._latest(project)
        return {"project": project, "doc": row["doc"], "etag": row["etag"],
                "base_rev": row["base_rev"], "updated_ts": row["updated_ts"],
                "updated_by": row["actor"],
                "dirty": D.canonical(row["doc"]) != D.canonical(dep["doc"] if dep else None)}

    def _hard_refusals(self, project: str, doc: Any) -> list[dict]:
        """Problems that refuse a save outright (nothing stored): not a
        document, local-only keys, literal secrets."""
        if not isinstance(doc, dict) or not isinstance(doc.get("settings", {}), dict):
            return [{"path": "", "message": "the document must be an object with 'settings'",
                     "code": "invalid"}]
        v = D.validate(doc, project)
        return [e for e in v["errors"] if e["code"] in ("local_key", "secret")
                or e["path"] in ("format", "project")]

    def _normalise(self, project: str, doc: dict) -> dict:
        doc = copy.deepcopy(doc)
        doc.setdefault("format", FORMAT)
        doc["project"] = project
        doc.setdefault("settings", {})
        if project != ROUTER_DOC:
            doc.setdefault("role_rules", RR.all_defaults())
        return doc

    @staticmethod
    def _same_kind(project: str, was: Any, now: Any) -> None:
        """A project keeps its kind (v0.181.432): a game's settings never get [software], and a
        project that has it never loses it."""
        from foundry_automation import project_kind as PK
        why = "" if project == ROUTER_DOC else PK.change_problem(
            (was or {}).get("settings"), (now or {}).get("settings") or {})
        if why:
            raise StoreError(why, "project_kind", 422, validation={
                "ok": False, "errors": [{"path": PK.TABLE, "message": why, "code": "project_kind"}],
                "warnings": []})

    def software_projects(self) -> list[str]:
        """The projects that are not games (v0.181.432), by their deployed settings or their draft."""
        from foundry_automation.project_kind import is_software
        out = []
        for p in self.projects():
            dep, row = self._latest(p["project"]), self._draft_row(p["project"])
            if any(is_software(((x or {}).get("doc") or {}).get("settings") or {}) for x in (dep, row)):
                out.append(p["project"])
        return out

    def save_draft(self, project: str, doc: Any, etag: str, actor: str, guard=None) -> dict:
        """guard(before, after), when given, runs under the store's lock once the etag
        matched and may raise to refuse the save (v0.181.318: a project owner's limits)."""
        project = check_project(project)
        if isinstance(doc, dict):
            doc = self._normalise(project, doc)
        hard = self._hard_refusals(project, doc)
        if hard:
            raise StoreError("the draft has settings the router never stores", "invalid", 422,
                             validation={"ok": False, "errors": hard, "warnings": []})
        with self._lock:
            cur = self.draft(project, actor)
            if not etag or etag != cur["etag"]:
                raise StoreError("the draft changed since you loaded it", "etag_mismatch", 409,
                                 current_etag=cur["etag"])
            self._same_kind(project, cur["doc"], doc)
            if guard is not None:
                guard(cur["doc"], doc)
            _refuse_marks(cur["doc"], doc)
            new = self._write_draft(project, doc, cur["base_rev"], actor)
        val = self.validate(project, doc)
        self._audit(project, actor, "draft_saved", cur["base_rev"],
                    {"changes": len(D.diff(cur["doc"], doc)), "ok": val["ok"]})
        return {"etag": new, "validation": val}

    def reset_draft(self, project: str, rev: Optional[int], actor: str, guard=None) -> dict:
        project = check_project(project)
        with self._lock:
            if rev is None:
                dep = self._latest(project)
                doc, base = (copy.deepcopy(dep["doc"]), dep["rev"]) if dep else (D.empty(project), None)
            else:
                r = self.revision(project, rev)
                doc, base = self._slots_where_they_are(project, r["doc"])[0], r["rev"]
            if guard is not None:
                guard(self.draft(project, actor)["doc"], doc)
            self._write_draft(project, doc, base, actor)
        self._audit(project, actor, "draft_reset", base)
        return self.draft(project, actor)

    # -- validate / import ---------------------------------------------------------

    def validate(self, project: str, doc: Any = None) -> dict:
        project = check_project(project)
        if doc is None:
            doc = self.draft(project)["doc"]
        v = D.validate(doc, project)
        dep = self._latest(project)
        v["restart_needed"] = D.restart_needed(dep["doc"] if dep else None, doc) \
            if isinstance(doc, dict) else []
        if project != ROUTER_DOC and isinstance(doc, dict) and isinstance(
                doc.get("role_rules"), dict) and not any(
                e["path"].startswith("role_rules") for e in v["errors"]):
            v["effective_role_rules"] = {r: RR.normalize(r, doc["role_rules"].get(r))
                                         for r in RR.RULE_ROLES}
        return v

    def import_profile(self, project: str, toml_text: str, actor: str,
                       dry_run: bool = False, guard=None) -> dict:
        project = check_project(project)
        if project == ROUTER_DOC:
            raise StoreError("import a project profile into a project document", "bad_project")
        try:
            raw = tomllib.loads(toml_text)
        except tomllib.TOMLDecodeError as e:
            raise StoreError(f"not valid TOML: {e}", "bad_toml") from None
        if raw.get("id") and raw["id"] != project:
            raise StoreError(f"the profile is for {raw['id']!r}, not {project!r}",
                             "project_mismatch", 409)
        doc, dropped, notes = D.import_profile(raw, project)
        val = self.validate(project, doc)
        out = {"doc": doc, "dropped_local": dropped, "notes": notes, "validation": val}
        if dry_run:
            return out
        hard = self._hard_refusals(project, doc)
        if hard:
            raise StoreError("the profile has secrets in it", "invalid", 422,
                             validation={"ok": False, "errors": hard, "warnings": []})
        with self._lock:
            live = self._latest(project)
            self._same_kind(project, live["doc"] if live else None, doc)
            cur = self._draft_row(project)
            if guard is not None:
                guard(self.draft(project, actor)["doc"], doc)
            _refuse_marks(cur["doc"] if cur else None, doc)
            out["etag"] = self._write_draft(project, doc, cur["base_rev"] if cur else None, actor)
        self._audit(project, actor, "import", None, {"dropped_local": dropped, "ok": val["ok"]})
        return out

    # -- deploy / rollback ---------------------------------------------------------

    def _slots_where_they_are(self, project: str, doc: dict) -> tuple[dict, list]:
        """An older document with the slots Access → Machines moved since then left where they are
        (only Assign to moves a slot): (document, the slots kept)."""
        try:
            rows = self.db.query("SELECT slot, project FROM machines WHERE kind='slot' AND slot != ''")
        except Exception as e:                                   # noqa: BLE001
            if "no such table" not in str(e):     # a store on its own has no machines
                raise
            return doc, []
        at: dict[str, set] = {}
        for r in rows:
            at.setdefault(r["slot"], set()).add(str(r["project"] or ""))
        live = self._latest(project)
        now = (((live or {}).get("doc") or {}).get("settings") or {}).get("slots") or {}
        was = (doc.get("settings") or {}).get("slots") or {}
        gone = [s for s in was if s not in now and s in at and project not in at[s]]
        back = [s for s in now if s not in was and project in at.get(s, ())]
        if not gone and not back:
            return doc, []
        doc = copy.deepcopy(doc)
        slots = {**{s: v for s, v in was.items() if s not in gone},
                 **{s: copy.deepcopy(now[s]) for s in back}}
        doc.setdefault("settings", {})["slots"] = slots
        if not slots:
            doc["settings"].pop("slots")
        return doc, sorted(gone + back)

    def deploy(self, project: str, etag: str, note: str, actor: str, guard=None) -> dict:
        project = check_project(project)
        with self._lock:
            cur = self.draft(project, actor)
            if not etag or etag != cur["etag"]:
                raise StoreError("the draft changed since you loaded it", "etag_mismatch", 409,
                                 current_etag=cur["etag"])
            live = self._latest(project)
            if guard is not None:
                guard(live["doc"] if live else None, cur["doc"])
            _refuse_marks(live["doc"] if live else None, cur["doc"])
            val = self.validate(project, cur["doc"])
            if not val["ok"]:
                self._audit(project, actor, "validate_failed", None,
                            {"errors": val["errors"][:20]})
                raise StoreError("the draft does not validate", "invalid", 422, validation=val)
            dep = self._latest(project)
            self._same_kind(project, dep["doc"] if dep else None, cur["doc"])
            if dep and D.canonical(dep["doc"]) == D.canonical(cur["doc"]):
                return {"rev": dep["rev"], "hash": dep["hash"], "ts": dep["ts"],
                        "unchanged": True}
            out = self._append(project, cur["doc"], actor, note, "deploy")
            self.db.execute("UPDATE automation_drafts SET base_rev=? WHERE project=?",
                            (out["rev"], project))
        self._audit(project, actor, "deploy", out["rev"],
                    {"note": note, "changes": len(D.diff(dep["doc"] if dep else None,
                                                         cur["doc"])),
                     "restart_needed": val.get("restart_needed") or []})
        out["restart_needed"] = val.get("restart_needed") or []
        return out

    def put_slot(self, project: str, slot: str, settings: Optional[dict], actor: str,
                 note: str = "", remove: tuple = (), undo: bool = False) -> dict:
        """Add, change (settings) or remove (None) one Studio slot as a new DEPLOYED revision,
        and the same in an open draft, so a later deploy of that draft keeps it (Access →
        Machines, machines.py). Needs a deployed revision to build on. `undo`: settings the slot
        had before are put back as they were (a failed move never leaves it nowhere)."""
        project = check_project(project)
        if project == ROUTER_DOC:
            raise StoreError("slots belong to a project", "bad_project")
        with self._lock:
            dep = self._latest(project)
            if not dep:
                raise StoreError(f"{project} has no deployed settings yet: deploy them once on "
                                 "the Automation page (or import the coordinator's profile)",
                                 "no_revision", 409)

            def apply(doc: dict) -> dict:
                doc = copy.deepcopy(doc)
                slots = doc.setdefault("settings", {}).setdefault("slots", {})
                if settings is None:
                    slots.pop(slot, None)
                    if not slots:
                        doc["settings"].pop("slots", None)
                else:
                    slots[slot] = {**(slots.get(slot) or {}), **settings}
                    for k in remove:          # v0.181.325: a key taken out again
                        slots[slot].pop(k, None)
                return doc
            new = apply(dep["doc"])
            if D.canonical(new) == D.canonical(dep["doc"]):
                return {"rev": dep["rev"], "hash": dep["hash"], "unchanged": True}
            if not undo and settings and any(k in settings for k in ("place_id", "universe_id",
                                                        "rojo_never_place_ids")):
                why = slot_place_conflict(new, slot)       # v0.181.367
                if why:
                    raise StoreError(why, "live_place", 409)
            val = D.validate(new, project)
            mine = [e for e in val["errors"] if e["path"].startswith("slots")]
            if mine:
                raise StoreError("; ".join(e["message"] for e in mine), "invalid", 422,
                                 validation={"ok": False, "errors": mine, "warnings": []})
            out = self._append(project, new, actor, note or f"slot {slot}", "machines")
            row = self._draft_row(project)
            if row is not None:
                self._write_draft(project, apply(row["doc"]), row["base_rev"], row["actor"])
        self._audit(project, actor, "slot_" + ("removed" if settings is None else "set"),
                    out["rev"], {"slot": slot})
        return out

    def rollback(self, project: str, rev: int, note: str, actor: str,
                 reset_draft: bool = True, guard=None) -> dict:
        """guard(before, after) runs under the lock for the deployed document and, with
        reset_draft, for the draft (v0.181.318)."""
        project = check_project(project)
        old = self.revision(project, rev)
        with self._lock:
            doc, kept = self._slots_where_they_are(project, old["doc"])
            val = D.validate(doc, project)
            if not val["ok"]:
                raise StoreError(f"revision {rev} no longer validates", "invalid", 422,
                                 validation=val)
            live = self._latest(project)
            if guard is not None:
                guard(live["doc"] if live else None, doc)
                if reset_draft:
                    guard(self.draft(project, actor)["doc"], doc)
            if live and D.canonical(live["doc"]) == D.canonical(doc):
                # already live: a new revision with the same hash would never be reported applied
                if reset_draft:
                    self._write_draft(project, doc, live["rev"], actor)
                return {"rev": live["rev"], "hash": live["hash"], "ts": live["ts"],
                        "unchanged": True, "slots_kept": kept}
            note = note or f"rollback to {rev}"
            if kept:
                note += f" (slots kept as assigned now: {', '.join(kept)})"
            out = self._append(project, doc, actor, note, "rollback", rollback_of=int(rev))
            out["slots_kept"] = kept
            if reset_draft:
                self._write_draft(project, doc, out["rev"], actor)
        self._audit(project, actor, "rollback", out["rev"], {"rollback_of": int(rev),
                                                             "note": note})
        return out

    # -- diff ----------------------------------------------------------------------

    def _resolve(self, project: str, which: str) -> Optional[dict]:
        w = str(which or "").strip()
        if w == "draft":
            return self.draft(project)["doc"]
        if w in ("deployed", ""):
            dep = self._latest(project)
            return dep["doc"] if dep else None
        try:
            return self.revision(project, int(w))["doc"]
        except ValueError:
            raise StoreError("from/to must be draft, deployed or a revision number") from None

    def diff(self, project: str, frm: str = "deployed", to: str = "draft") -> dict:
        project = check_project(project)
        return {"from": frm, "to": to,
                "changes": D.diff(self._resolve(project, frm), self._resolve(project, to))}

    # -- coordinator reports -------------------------------------------------------

    def record_applied(self, project: str, source_id: str, rev: Any, hash_: str, status: str,
                       detail: str = "", restart_needed: Optional[list] = None) -> dict:
        project = check_project(project)
        if status not in ("applied", "rejected", "pending"):
            raise StoreError("status must be applied, rejected or pending")
        try:
            rev = int(rev)
        except (TypeError, ValueError):
            raise StoreError("rev must be a revision number") from None
        rn = [str(x)[:120] for x in (restart_needed or [])][:100]
        self.db.execute("INSERT INTO automation_applied (ts, project, source_id, rev, hash, "
                        "status, detail, restart_needed) VALUES (?,?,?,?,?,?,?,?)",
                        (self.clock(), project, str(source_id or "")[:120], rev,
                         str(hash_ or "")[:32], status, str(detail or "")[:4000], _j(rn)))
        if status != "pending":
            self._audit(project, f"coordinator:{source_id}"[:80], status, rev,
                        {"detail": str(detail or "")[:1000], "restart_needed": rn})
        return {"ok": True}

    def applied(self, project: str, limit: int = 50) -> list[dict]:
        rows = self.db.query("SELECT ts, source_id, rev, hash, status, detail, restart_needed "
                             "FROM automation_applied WHERE project=? ORDER BY id DESC LIMIT ?",
                             (check_project(project), max(1, min(int(limit), 500))))
        for r in rows:
            r["restart_needed"] = _uj(r["restart_needed"], [])
        return rows

    # -- overview ------------------------------------------------------------------

    def project_names(self) -> list[str]:
        """Every project's name (and the router's own document), nothing else read."""
        names = {r["project"] for r in self.db.query(
            "SELECT project FROM automation_drafts UNION SELECT project FROM "
            "automation_revisions")}
        names.add(ROUTER_DOC)
        return sorted(names)

    def projects(self) -> list[dict]:
        names = {r["project"] for r in self.db.query(
            "SELECT project FROM automation_drafts UNION SELECT project FROM "
            "automation_revisions")}
        names.add(ROUTER_DOC)
        out = []
        for p in sorted(names):
            dep = self._latest(p)
            row = self._draft_row(p)
            last = self.applied(p, 1)
            out.append({
                "project": p,
                "deployed_rev": dep["rev"] if dep else None,
                "deployed_ts": dep["ts"] if dep else None,
                "deployed_by": dep["actor"] if dep else None,
                "draft_etag": row["etag"] if row else None,
                "draft_dirty": bool(row) and D.canonical(row["doc"]) != D.canonical(
                    dep["doc"] if dep else None),
                "applied": last[0] if last else None,
            })
        return out

    @staticmethod
    def schema() -> dict:
        return schema_json()
