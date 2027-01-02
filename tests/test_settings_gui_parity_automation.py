"""Every coordinator setting can be changed in the GUI (v0.181.295, the owner's rule:
"every setting must be changeable in the GUI").

The coordinator settings page (/ui/automation, automation.html) is drawn from the shared
schema (foundry_automation.schema.FIELDS), and the same schema is the router's allow-list
for automation drafts (foundry_automation.document.validate). So a setting is in the GUI
when (1) the schema lists it and (2) the page's renderer draws its field.

  * test_every_project_field_is_drawn: a Python copy of the renderer's skip rule
    (automation.html schemaFields) and a pin on the JS lines it copies.
  * test_every_settings_read_is_in_the_schema: an AST scan of foundry_coordinator for the
    profile settings it reads (profile.raw tables, Profile table attributes, the names they
    are bound to, helper functions that return a table, DEFAULTS dicts walked over a
    table, profile.limit) against the schema. A read of a new key without a schema entry
    fails here. Typed accessors (Profile.lead_setting, automation.get) are not scanned:
    they raise on a key their defaults table lacks, and those tables are the schema's.
  * the strict loader agrees with the schema, a document with every field at its default
    validates, and the new keys go through import, overlay and the coordinator's reader.
"""

from __future__ import annotations

import ast
import os
import re
import textwrap
import types

import pytest

from foundry_automation import FORMAT
from foundry_automation import document as D
from foundry_automation import project_kind as PK
from foundry_automation import schema as S

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COORD = os.path.join(ROOT, "foundry_coordinator")
PAGE = os.path.join(ROOT, "foundry_router", "ui", "static", "automation.html")


# --------------------------------------------------------------------------- 1. drawn fields

def drawn(fields: list[dict]) -> list[tuple[str, str]]:
    """(kind, key) of every editor automation.html's schemaFields() draws. Keep in step with
    the JS: test_renderer_rule_is_the_one_copied pins the lines this copies."""
    explicit = {f["key"] for f in fields if "*" not in f["key"]}
    out: list[tuple[str, str]] = []
    seen: set = set()
    for f in fields:
        key = f["key"]
        if f["scope"] in ("local", "router"):
            continue
        if f.get("alias_of"):                 # v0.181.304: drawn as the key it stands for
            continue
        if "*" not in key:
            out.append(("field", key))
            continue
        prefix = key[:key.index(".*")] if ".*" in key else ""
        if not prefix:
            continue
        if prefix != "slots" and any(k.startswith(prefix + ".") for k in explicit):
            if key in seen:
                continue
            seen.add(key)
            leaf = key[len(prefix) + 3:]
            out.append(("byname" if leaf else "submap", key))
            continue
        if prefix in seen:
            continue
        seen.add(prefix)
        out.append(("slots" if prefix == "slots" else "map", prefix))
    return out


def _covered_by(f: dict, editors: list[tuple[str, str]]) -> bool:
    key = f.get("alias_of") or f["key"]
    keys = {k for _, k in editors}
    if "*" not in key:
        return ("field", key) in editors
    prefix = key[:key.index(".*")]
    return key in keys or prefix in {k for kind, k in editors if kind in ("map", "slots")}


def test_every_project_field_is_drawn():
    fields = S.schema_json()["fields"]
    editors = drawn(fields)
    missing = [f["key"] for f in fields
               if f["scope"] == "project" and not _covered_by(f, editors)]
    assert not missing, f"schema fields the settings page would not draw: {missing}"
    # the per-lane switch and the per-lane table sit beside the named [lanes] keys
    assert ("byname", "lanes.*.enabled") in editors and ("submap", "lanes.*") in editors
    assert ("field", "lanes.max_dispatches_per_task") in editors


