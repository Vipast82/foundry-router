"""Configuration operations: history and rollback, state snapshots,
export/import, and non-secret diagnostic bundles.

History    every saved config.yaml state is a version (raw YAML, so ${VAR}
           references stay as written; literal secrets are <redacted>, and a
           restore takes them from the current config), with the top-level
           sections it changed. Restoring a version is itself a save (so it can be undone)
           and applies what can change live; the rest is listed as "restart
           to apply".
Snapshots  personas, pause switches, tool and model overrides aren't in
           config.yaml; they are snapshotted before bulk changes (an import,
           a profile apply) and can be restored.
Export     one JSON bundle: config (secrets redacted unless asked for),
           personas, pauses, overrides. Import merges it back; a redacted
           value never overwrites the real one already configured.
Diagnostics a zip for troubleshooting: versions, status, health, budgets,
           recent events and request metadata. No secrets (redacted by key
           name AND by value) and no prompts or images.
"""

from __future__ import annotations

import copy
import difflib
import io
import json
import logging
import os
import platform
import re
import sys
import zipfile
from typing import Any, Optional

import yaml

from .db import utcnow

log = logging.getLogger(__name__)

REDACTED = "<redacted>"
# webhook_url: who knows an ntfy topic's or a chat hook's address may use it
_SECRET_KEY_RE = re.compile(r"(^|_)(api_?key|key|token|secret|password|passwd|credentials?|"
                            r"webhook_url)$", re.I)
_ENV_REF_RE = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*\}$")
_SECRET_ENV_RE = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD)", re.I)
_BEARER_RE = re.compile(r"(?i)(bearer\s+|x-api-key[\"':=\s]+)([A-Za-z0-9._\-]{8,})")
_KEYLIKE_RE = re.compile(r"\b(sk-[A-Za-z0-9_\-]{12,}|sk-ant-[A-Za-z0-9_\-]{12,}|fnd_[A-Za-z0-9_\-]{20,})")
# secrets inside an address: user:password@, a token as the user of an http address, ?token=...
# (a ${VAR} stays)
_URL_SECRETS = (
    re.compile(r"(://[^/@\s:\"']*:)(?!\$\{\w+\}@)([^/@\s\"']+)(?=@)"),
    re.compile(r"(https?://)(?!\$\{\w+\}@)([^/@\s:\"']+)(?=@)", re.I),
    re.compile(r"([?&](?:[\w.-]*[_.-])?(?:api_?key|auth_?key|key|access_?token|token|secret|"
               r"password|passwd|auth|sig|signature)=)(?!\$\{)([^&#\s\"']+)", re.I))
ACCESS_SECTIONS = ("clients", "client_auth", "users_auth")    # a restore never changes these
# nor these, and neither does an import: whose word counts for an address and for https
PROXY_KEYS = ("trusted_proxies", "public_url")                # under secrets:
KEEP_VERSIONS = 500                     # saved config versions kept; older ones go


# -- redaction -------------------------------------------------------------------

def is_secret_key(key: str) -> bool:
    return bool(_SECRET_KEY_RE.search(str(key)))


def redact(obj: Any, hashes: bool = False) -> Any:
    """Replace secret values (by key name) with <redacted>; ${VAR} references
    are kept (they hold no secret themselves). `hashes`: a client key's hash too, where the
    configuration is only shown (an export keeps it: the key works after an import)."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if (is_secret_key(k) or hashes and k == "key_hash") and isinstance(v, str) and v and not _ENV_REF_RE.match(v):
                out[k] = REDACTED
            elif str(k).lower() == "headers" and isinstance(v, dict):
                # v0.181.360: an MCP server's headers carry its key under any name
                out[k] = {h: REDACTED if isinstance(x, str) and x and not _ENV_REF_RE.match(x)
                          else x for h, x in v.items()}
            else:
                out[k] = redact(v, hashes)
        return out
    if isinstance(obj, list):
        return [redact(v, hashes) for v in obj]
    return _no_login(obj) if isinstance(obj, str) else obj


def _no_login(text: str) -> str:
    if "://" in text:
        for rx in _URL_SECRETS:
            text = rx.sub(lambda m: m.group(1) + REDACTED, text)
    return text


# -- what an admin key that is limited to projects is shown (client_auth.held_to) --------

def _for_limited(obj: Any, empty: tuple = ()) -> Any:
    if isinstance(obj, dict):
        return {k: "" if k in empty and isinstance(v, str)
                else REDACTED if k == "key_hash" and isinstance(v, str) and v and not v.endswith("***")
                else _place(v) if k == "webhook_url" and isinstance(v, str) else _for_limited(v, empty)
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_for_limited(v, empty) for v in obj]
    return _no_login(obj) if isinstance(obj, str) else obj


def _place(url: str) -> str:
    """An address whose path is the secret (an ntfy topic, a chat hook): its host only."""
    m = re.match(r"([a-z][a-z0-9+.-]*://)(?:[^/@]*@)?([^/?#]*)[/?#]", url, re.I)
    return f"{m[1]}{m[2]}/{REDACTED}" if m else _no_login(url)


def without_logins(send, empty: tuple = ()):
    """An answer's `send` that cuts a user and password out of every address in a JSON or text
    answer, hides the hash of a client's key, and shows only the host of an alert's address. The text
    fields named in `empty` are left empty."""
    held: dict = {}

    async def out(message):
        if message["type"] == "http.response.start":
            h = {k.lower(): v for k, v in message.get("headers") or []}
            kind = h.get(b"content-type", b"").lower()
            if kind.startswith((b"application/json", b"text/")) and b"event-stream" not in kind \
                    and b"content-encoding" not in h:
                held.update(start=message, body=b"")
                return None
        elif message["type"] == "http.response.body" and "start" in held:
            held["body"] += message.get("body") or b""
            if message.get("more_body"):
                return None
            start, old = held.pop("start"), held.pop("body")
            new = _clean_body(old, empty)
            if new != old:
                start = {**start, "headers": [(k, v) for k, v in start["headers"]
                                              if k.lower() != b"content-length"]
                         + [(b"content-length", str(len(new)).encode())]}
            await send(start)
            return await send({"type": "http.response.body", "body": new})
        return await send(message)
    return out


def _clean_body(body: bytes, empty: tuple = ()) -> bytes:
    if not any(x in body for x in (b"://", b"key_hash", b"webhook_url", *(k.encode() for k in empty))):
        return body
    try:
        obj = json.loads(body)
    except ValueError:
        return _no_login(body.decode("utf-8", "replace")).encode()
    clean = _for_limited(obj, empty)
    return body if clean == obj else json.dumps(clean, ensure_ascii=False).encode()


# what a secret of an entry is sent to
_ADDRESSES = ("url", "endpoint", "embed_url", "management_url", "webhook_url", "archive_smb_server")


def _default(path: str, key: str) -> str:
    """The address the router uses for an entry of the configuration that names none."""
    from .config import AppConfig
    cls: Any = AppConfig
    for part in re.sub(r"\[[^\]]*\]", "", path).split(".") if path else ():
        f = getattr(cls, "model_fields", {}).get(part)
        cls = f.annotation if f else None
        while cls is not None and not hasattr(cls, "model_fields"):     # list[X], Optional[X]
            cls = next(iter(getattr(cls, "__args__", ())), None)
    f = getattr(cls, "model_fields", {}).get(key)
    return f.default if f is not None and isinstance(f.default, str) else ""


def _other_address(new: dict, cur: dict, path: str) -> bool:
    for k in _ADDRESSES:
        if k not in new and k not in cur:
            continue
        a, c = (str(d[k] or "") if k in d else _default(path, k) for d in (new, cur))
        if a != REDACTED and a.rstrip("/") not in (c.rstrip("/"), str(redact(c)).rstrip("/")):
            return True
    return False


def places_kept(new: Any, current: Any) -> Any:
    """`new`, a config from before v0.181.407 with one masked address for alerts, with the places
    of now: that address cannot be read from it, and nothing of now would match it."""
    a, c = ((d.get("alerts") if isinstance(d, dict) else None) or {} for d in (new, current))
    if not (isinstance(a, dict) and isinstance(c, dict) and c.get("ways") and not a.get("ways")
            and REDACTED in str(a.get("webhook_url") or "")):
        return new
    from .config import _OLD_ALERT_KEYS
    return {**new, "alerts": {**{k: v for k, v in a.items() if k not in _OLD_ALERT_KEYS},
                              "ways": copy.deepcopy(c["ways"])}}


def merge_redacted(new: Any, current: Any, lost: Optional[list] = None, path: str = "") -> Any:
    """`new` with every <redacted> value replaced by the value at the same
    path in `current` (list items matched by `name` when they have one), or
    dropped when there is none (its path is added to `lost`). An address with a
    <redacted> part comes back only when the rest of it is unchanged; an entry of a
    list whose own `url` cannot come back stays as it is now, or is left out. An entry with
    another address than now gets none of the secrets: they were for the address of now."""
    if isinstance(new, dict):
        cur = current if isinstance(current, dict) else {}
        if _other_address(new, cur, path):
            cur = {}
        out = {}
        for k, v in new.items():
            at = f"{path}.{k}" if path else str(k)
            if isinstance(v, str) and REDACTED in v:
                c = cur.get(k)
                if isinstance(c, str) and REDACTED not in c and v in (REDACTED, redact(c)):
                    out[k] = c
                elif lost is not None:
                    lost.append(at)
                continue
            out[k] = merge_redacted(v, cur.get(k), lost, at)
        return out
    if isinstance(new, list):
        cur = current if isinstance(current, list) else []
        by_name = {c.get("name"): c for c in cur if isinstance(c, dict) and c.get("name")}
        out = []
        for i, v in enumerate(new):
            if isinstance(v, str) and REDACTED in v:
                same = [c for c in cur if isinstance(c, str) and REDACTED not in c and redact(c) == v]
                out += same[:1]
                if not same and lost is not None:
                    lost.append(f"{path}[{i}]")
                continue
            match = by_name.get(v.get("name")) if isinstance(v, dict) and v.get("name") else (
                cur[i] if i < len(cur) else None)
            name = v.get("name") if isinstance(v, dict) else None
            got = merge_redacted(v, match, lost, f"{path}[{name or i}]")
            if isinstance(got, dict) and "url" in v and "url" not in got:
                if not (isinstance(match, dict) and match.get("url")):
                    continue
                got = copy.deepcopy(match)
            out.append(got)
        return out
    return new


def named_secrets(config: dict, kv=()) -> list:
    """(where it stands, value) of every secret in the settings, the environment and
    provider-keys.env, and in `kv`: the (name, value) pairs of the router's kv table, where the
    tokens of MCP servers and companion services are (KV_SECRETS)."""
    vals: list = []

    def walk(o, at=""):
        if isinstance(o, dict):
            for k, v in o.items():
                p = f"{at}.{k}" if at else str(k)
                if is_secret_key(k) and isinstance(v, str) and len(v) >= 6:
                    vals.append((p, v))
                elif str(k).lower() == "headers" and isinstance(v, dict):    # v0.181.360
                    for h, x in v.items():
                        x = x.split(" ", 1)[-1] if isinstance(x, str) else ""   # "Bearer <key>"
                        if len(x) >= 12:          # shorter is "application/json", not a key
                            vals.append((f"{p}.{h}", x))
                else:
                    walk(v, p)
        elif isinstance(o, list):
            for i, v in enumerate(o):
                walk(v, f"{at}[{(v.get('name') if isinstance(v, dict) else None) or i}]")
        elif isinstance(o, str) and "://" in o:
            # shorter ones are words that stand elsewhere too
            vals.extend((at, m.group(2)) for rx in _URL_SECRETS for m in rx.finditer(o)
                        if len(m.group(2)) >= 8)
    walk(config)
    for k, v in kv:
        try:
            o = json.loads(v)
        except (TypeError, ValueError):
            o = v
        if isinstance(o, (dict, list)):
            walk(o, str(k))
        elif isinstance(v, str) and len(v) >= 8 and not v.isdigit():
            vals.append((str(k), v))
    vals += [(k, v) for k, v in os.environ.items() if _SECRET_ENV_RE.search(k) and v and len(v) >= 6]
    from foundry_training.redact import everyday

    from .config import _FILE_ENV                       # provider-keys.env (provider_keys.py)
    vals += [(k, v) for k, v in _FILE_ENV.items() if v and len(v) >= 6]
    return [(k, v) for k, v in vals if not everyday(v)]    # a limit of tokens, a switch: no secret


KV_SECRETS = ("SELECT key, value FROM kv WHERE key LIKE '%secret%' OR key LIKE '%token%' OR key LIKE '%password%' "
              "OR key LIKE '%api_key%'")


def secret_values(svc) -> set[str]:
    """Every secret value Foundry knows (resolved config secrets, client keys,
    secret-looking environment variables, tokens in the router's database, the secret store) —
    scrubbed from diagnostic text. `missing` on it names what is not in it: the secret store while it
    is locked and holds some, an entry that cannot be opened."""
    from foundry_training.redact import Known
    kv, missing = [], []
    if hasattr(getattr(svc, "db", None), "query"):
        try:
            kv = [(r["key"], r["value"]) for r in svc.db.query(KV_SECRETS)]
        except Exception as e:                                   # noqa: BLE001
            missing.append(f"the tokens in the router's database cannot be read ({type(e).__name__})")
    vals = Known(v for _, v in named_secrets(svc.config_store.config.model_dump(), kv))
    store = getattr(svc, "secret_store", None)          # the central store, while unlocked
    if store is not None:
        # asked before and after: it can be locked or unlocked in between
        unread = getattr(store, "unread", list)
        before = unread()
        got = store.known_values()
        vals |= got
        if before or unread():
            missing.insert(0, "the secret store is locked (Access, Secrets)")
        elif getattr(got, "missing", ""):
            missing.append(got.missing)
    vals.missing = "; ".join(missing)
    return vals


def scrub(text: str, secrets: set[str]) -> str:
    for s in sorted(secrets, key=len, reverse=True):
        if s and s in text:
            text = text.replace(s, REDACTED)
    text = _BEARER_RE.sub(lambda m: m.group(1) + REDACTED, text)
    return _KEYLIKE_RE.sub(REDACTED, text)


def _dump(raw: dict) -> str:
    return yaml.safe_dump(raw, sort_keys=False, allow_unicode=True)


# -- config history ------------------------------------------------------------------

def changed_sections(before: dict, after: dict) -> list[str]:
    keys = list(dict.fromkeys(list(before or {}) + list(after or {})))
    return [k for k in keys if (before or {}).get(k) != (after or {}).get(k)]


class ConfigHistory:
    def __init__(self, svc):
        self.svc = svc
        self.db = svc.db
        self._source: Optional[str] = None
        svc.config_store.on_saved = getattr(svc.config_store, "on_saved", [])
        svc.config_store.on_saved.append(self._saved)
        self._clean_old()
        self._record_startup()

    def _last(self) -> Optional[dict]:
        return self.db.query_one("SELECT * FROM config_versions ORDER BY id DESC LIMIT 1")

    def _clean_old(self) -> None:
        """Once: the versions that older releases saved hold their secrets in clear."""
        if self.db.kv_get("config_versions_clean"):
            return
        for r in self.db.query("SELECT id, yaml FROM config_versions"):
            try:
                text = _dump(redact(yaml.safe_load(r["yaml"]) or {}))
            except yaml.YAMLError:
                continue
            if text != r["yaml"]:
                self.db.execute("UPDATE config_versions SET yaml=? WHERE id=?", (text, r["id"]))
        self.db.kv_set("config_versions_clean", "1")

    def _record_startup(self) -> None:
        raw = redact(self.svc.config_store.raw)
        last = self._last()
        before = redact(yaml.safe_load(last["yaml"]) or {}) if last else {}
        if last is None or before != raw:
            src = "startup" if last is None else "changed outside Foundry (file edited)"
            self._found = (before, raw) if last is not None else None
            notes = getattr(self.svc.config_store, "migration_notes", None)
            if notes:
                src += " · " + "; ".join(notes)
            self._insert(src, changed_sections(before, raw), raw)

    def tell_connections(self) -> None:
        """A connection that was changed in the file itself is told like any other."""
        found, self._found = getattr(self, "_found", None), None
        if found:
            from .connections import tell
            tell(self.svc, *found, who="in the config file, not on a page")

    def _insert(self, source: str, sections: list, raw: dict) -> int:
        """A version holds no secret, only that one was set (restore() takes it from the config)."""
        vid = self.db.execute("INSERT INTO config_versions (ts, source, sections, yaml) "
                              "VALUES (?,?,?,?)", (utcnow(), source, json.dumps(sections),
                                                   _dump(redact(raw))))
        self.db.execute("DELETE FROM config_versions WHERE id <= (SELECT id FROM config_versions "
                        "ORDER BY id DESC LIMIT 1 OFFSET ?)", (KEEP_VERSIONS,))
        return vid

    def _saved(self, before: dict, after: dict) -> None:
        secs = changed_sections(before, after)
        if not secs:
            return
        self._insert(self._source or "save", secs, after)

    def versions(self, limit: int = 50) -> list[dict]:
        rows = self.db.query("SELECT id, ts, source, sections FROM config_versions "
                             "ORDER BY id DESC LIMIT ?", (limit,))
        return [{**r, "sections": json.loads(r["sections"] or "[]")} for r in rows]

    def get(self, vid: int) -> Optional[dict]:
        return self.db.query_one("SELECT * FROM config_versions WHERE id=?", (vid,))

    def redacted_yaml(self, vid: int) -> Optional[str]:
        row = self.get(vid)
        return _dump(redact(yaml.safe_load(row["yaml"]) or {}, hashes=True)) if row else None

    def diff(self, vid: int) -> Optional[str]:
        """Unified diff (redacted) from version `vid` to the current config."""
        row = self.get(vid)
        if row is None:
            return None
        old = _dump(redact(yaml.safe_load(row["yaml"]) or {}, hashes=True)).splitlines(keepends=True)
        new = _dump(redact(self.svc.config_store.raw, hashes=True)).splitlines(keepends=True)
        return "".join(difflib.unified_diff(old, new, f"version {vid}", "current", n=2))

    async def restore(self, vid: int) -> dict:
        row = self.get(vid)
        if row is None:
            raise KeyError(vid)
        lost: list = []
        now = self.svc.config_store.raw
        target = merge_redacted(places_kept(redact(yaml.safe_load(row["yaml"]) or {}), now), now, lost)
        kept = []                       # who may sign in stays as it is: a revoked key stays revoked
        for k in ACCESS_SECTIONS:
            if (target.get(k) or None) != (now.get(k) or None):
                kept.append(k)
            target.pop(k, None)
            if k in now:
                target[k] = copy.deepcopy(now[k])
        lost = [p for p in lost if not p.startswith(ACCESS_SECTIONS)]
        out = await apply_raw(self.svc, target, source=f"restore of version {vid}")
        if kept:
            out["access_kept"] = kept + out.get("access_kept", [])
        if lost:                        # not in the config any more: to be entered again
            out["secrets_missing"] = lost
        return out


async def apply_raw(svc, new_raw: dict, source: str) -> dict:
    """Save a whole raw config (validated first) and apply what can change
    live. Returns {sections, applied, restart_needed}."""
    store = svc.config_store
    old_cfg = store.config
    before = copy.deepcopy(store.raw)
    hist: Optional[ConfigHistory] = getattr(svc, "config_history", None)
    if hist:
        hist._source = source
    # v0.181.357 (R1): a restore or an import never changes the release source (it decides what
    # code every machine runs): the current releases: section is kept; change it on the card
    kept = None
    if (new_raw.get("releases") or None) != (before.get("releases") or None):
        kept = ("releases: kept as it is (a restore or an import never changes the release "
                "source; change it on Fleet → Setup → Releases)")
    here = before.get("secrets") if isinstance(before.get("secrets"), dict) else {}
    there = new_raw.get("secrets") if isinstance(new_raw.get("secrets"), dict) else {}
    access_kept = [f"secrets.{k}" for k in PROXY_KEYS
                   if (there.get(k) or None) != (here.get(k) or None)]
    # v0.181.382: nor the Owner door's switch and its goals. They are changed in
    # the drawer, by an admin who is asked; an older version must not open the door again.
    # v0.181.418: nor what the watching Owner may use
    own_kept = [k for k in ("owner_tools", "owner_watch")
                if (new_raw.get(k) or None) != (before.get(k) or None)]
    try:
        def mutate(raw):
            raw.clear()
            raw.update(copy.deepcopy(new_raw))
            if access_kept:
                sec = {k: v for k, v in there.items() if k not in PROXY_KEYS}
                sec.update({k: copy.deepcopy(here[k]) for k in PROXY_KEYS if k in here})
                raw["secrets"] = sec
            if before.get("releases") is not None:
                raw["releases"] = copy.deepcopy(before["releases"])
            else:
                raw.pop("releases", None)
            for k in ("owner_tools", "owner_watch"):
                if before.get(k) is not None:
                    raw[k] = copy.deepcopy(before[k])
                else:
                    raw.pop(k, None)
        store.save(mutate)
    finally:
        if hist:
            hist._source = None
    secs = changed_sections(before, store.raw)
    try:
        # v0.181.357 (R1): kept above, so this logs only what changed some other way
        from . import release_source as _rs
        from .releases import note_change
        note_change(svc, _rs.selected(old_cfg), _rs.selected(store.config), source)
    except Exception:                                            # noqa: BLE001
        log.exception("noting a release source change")
    applied, restart = await apply_live(svc, old_cfg, store.config, secs)
    out = {"sections": secs, "applied": applied, "restart_needed": restart}
    if kept:
        out["releases_kept"] = kept
    if "owner_tools" in own_kept:
        out["owner_tools_kept"] = ("owner_tools: kept as it is (a restore or an import never "
                                   "changes the Owner door; change it on Automation → Chat → "
                                   "Owner)")
    if "owner_watch" in own_kept:
        out["owner_watch_kept"] = ("owner_watch: kept as it is (a restore or an import never changes "
                                   "the watching Owner; change it on Automation → Status)")
    if access_kept:
        out["access_kept"] = access_kept
    return out


# Sections every component reads live from config_store.config (no action needed).
_LIVE = {"budgets", "media", "health", "subscription_usage", "clients", "client_auth",
         "persona_profiles", "data_retention", "storage", "config_version", "turn_assist",
         "training_capture", "perf", "operator_chat", "helper_policy",
         "releases",               # v0.181.357 (R1): release_source.py reads it per call
         "updates",                # v0.181.404: self_update.py reads it every 15 seconds
         "owner_tools",            # v0.181.382: owner_door.py reads it at every request
         "owner_watch"}            # v0.181.418: owner_watch.py reads it at every look
_RESTART = {"server", "mcp_servers", "agents", "mcp_aggregator", "logging", "registry",
            "tool_sync", "semantic_cache"}


async def apply_live(svc, old, new, sections: list) -> tuple[list, list]:
    applied, restart = [], []
    for sec in sections:
        try:
            if sec == "backend_pool":
                await svc.rebuild_pool()
                applied.append(sec)
            elif sec == "agent_brain":
                svc.rebuild_brain()
                applied.append(sec)
            elif sec == "guardrails":
                svc.guardrails.cfg = new.guardrails
                applied.append(sec)
            elif sec == "meridian":
                svc.meridian_usage.cfg = new.meridian
                svc.meridian_usage.clear_cache()
                applied.append(sec)
            elif sec in _LIVE:
                applied.append(sec)
            elif sec in _RESTART:
                restart.append(sec)
            else:
                restart.append(sec)
        except Exception as e:                                     # noqa: BLE001
            log.exception("applying %s live failed", sec)
            restart.append(f"{sec} (live apply failed: {e})")
    return applied, restart


# -- state snapshots (personas & co) -------------------------------------------------

_PERSONA_SKIP = ("created_at", "updated_at")


def state_data(svc) -> dict:
    personas = [{k: v for k, v in p.items() if k not in _PERSONA_SKIP} for p in svc.personas.list()]
    try:
        models = svc.db.query("SELECT * FROM models WHERE source='manual_override'")
    except Exception:                                              # noqa: BLE001
        models = []
    return {"personas": personas,
            "budget_pauses": svc.db.query("SELECT scope, value, note FROM budget_pauses"),
            "tool_overrides": svc.db.query("SELECT tool_name, disabled FROM tool_overrides"),
            "model_overrides": models}


def snapshot(svc, reason: str) -> int:
    return svc.db.execute("INSERT INTO state_snapshots (ts, reason, data) VALUES (?,?,?)",
                          (utcnow(), reason, json.dumps(state_data(svc), default=str)))


def snapshots(svc, limit: int = 30) -> list[dict]:
    rows = svc.db.query("SELECT id, ts, reason, data FROM state_snapshots ORDER BY id DESC LIMIT ?",
                        (limit,))
    out = []
    for r in rows:
        d = json.loads(r["data"] or "{}")
        out.append({"id": r["id"], "ts": r["ts"], "reason": r["reason"],
                    "personas": len(d.get("personas") or []),
                    "pauses": len(d.get("budget_pauses") or [])})
    return out


def import_state(svc, data: dict, sections: list, persona_mode: str = "merge",
                 replace: bool = False) -> dict:
    """Write personas / pauses / overrides from a bundle or snapshot.
    persona_mode: merge (add + update), add (only missing). replace=True also
    removes personas that aren't in `data` (a snapshot restore)."""
    from .personas import PERSONA_FIELDS
    report: dict = {}
    if "personas" in sections and data.get("personas") is not None:
        incoming = {p["virtual_name"]: p for p in data["personas"] if p.get("virtual_name")}
        added = updated = removed = 0
        for name, p in incoming.items():
            exists = svc.personas.get(name) is not None
            if exists and persona_mode == "add":
                continue
            fields = {k: p.get(k) for k in PERSONA_FIELDS if k in p}
            svc.personas.upsert(name, **fields)
            extra = {k: p.get(k) for k in ("profile", "profile_hash", "validation") if k in p}
            if extra:
                cols = ", ".join(f"{k}=?" for k in extra)
                svc.db.execute(f"UPDATE personas SET {cols} WHERE virtual_name=?",
                               (*extra.values(), name))
            updated += exists
            added += not exists
        if replace:
            for p in svc.personas.list():
                if p["virtual_name"] not in incoming:
                    svc.personas.delete(p["virtual_name"])
                    removed += 1
        report["personas"] = {"added": added, "updated": updated, "removed": removed}
    if "budget_pauses" in sections and data.get("budget_pauses") is not None:
        if replace:
            svc.db.execute("DELETE FROM budget_pauses")
        for p in data["budget_pauses"]:
            svc.db.execute("INSERT OR REPLACE INTO budget_pauses (scope, value, paused_at, note) "
                           "VALUES (?,?,?,?)", (p["scope"], p["value"], utcnow(), p.get("note")))
        report["budget_pauses"] = len(data["budget_pauses"])
    if "tool_overrides" in sections and data.get("tool_overrides") is not None:
        for t in data["tool_overrides"]:
            svc.db.execute("INSERT OR REPLACE INTO tool_overrides (tool_name, disabled, updated_at) "
                           "VALUES (?,?,?)", (t["tool_name"], t.get("disabled", 1), utcnow()))
        report["tool_overrides"] = len(data["tool_overrides"])
    if "model_overrides" in sections and data.get("model_overrides"):
        cols = {r["name"] for r in svc.db.query("PRAGMA table_info(models)")}
        n = 0
        for m in data["model_overrides"]:
            row = {k: v for k, v in m.items() if k in cols}
            if not row.get("id"):
                continue
            keys = list(row)
            svc.db.execute(f"INSERT OR REPLACE INTO models ({','.join(keys)}) VALUES "
                           f"({','.join('?' * len(keys))})", [row[k] for k in keys])
            n += 1
        report["model_overrides"] = n
    return report


def restore_snapshot(svc, sid: int) -> dict:
    row = svc.db.query_one("SELECT * FROM state_snapshots WHERE id=?", (sid,))
    if row is None:
        raise KeyError(sid)
    snapshot(svc, f"before restoring snapshot {sid}")
    return import_state(svc, json.loads(row["data"]), ["personas", "budget_pauses"],
                        persona_mode="merge", replace=True)


# -- export / import -----------------------------------------------------------------

EXPORT_SECTIONS = ("config", "personas", "budget_pauses", "tool_overrides", "model_overrides")


def export_bundle(svc, include_secrets: bool = False) -> dict:
    from . import __version__
    raw = copy.deepcopy(svc.config_store.raw)
    return {"format": "foundry-router-export", "format_version": 1,
            "foundry_version": __version__, "exported_at": utcnow(),
            "secrets_included": include_secrets,
            "config": raw if include_secrets else redact(raw),
            **state_data(svc)}


async def import_bundle(svc, bundle: dict, sections: list, persona_mode: str = "merge") -> dict:
    if bundle.get("format") != "foundry-router-export":
        raise ValueError("not a Foundry export bundle")
    sections = [s for s in sections if s in EXPORT_SECTIONS]
    report: dict = {"snapshot": snapshot(svc, "before import")}
    if "config" in sections and isinstance(bundle.get("config"), dict):
        from .config import migrate_raw
        lost: list = []
        new_raw, notes = migrate_raw(merge_redacted(
            places_kept(copy.deepcopy(bundle["config"]), svc.config_store.raw), svc.config_store.raw, lost))
        report["config"] = await apply_raw(svc, new_raw, source="import")
        if lost:                        # masked in the bundle and not known here
            report["config"]["secrets_missing"] = lost
        if notes:
            report["config"]["migrated"] = notes
    report.update(import_state(svc, bundle, sections, persona_mode))
    return report


# -- diagnostics ---------------------------------------------------------------------

async def diagnostics_zip(svc) -> bytes:
    from . import __version__, budget
    secrets = secret_values(svc)
    files: dict[str, Any] = {}
    files["manifest.json"] = {
        "foundry_version": __version__, "created_at": utcnow(),
        "python": sys.version.split()[0], "platform": platform.platform(),
        "config_version": svc.config_store.raw.get("config_version"),
        "contains": "config (redacted), status, health, queues, personas, profiles, budgets, "
                    "media summary, recent events, request metadata, timing samples, warnings log",
        "excludes": "secrets (by key name and by value), prompts and replies, request "
                    "summaries, images and media artifacts, the auth/token store",
    }
    files["config.redacted.yaml"] = _dump(redact(svc.config_store.raw, hashes=True))
    hist = getattr(svc, "config_history", None)
    files["config_versions.json"] = hist.versions(30) if hist else []
    files["status.json"] = {
        "pool_mode": svc.config_store.config.backend_pool.mode,
        "backends": [{k: redact(v) for k, v in b.items() if k not in ("api_key",)}
                     for b in svc.pool.backend_status()],
        "queues": getattr(svc.pool, "queue_status", lambda: [])(),
        "breakers": getattr(svc.pool, "breaker_status", lambda: [])(),
        "brain": getattr(svc, "_brain_health", None),
    }
    try:
        files["health.json"] = svc.health.status()
    except Exception as e:                                         # noqa: BLE001
        files["health.json"] = {"error": str(e)}
    files["personas.json"] = [{k: v for k, v in p.items() if k not in ("assist",)}
                              for p in svc.personas.list()]
    try:
        from . import profiles
        files["profiles.json"] = profiles.list_profiles(svc)
    except Exception as e:                                         # noqa: BLE001
        files["profiles.json"] = {"error": str(e)}
    try:
        mon = await budget.monitor(svc)
        mon.pop("denials", None)
        files["budgets.json"] = mon
    except Exception as e:                                         # noqa: BLE001
        files["budgets.json"] = {"error": str(e)}
    try:
        m = svc.media.summary()
        files["media.json"] = m
    except Exception as e:                                         # noqa: BLE001
        files["media.json"] = {"error": str(e)}
    files["events.json"] = svc.db.query(
        "SELECT ts, level, source, message, substr(detail, 1, 500) AS detail FROM event_log "
        "ORDER BY id DESC LIMIT 500")
    files["requests.json"] = svc.db.query(
        "SELECT ts, request_id, client_id, session_id, task_id, persona, client_model, mode, "
        "routing, served_model, served_backend, status, outcome, attempts, retries, duration_ms, "
        "steps, substr(error, 1, 300) AS error FROM request_log ORDER BY id DESC LIMIT 300")
    files["timing.json"] = svc.db.query(
        "SELECT ts, request_id, model, backend, mode, prompt_tokens, completion_tokens, "
        "cached_tokens, ttft_ms, prefill_ms, decode_ms, decode_tps, prefill_tps, wall_ms, "
        "finish_reason, load_ms FROM perf_samples ORDER BY id DESC LIMIT 300")
    try:
        lines = [f"{r['ts']} {r['level']} {r['logger']}: {r['message']}"
                 + (("\n" + r["traceback"]) if r.get("traceback") else "")
                 for r in svc.logbuffer.snapshot(level="WARNING", limit=400)]
        files["warnings.log"] = "\n".join(lines)
    except Exception:                                              # noqa: BLE001
        files["warnings.log"] = "(log buffer unavailable)"
    files["README.txt"] = (
        "Foundry Router diagnostic bundle.\n\n"
        "Secrets are removed by key name (api_key, token, secret, password, ...) and every "
        "known secret VALUE is scrubbed from all files. Prompts, replies, request summaries, "
        "images and media artifacts are not included. Check before sharing anyway.\n")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, content in files.items():
            text = content if isinstance(content, str) else json.dumps(content, indent=1, default=str)
            z.writestr(name, scrub(text, secrets))
    return buf.getvalue()