def test_renderer_rule_is_the_one_copied():
    with open(PAGE, encoding="utf-8") as fh:
        page = fh.read()
    i = page.index("function schemaFields()")
    body = page[i:page.index("\nfunction ", i + 10)]
    for line in (
            'if (f.scope === "local" || f.scope === "router") continue;',
            "if (f.alias_of) continue;",
            'if (!f.key.includes("*")) { out.push(',
            'const prefix = f.key.slice(0, f.key.indexOf(".*"));',
            'if (prefix !== "slots" && [...explicit].some(k => k.startsWith(prefix + "."))) {',
            "if (seen.has(f.key)) continue;",
            "const leaf = f.key.slice(prefix.length + 3);",
            'type: leaf ? "byname" : "submap"',
            "if (seen.has(prefix)) continue;",
            'if (prefix === "slots") {',
            'type: "map", item_type: f.type, enum: null,'):
        assert line in body, f"automation.html schemaFields() changed: {line!r} (update drawn())"
    # the two editor kinds are rendered, parsed, set and reset
    for snippet in ('if (f.type === "byname") return bynameHtml(f);',
                    'if (f.type === "submap") return submapVal(f, d);',
                    'if (f.type === "submap") {        // {name: {...}}',
                    'if (f.type === "submap") edit(dd => {',
                    'if (f && f.type === "byname") edit(',
                    'else if (a === "byname-set") bynameSet(t);'):
        assert snippet in page, snippet


# --------------------------------------------------------------------------- 2. settings reads

# Profile attributes that hold one raw table (profile.from_raw)
PROFILE_ATTRS = ("limits", "review", "closeout", "publish", "commit", "foundry", "client",
                 "artifacts", "prompts", "tasks", "lifecycle", "lead_manager", "fast_lane",
                 "automation", "studio_calls")
# names in a table that has named keys too ([lanes]): a constant read of anything else
# there is a setting and needs its own field (lanes.*.x would swallow lanes.aging_seconds)
WILDCARD_NAMES = {"lanes": set(S.KNOWN_LANES)}

# Reads that are not settings of the project profile, each with its reason.
EXCLUDED = {
    "role_rules": "its own part of the automation document, edited on the Rules page "
                  "(foundry_automation.role_rules), not a settings table",
    "publish.force": "read only to refuse it (force pushes are never allowed)",
    "publish.tags": "read only to refuse tags = \"all\"",
}


def _str(n):
    return n.value if isinstance(n, ast.Constant) and isinstance(n.value, str) else None


def _strip(n):
    while True:
        if isinstance(n, ast.BoolOp) and isinstance(n.op, ast.Or):
            n = n.values[0]
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "dict" \
                and len(n.args) == 1:
            n = n.args[0]
        else:
            return n


def _key(n):
    """(receiver, key) of X.get("k") / X.setdefault("k") / X["k"]."""
    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and \
            n.func.attr in ("get", "setdefault") and n.args and _str(n.args[0]) is not None:
        return n.func.value, _str(n.args[0])
    if isinstance(n, ast.Subscript) and _str(n.slice) is not None:
        return n.value, _str(n.slice)
    return None


def _own_nodes(scope):
    """A scope's nodes, not descending into nested functions, lambdas or classes."""
    stack = list(scope.body) if isinstance(scope, ast.Module) else \
        list(ast.iter_child_nodes(scope))
    while stack:
        n = stack.pop()
        yield n
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            stack.extend(ast.iter_child_nodes(n))


class _Scan:
    def __init__(self, tree: ast.Module):
        self.tree = tree
        self.funcs: dict = {}
        self.reads: list = []

    def path(self, n, env):
        """The settings path an expression stands for (() = the raw profile), or None."""
        n = _strip(n)
        if isinstance(n, ast.Attribute) and n.attr == "raw":
            return ()
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "getattr" \
                and len(n.args) >= 2 and _str(n.args[1]) == "raw":
            return ()
        if isinstance(n, ast.Name) and n.id in env:
            return env[n.id]
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and \
                n.value.id == "self" and "self." + n.attr in env:
            return env["self." + n.attr]
        if isinstance(n, ast.Attribute) and n.attr in PROFILE_ATTRS and (
                isinstance(n.value, ast.Attribute) and n.value.attr in ("profile", "p", "prof")
                or isinstance(n.value, ast.Name) and n.value.id in ("profile", "prof")):
            return (n.attr,)
        if isinstance(n, ast.Call):
            f = n.func
            name = f.attr if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) \
                and f.value.id in ("self", "cls") else f.id if isinstance(f, ast.Name) else None
            if name in self.funcs:
                return self.funcs[name]
        k = _key(n)
        if k:
            base = self.path(k[0], env)
            if base is not None:
                return base + (k[1],)
        return None

    def bind(self, scope, env):
        for st in _own_nodes(scope):
            if isinstance(st, ast.Assign) and len(st.targets) == 1 and \
                    isinstance(st.targets[0], ast.Name):
                p = self.path(st.value, env)
                if p is not None:
                    env[st.targets[0].id] = p
            elif isinstance(st, ast.NamedExpr):
                p = self.path(st.value, env)
                if p is not None:
                    env[st.target.id] = p
        return env

    def run(self):
        defs = [n for n in ast.walk(self.tree) if isinstance(n, (ast.FunctionDef,
                                                                 ast.AsyncFunctionDef))]
        for _ in range(2):                     # functions returning a table (settings(), _cp())
            for fn in defs:
                env = self.bind(fn, {})
                for st in _own_nodes(fn):
                    if isinstance(st, ast.Return) and st.value is not None:
                        p = self.path(st.value, env)
                        if p:
                            self.funcs[fn.name] = p
        dicts = {}                             # module-level DEFAULTS = {"k": ...}
        for st in self.tree.body:
            tg = st.targets[0] if isinstance(st, ast.Assign) else \
                st.target if isinstance(st, ast.AnnAssign) else None
            if isinstance(tg, ast.Name) and isinstance(st.value, ast.Dict) and st.value.keys \
                    and all(_str(k) is not None for k in st.value.keys):
                dicts[tg.id] = [_str(k) for k in st.value.keys]
        selfenv = {}                           # self.cfg = dict(profile.raw.get("x") or {})
        for st in ast.walk(self.tree):
            if isinstance(st, ast.Assign) and len(st.targets) == 1 and \
                    isinstance(st.targets[0], ast.Attribute) and \
                    isinstance(st.targets[0].value, ast.Name) and st.targets[0].value.id == "self":
                p = self.path(st.value, {})
                if p:
                    selfenv["self." + st.targets[0].attr] = p
        for scope in defs + [self.tree]:
            env = dict(selfenv)
            if not isinstance(scope, ast.Module) and "raw" in {a.arg for a in scope.args.args}:
                env["raw"] = ()                # from_raw(raw, path), startup_overlay(.., raw)
            env = self.bind(scope, env)
            for n in _own_nodes(scope):
                k = _key(n)
                if k:
                    base = self.path(k[0], env)
                    if base is not None:
                        self.reads.append((base + (k[1],), n.lineno))
                if isinstance(n, ast.Compare) and len(n.ops) == 1 and \
                        isinstance(n.ops[0], (ast.In, ast.NotIn)) and _str(n.left) is not None:
                    base = self.path(n.comparators[0], env)
                    if base is not None:
                        self.reads.append((base + (_str(n.left),), n.lineno))
                if isinstance(n, (ast.comprehension, ast.For)) and isinstance(n.target, ast.Name):
                    self._dict_walk(n, scope, env, dicts)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and \
                        n.func.attr == "limit" and n.args and _str(n.args[0]) and \
                        isinstance(n.func.value, ast.Attribute) and \
                        n.func.value.attr in ("profile", "p"):
                    self.reads.append((("limits", _str(n.args[0])), n.lineno))
        return self.reads

    def _dict_walk(self, n, scope, env, dicts):
        """`{k: raw[k] for k in DEFAULTS if k in raw}`: every DEFAULTS key is read."""
        it = n.iter
        if isinstance(it, ast.Call) and isinstance(it.func, ast.Attribute) and \
                it.func.attr in ("keys", "items"):
            it = it.func.value
        if not (isinstance(it, ast.Name) and it.id in dicts):
            return
        var = n.target.id
        for m in ast.walk(n if isinstance(n, ast.For) else scope):
            recv = None
            if isinstance(m, ast.Subscript) and isinstance(m.slice, ast.Name) and \
                    m.slice.id == var:
                recv = m.value
            elif isinstance(m, ast.Call) and isinstance(m.func, ast.Attribute) and \
                    m.func.attr == "get" and m.args and isinstance(m.args[0], ast.Name) and \
                    m.args[0].id == var:
                recv = m.func.value
            elif isinstance(m, ast.Compare) and isinstance(m.left, ast.Name) and m.left.id == var:
                recv = m.comparators[0]
            base = self.path(recv, env) if recv is not None else None
            if base:
                self.reads += [(base + (k,), getattr(m, "lineno", 0)) for k in dicts[it.id]]


def scan_source(src: str) -> list[tuple[tuple, int]]:
    return _Scan(ast.parse(src)).run()


def scan_tree(root: str = COORD) -> dict[str, list[str]]:
    """dotted settings path -> where it is read."""
    out: dict = {}
    for dp, _dn, fns in os.walk(root):
        for fn in fns:
            if not fn.endswith(".py"):
                continue
            p = os.path.join(dp, fn)
            with open(p, encoding="utf-8") as fh:
                for path, line in scan_source(fh.read()):
                    if path:
                        out.setdefault(".".join(path), []).append(
                            f"{os.path.relpath(p, ROOT)}:{line}")
    return out


def declared(key: str) -> bool:
    """The schema describes this settings path (or a table / map / list field above it)."""
    segs = key.split(".")
    if len(segs) == 1:
        return key in S.TABLES_BY_NAME or key in S.FIELDS_BY_KEY or \
            any(f.key.startswith(key + ".") for f in S.FIELDS)
    explicit = {f.key for f in S.FIELDS if "*" not in f.key}
    for i in range(len(segs), 0, -1):
        f = S.find_field(".".join(segs[:i]))
        if f is None:
            continue
        if "*" in f.key:
            prefix = f.key[:f.key.index(".*")]
            if any(k.startswith(prefix + ".") for k in explicit):
                name = segs[len(prefix.split("."))]
                if name not in WILDCARD_NAMES.get(prefix, set()):
                    return False
        return i == len(segs) or f.type in ("table", "map", "list")
    return any(f.key.startswith(key + ".") for f in S.FIELDS)


def _excluded(key: str) -> bool:
    return any(key == e or key.startswith(e + ".") for e in EXCLUDED)


def test_every_settings_read_is_in_the_schema():
    reads = scan_tree()
    missing = {k: v[:3] for k, v in sorted(reads.items())
               if not _excluded(k) and not declared(k)}
    assert not missing, ("foundry_coordinator reads settings the schema does not list (add a "
                         "field to foundry_automation/schema.py, or an EXCLUDED entry with its "
                         f"reason): {missing}")


def test_exclusions_are_still_read():
    reads = scan_tree()
    stale = [e for e in EXCLUDED if not any(k == e or k.startswith(e + ".") for k in reads)]
    assert not stale, f"EXCLUDED entries nothing reads any more: {stale}"


def test_the_scan_sees_each_access_pattern():
    src = textwrap.dedent('''
        DEFAULTS = {"alpha": 1, "beta": 2}

        def settings(profile):
            raw = (getattr(profile, "raw", None) or {}).get("tbl_d") or {}
            return {k: raw[k] for k in DEFAULTS if k in raw}

        class Adapter:
            def __init__(self, profile):
                self.cfg = dict(profile.raw.get("tbl_c") or {})

            def _cp(self, pid):
                P = self.c.projects[pid]
                return dict((getattr(P.profile, "raw", None) or {}).get("tbl_f") or {})

            def a(self, P):
                cfg = P.profile.raw.get("tbl_a") or {}
                if "k_in" not in cfg:
                    return cfg.get("k_get", 3)
                return (P.profile.raw.get("tbl_b") or {}).get("k_chain") is False

            def b(self, P):
                return self.cfg.get("k_self"), self._cp(P.id).get("k_func"), \\
                    P.profile.review.get("k_attr"), P.profile.limit("k_limit", 30), \\
                    settings(P.profile)["alpha"]
        ''')
    got = {".".join(p) for p, _ in scan_source(src)}
    for want in ("tbl_a.k_in", "tbl_a.k_get", "tbl_b.k_chain", "tbl_c.k_self", "tbl_f.k_func",
                 "review.k_attr", "limits.k_limit", "tbl_d.alpha", "tbl_d.beta"):
        assert want in got, (want, sorted(got))
    # a planted read of a key nobody declared is reported
    assert not declared("approval.brand_new_key")
    assert not declared("lanes.brand_new_key")        # not a lane name: needs its own field
    assert declared("lanes.visual.capture_globs")      # a lane's own table (lanes.*)
    assert declared("approval.visual_rounds_max") and declared("skills.preload_by_task")


# --------------------------------------------------------------------------- 3. loader + flow

STRICT = {"lifecycle": S.lifecycle_table, "lead_manager": S.lead_manager_table,
          "fast_lane": S.fast_lane_table, "studio_calls": S.studio_calls_table,
          "automation": S.automation_table,
          "software": lambda path, raw: PK.validate(path, {"software": raw})}


@pytest.mark.parametrize("table", sorted(STRICT))
def test_strict_loader_accepts_every_schema_key(table):
    keys = [f for f in S.FIELDS if f.table == table and f.key.count(".") == 1]
    assert keys
    for f in keys:
        STRICT[table]("t", {f.name: f.default})        # raises "unknown [table] keys" if not


def test_strict_tables_all_have_a_validator_here():
    strict = {t.table for t in S.TABLES if t.strict}
    assert strict - set(STRICT) <= {"client_roles"}, strict - set(STRICT)


# a default that is a "not set" marker outside its own range (the reset button clears it)
# (a project's own profile names its folders: an empty list in the document is refused)
UNSET_DEFAULTS = {"approval.visual_rounds_max": 1, "workspace.allowed_dirs": ["src"]}


def test_a_document_with_every_field_at_its_default_validates():
    settings: dict = {"roles": {"implementer": "Foundry-Kilo-Implementer"}}
    for f in S.FIELDS:
        if f.scope != "project" or "*" in f.key or f.locked or "." not in f.key:
            continue
        if f.table == "software":              # never beside [roblox] (test_projects_v429g.py)
            continue
        D._set_path(settings, f.key, UNSET_DEFAULTS.get(f.key, f.default))
    r = D.validate({"format": FORMAT, "project": "p", "settings": settings}, "p")
    assert r["ok"], r["errors"][:10]
    assert not [w for w in r["warnings"] if w["code"] == "unknown_key"], r["warnings"][:10]


def test_new_keys_reach_the_coordinator():
    from foundry_coordinator import profile as PR
    from foundry_coordinator.config_pull import ConfigPuller
    from foundry_coordinator import visual_approval as VA

    raw = {"schema_version": 1, "id": "p", "workspace": {"path": ".", "allowed_dirs": ["src"]},
           "adapter": {"module": "x:Y"}, "roles": {"implementer": "I"},
           "config_pull": {"enabled": True, "interval_seconds": 60,
                           "kilo_config": "C:/x/kilo.jsonc"},
           "services": {"router": {"url": "http://192.168.0.2:11435/health"}},
           "training": {"spool": "C:/spool"}}
    doc, dropped, _ = D.import_profile(raw)
    # machine paths stay on the machine; behaviour goes to the router
    assert {"config_pull.kilo_config", "services.router.url", "training.spool"} <= set(dropped)
    assert "services" not in doc["settings"]
    doc["settings"]["config_pull"] = {"kilo_config_apply": False}
    doc["settings"]["lifecycle"] = {"runtime_bind_window_s": 900}
    doc["settings"]["approval"] = {"visual_rounds_max": 3, "visual_batch_frames": 25}
    doc["settings"]["lanes"] = {"enabled": True, "visual": {"enabled": True}}
    assert D.validate(doc, "p")["ok"], D.validate(doc, "p")["errors"]
    merged = D.overlay(raw, doc)
    assert merged["config_pull"] == {"enabled": True, "interval_seconds": 60,
                                     "kilo_config": "C:/x/kilo.jsonc", "kilo_config_apply": False}
    prof = PR.from_raw(merged, os.path.join(ROOT, "project.toml"))   # the strict loader takes it
    assert prof.lifecycle["runtime_bind_window_s"] == 900
    puller = types.SimpleNamespace(_cp=lambda pid: dict(prof.raw.get("config_pull") or {}))
    assert ConfigPuller.kilo_regen(puller, "p") is False
    P = types.SimpleNamespace(profile=prof)
    assert VA._round_limits(P) == (2, 3)
    # unset stays exactly today's behaviour
    assert PR.from_raw(raw, os.path.join(ROOT, "project.toml")).lifecycle[
        "runtime_bind_window_s"] == 1800


def test_machine_paths_are_declared_local():
    # the local ones are documented in the schema, never drawn (scope local)
    local = {f.key for f in S.FIELDS if f.scope == "local"}
    for k in ("config_pull.kilo_config", "training.spool", "training.auto.store",
              "animaluprising.stylua", "services.*.url", "services.*.host", "services.*.port"):
        assert k in local, k
    assert S.find_field("config_pull.kilo_config_apply").scope == "project"
    assert not re.search(r"kilo_config_apply", "".join(D.local_paths(
        {"config_pull": {"kilo_config_apply": True}})))
