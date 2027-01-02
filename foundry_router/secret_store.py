"""Central secret store: per-game (project) and shared secrets for Studio slots and
other Foundry machines (Access → Secrets, secrets_api.py).

Values are write-only. They can be set, rotated, cleared and pulled by a client key
with the `secrets` scope, but never shown back in the UI or the admin API.

At rest
  A separate SQLite file (<data>/secrets.sqlite, directory 0700, file 0600). It is not
  the main DB, so DB dumps, diagnostics and export bundles never contain it. Each value
  is AES-256-GCM encrypted under the master key, with associated data
  `group|name|key_id`, so a ciphertext copied to another row does not decrypt.

Master key (Victor 2026-10-31: a passphrase)
  Derived from a passphrase with scrypt. The passphrase and the key are never written
  anywhere. Only the salt, the KDF parameters and a verifier (a known value encrypted
  under the key) are stored. After a router restart the store is LOCKED until someone
  unlocks it on the Secrets page. While it is locked, pulls answer 503 and the slots
  keep the files they pulled last.

Studio passwords (v0.181.348, Roblox game factory plan D61)
  A Windows slot's Studio account gets a fresh random password whenever the slot changes
  users (foundry-slot reseed --signout). The coordinator makes it, stages it here, runs the
  reset and confirms it once the slot set it (`studio_passwords`: one current and at most one
  pending per machine, encrypted like the values, AAD `studio|machine|which|attempt|key_id`).
  No pull ever serves one (no client key reads them, the slot key included); only Access ->
  Machines (an admin) and My account (the slot's new owner) show the current one.

Slot key deliveries (v0.181.354, D62 part 2)
  A Windows slot's move to another user gives its slot key a new value at once (only its hash
  on the key). The value waits here, encrypted (`slot_key_deliveries`, one per machine, bound
  to the move's sign-in, AAD `slotkey|machine|signin_id|key_id`), until the coordinator's stage
  of that sign-in's Studio password carries it to the slot's reset (as the admin, on standard
  input) and confirms it; then it is dropped. No pull ever serves it.

Audit
  `secret_pulls` records every pull (time, client, address, user agent, project, slot,
  names served, outcome) and never a value. It is pruned after
  `secrets.pull_log_days`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets as _rand
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

SHARED = "shared"
GROUP_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}\Z")
NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}\Z")
FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
MAX_VALUE = 16384
MIN_PASSPHRASE = 12
# scrypt: 32 MiB, ~0.1 s per try on the router host
KDF = {"alg": "scrypt", "n": 2 ** 15, "r": 8, "p": 1}
VERIFIER = b"foundry-secret-store-v1"
UNLOCK_BACKOFF_AFTER = 5          # failed unlocks before each further try waits
UNLOCK_BACKOFF_S = 30


class SecretStoreError(Exception):
    def __init__(self, message: str, code: str = "invalid", status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


def _aead():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as e:                                     # pragma: no cover
        raise SecretStoreError("the router image lacks the 'cryptography' package "
                               "(rebuild it from requirements.txt)", "unavailable", 503) from e
    return AESGCM


def _derive(passphrase: str, salt: bytes, kdf: dict) -> bytes:
    return hashlib.scrypt(passphrase.encode("utf-8"), salt=salt, n=int(kdf["n"]),
                          r=int(kdf["r"]), p=int(kdf["p"]), dklen=32, maxmem=128 * 1024 * 1024)


def check_group(g: str) -> str:
    g = str(g or "").strip()
    if not GROUP_RE.match(g):
        raise SecretStoreError("group: 'shared' or a project id (lower-case letters, digits, "
                               "_ and -)", "invalid_group")
    return g


def check_name(n: str) -> str:
    n = str(n or "").strip()
    if not NAME_RE.match(n):
        raise SecretStoreError("name: UPPER_SNAKE_CASE (letters, digits, _), starting with "
                               "a letter", "invalid_name")
    return n


def check_file(f: str) -> str:
    f = str(f or "").strip()
    if not FILE_RE.match(f) or ".." in f:
        raise SecretStoreError("file: a plain file name (letters, digits, . _ -), no folders",
                               "invalid_file")
    return f


def default_file(name: str) -> str:
    return name.lower() + ".txt"


def _now() -> float:
    return time.time()


class SecretStore:
    def __init__(self, path: Path, clock=_now):
        self.path = Path(path)
        self.clock = clock
        self._lock = threading.RLock()
        self._key: Optional[bytes] = None
        self._key_id = ""
        self._failed = 0
        self._last_fail = 0.0
        # v0.181.354 (D62, fix): told (machine, signin_id, key_hash) of each held slot key a
        # passphrase change had to drop (it could not be opened); the slot pool records it
        self.on_slot_key_lost = None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        new = not self.path.exists()
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False,
                                    isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS secrets (
                grp TEXT NOT NULL, name TEXT NOT NULL, file TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                ciphertext BLOB, nonce BLOB, key_id TEXT,
                created_at REAL NOT NULL, set_at REAL, set_by TEXT,
                last_pulled_at REAL, last_pulled_by TEXT, last_pulled_addr TEXT,
                PRIMARY KEY (grp, name));
            CREATE TABLE IF NOT EXISTS secret_pulls (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
                client TEXT NOT NULL, addr TEXT, agent TEXT, transport TEXT,
                project TEXT, slot TEXT, names TEXT, outcome TEXT NOT NULL, detail TEXT);
            CREATE INDEX IF NOT EXISTS secret_pulls_ts ON secret_pulls (ts);
            CREATE INDEX IF NOT EXISTS secret_pulls_client ON secret_pulls (client);
            CREATE TABLE IF NOT EXISTS studio_passwords (
                machine TEXT NOT NULL, which TEXT NOT NULL, attempt TEXT NOT NULL,
                account TEXT NOT NULL DEFAULT '', owner TEXT NOT NULL DEFAULT '',
                signin_id TEXT NOT NULL DEFAULT '', ciphertext BLOB NOT NULL,
                nonce BLOB NOT NULL, key_id TEXT NOT NULL, set_at REAL NOT NULL,
                PRIMARY KEY (machine, which));
            CREATE TABLE IF NOT EXISTS slot_key_deliveries (
                machine TEXT PRIMARY KEY, signin_id TEXT NOT NULL, key_hash TEXT NOT NULL,
                ciphertext BLOB NOT NULL, nonce BLOB NOT NULL, key_id TEXT NOT NULL,
                made_at REAL NOT NULL);
        """)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(secret_pulls)")}
        if "via" not in cols:                 # v0.181.379: "own" TLS listener or "proxy"
            self.conn.execute("ALTER TABLE secret_pulls ADD COLUMN via TEXT")
        if new and os.name != "nt":
            try:
                os.chmod(self.path.parent, 0o700)
                os.chmod(self.path, 0o600)
            except OSError:
                pass

    # ------------------------------------------------------------------ meta

    def _meta(self, k: str) -> Optional[str]:
        r = self.conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return r["v"] if r else None

    def _set_meta(self, k: str, v: str) -> None:
        self.conn.execute("INSERT INTO meta (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE "
                          "SET v=excluded.v", (k, v))

    def state(self) -> str:
        """uninitialized (no passphrase set yet) | locked | unlocked."""
        with self._lock:
            if not self._meta("verifier"):
                return "uninitialized"
            return "unlocked" if self._key is not None else "locked"

    def status(self) -> dict:
        with self._lock:
            st = self.state()
            return {"state": st, "initialized_at": float(self._meta("initialized_at") or 0) or None,
                    "passphrase_changed_at": float(self._meta("passphrase_changed_at") or 0)
                    or None,
                    "failed_unlocks": self._failed, "min_passphrase": MIN_PASSPHRASE}

    # ------------------------------------------------------------------ passphrase

    def _check_passphrase(self, p) -> str:
        p = str(p or "")
        if len(p) < MIN_PASSPHRASE:
            raise SecretStoreError(f"the passphrase needs at least {MIN_PASSPHRASE} characters",
                                   "weak_passphrase")
        return p

    def _make_verifier(self, key: bytes, key_id: str) -> tuple[bytes, bytes]:
        nonce = os.urandom(12)
        return nonce, _aead()(key).encrypt(nonce, VERIFIER, f"verify|{key_id}".encode())

    def initialize(self, passphrase: str, actor: str = "") -> dict:
        p = self._check_passphrase(passphrase)
        with self._lock:
            if self._meta("verifier"):
                raise SecretStoreError("the store already has a passphrase (unlock it, or use "
                                       "Change passphrase)", "already_initialized", 409)
            salt = os.urandom(16)
            key = _derive(p, salt, KDF)
            key_id = _rand.token_hex(4)
            nonce, ver = self._make_verifier(key, key_id)
            self.conn.execute("BEGIN")
            try:
                self._set_meta("kdf", json.dumps(KDF))
                self._set_meta("salt", salt.hex())
                self._set_meta("key_id", key_id)
                self._set_meta("verifier", (nonce + ver).hex())
                self._set_meta("initialized_at", str(self.clock()))
                self._set_meta("initialized_by", str(actor or "")[:80])
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
            self._key, self._key_id, self._failed = key, key_id, 0
        return self.status()

    def _try_key(self, passphrase: str) -> tuple[bytes, str]:
        kdf = json.loads(self._meta("kdf") or "{}") or KDF
        salt = bytes.fromhex(self._meta("salt") or "")
        key_id = self._meta("key_id") or ""
        blob = bytes.fromhex(self._meta("verifier") or "")
        key = _derive(str(passphrase or ""), salt, kdf)
        try:
            ok = _aead()(key).decrypt(blob[:12], blob[12:], f"verify|{key_id}".encode()) == VERIFIER
        except Exception:                                        # noqa: BLE001 (InvalidTag)
            ok = False
        if not ok:
            raise SecretStoreError("wrong passphrase", "wrong_passphrase", 403)
        return key, key_id

    def _backoff(self) -> None:
        if self._failed >= UNLOCK_BACKOFF_AFTER:
            wait = UNLOCK_BACKOFF_S - (self.clock() - self._last_fail)
            if wait > 0:
                raise SecretStoreError(f"too many wrong passphrases: try again in {int(wait) + 1} s",
                                       "unlock_backoff", 429)

    def unlock(self, passphrase: str) -> dict:
        with self._lock:
            if not self._meta("verifier"):
                raise SecretStoreError("set a passphrase first", "uninitialized", 409)
            if self._key is not None:
                return self.status()
            self._backoff()
            try:
                self._key, self._key_id = self._try_key(passphrase)
            except SecretStoreError:
                self._failed += 1
                self._last_fail = self.clock()
                raise
            self._failed = 0
        self._changed()
        return self.status()

    def lock(self) -> dict:
        with self._lock:
            self._key = None
        self._changed()
        return self.status()

    def change_passphrase(self, old: str, new: str, actor: str = "") -> dict:
        """Re-encrypt every value under a key from the new passphrase (one transaction)."""
        n = self._check_passphrase(new)
        with self._lock:
            if not self._meta("verifier"):
                raise SecretStoreError("set a passphrase first", "uninitialized", 409)
            self._backoff()
            try:
                old_key, old_id = self._try_key(old)
            except SecretStoreError:
                self._failed += 1
                self._last_fail = self.clock()
                raise
            salt = os.urandom(16)
            new_key = _derive(n, salt, KDF)
            new_id = _rand.token_hex(4)
            A = _aead()
            lost: list = []
            rows = self.conn.execute("SELECT grp, name, ciphertext, nonce, key_id FROM secrets "
                                     "WHERE ciphertext IS NOT NULL").fetchall()
            self.conn.execute("BEGIN")
            try:
                for r in rows:
                    plain = A(old_key).decrypt(r["nonce"], r["ciphertext"],
                                               self._aad(r["grp"], r["name"], r["key_id"]))
                    nonce = os.urandom(12)
                    ct = A(new_key).encrypt(nonce, plain, self._aad(r["grp"], r["name"], new_id))
                    self.conn.execute("UPDATE secrets SET ciphertext=?, nonce=?, key_id=? "
                                      "WHERE grp=? AND name=?", (ct, nonce, new_id, r["grp"],
                                                                 r["name"]))
                # v0.181.348 (D61): the Studio passwords too (one that cannot be opened, changed
                # outside Foundry, is dropped: the slot's next move to another user sets one)
                for r in self.conn.execute("SELECT * FROM studio_passwords").fetchall():
                    try:
                        plain = A(old_key).decrypt(r["nonce"], r["ciphertext"], self._spw_aad(
                            r["machine"], r["which"], r["attempt"], r["key_id"]))
                    except Exception:                            # noqa: BLE001
                        self.conn.execute("DELETE FROM studio_passwords WHERE machine=? AND "
                                          "which=?", (r["machine"], r["which"]))
                        continue
                    nonce = os.urandom(12)
                    ct = A(new_key).encrypt(nonce, plain, self._spw_aad(
                        r["machine"], r["which"], r["attempt"], new_id))
                    self.conn.execute("UPDATE studio_passwords SET ciphertext=?, nonce=?, "
                                      "key_id=? WHERE machine=? AND which=?",
                                      (ct, nonce, new_id, r["machine"], r["which"]))
                # v0.181.354 (D62): the held slot keys too (one that cannot be opened is
                # dropped: the slot then needs a new code; fix: the slot pool is told after the
                # commit, so the stage answers slot_key_missing and the reset never starts)
                for r in self.conn.execute("SELECT * FROM slot_key_deliveries").fetchall():
                    try:
                        plain = A(old_key).decrypt(r["nonce"], r["ciphertext"], self._sk_aad(
                            r["machine"], r["signin_id"], r["key_id"]))
                    except Exception:                            # noqa: BLE001
                        self.conn.execute("DELETE FROM slot_key_deliveries WHERE machine=?",
                                          (r["machine"],))
                        lost.append((str(r["machine"]), str(r["signin_id"]),
                                     str(r["key_hash"] or "")))
                        continue
                    nonce = os.urandom(12)
                    ct = A(new_key).encrypt(nonce, plain, self._sk_aad(
                        r["machine"], r["signin_id"], new_id))
                    self.conn.execute("UPDATE slot_key_deliveries SET ciphertext=?, nonce=?, "
                                      "key_id=? WHERE machine=?",
                                      (ct, nonce, new_id, r["machine"]))
                vn, ver = self._make_verifier(new_key, new_id)
                self._set_meta("kdf", json.dumps(KDF))
                self._set_meta("salt", salt.hex())
                self._set_meta("key_id", new_id)
                self._set_meta("verifier", (vn + ver).hex())
                self._set_meta("passphrase_changed_at", str(self.clock()))
                self._set_meta("passphrase_changed_by", str(actor or "")[:80])
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
            del old_id
            self._key, self._key_id, self._failed = new_key, new_id, 0
        self._changed()                          # what could not be opened is gone
        hook = self.on_slot_key_lost
        for machine, sid, kh in lost:
            log.warning("secret store: the held slot key of %s could not be opened at the "
                        "passphrase change and was dropped", machine)
            if hook is not None:
                try:
                    hook(machine, sid, kh)
                except Exception:                                # noqa: BLE001
                    log.exception("secret store: the dropped slot key of %s was not recorded",
                                  machine)
        return self.status()

    # ------------------------------------------------------------------ values

    @staticmethod
    def _aad(group: str, name: str, key_id: str) -> bytes:
        return f"{group}|{name}|{key_id}".encode()

    def _need_key(self) -> bytes:
        if self._key is None:
            st = self.state()
            raise SecretStoreError(
                "the secret store is locked: unlock it on Access → Secrets" if st == "locked"
                else "the secret store has no passphrase yet: set one on Access → Secrets",
                st, 503)
        return self._key

    def _row(self, group: str, name: str):
        return self.conn.execute("SELECT * FROM secrets WHERE grp=? AND name=?",
                                 (group, name)).fetchone()

    def define(self, group: str, name: str, file: str = "", description: str = "") -> dict:
        """Add a secret's entry (no value yet), or update its file/description."""
        g, n = check_group(group), check_name(name)
        f = check_file(file) if file else default_file(n)
        with self._lock:
            row = self._row(g, n)
            if not row or row["file"] != f:
                self._file_free(g, n, f)
            if row:
                self.conn.execute("UPDATE secrets SET file=?, description=? WHERE grp=? AND "
                                  "name=?", (f, str(description or "")[:300], g, n))
            else:
                self.conn.execute("INSERT INTO secrets (grp, name, file, description, "
                                  "created_at) VALUES (?, ?, ?, ?, ?)",
                                  (g, n, f, str(description or "")[:300], self.clock()))
        return self.meta(g, n)

    def _file_free(self, g: str, n: str, f: str) -> None:
        clash = self.conn.execute("SELECT name FROM secrets WHERE grp=? AND file=? AND name<>?",
                                  (g, f, n)).fetchone()
        if clash:
            raise SecretStoreError(f"{clash['name']} in {g} already uses file {f}",
                                   "file_taken", 409)

    def set_value(self, group: str, name: str, value: str, actor: str = "") -> dict:
        g, n = check_group(group), check_name(name)
        if not isinstance(value, str):
            raise SecretStoreError("value must be text", "invalid_value")
        v = value.rstrip("\r\n")
        if not v:
            raise SecretStoreError("empty value (use Clear to remove a value)", "invalid_value")
        if len(v.encode("utf-8")) > MAX_VALUE:
            raise SecretStoreError(f"value is over {MAX_VALUE} bytes", "invalid_value")
        with self._lock:
            key = self._need_key()
            if not self._row(g, n):
                self.define(g, n)
            nonce = os.urandom(12)
            ct = _aead()(key).encrypt(nonce, v.encode("utf-8"), self._aad(g, n, self._key_id))
            self.conn.execute("UPDATE secrets SET ciphertext=?, nonce=?, key_id=?, set_at=?, "
                              "set_by=? WHERE grp=? AND name=?",
                              (ct, nonce, self._key_id, self.clock(), str(actor or "")[:80], g, n))
        self._changed()
        return self.meta(g, n)

    def clear(self, group: str, name: str, actor: str = "") -> dict:
        g, n = check_group(group), check_name(name)
        with self._lock:
            if not self._row(g, n):
                raise SecretStoreError(f"no secret {g}/{n}", "not_found", 404)
            self.conn.execute("UPDATE secrets SET ciphertext=NULL, nonce=NULL, key_id=NULL, "
                              "set_at=?, set_by=? WHERE grp=? AND name=?",
                              (self.clock(), str(actor or "")[:80], g, n))
        self._changed()
        return self.meta(g, n)

    def delete(self, group: str, name: str) -> None:
        g, n = check_group(group), check_name(name)
        with self._lock:
            if not self._row(g, n):
                raise SecretStoreError(f"no secret {g}/{n}", "not_found", 404)
            self.conn.execute("DELETE FROM secrets WHERE grp=? AND name=?", (g, n))
        self._changed()

    @staticmethod
    def _view(r) -> dict:
        return {"group": r["grp"], "name": r["name"], "file": r["file"],
                "description": r["description"], "set": r["ciphertext"] is not None,
                "created_at": r["created_at"], "set_at": r["set_at"], "set_by": r["set_by"],
                "last_pulled_at": r["last_pulled_at"], "last_pulled_by": r["last_pulled_by"],
                "last_pulled_addr": r["last_pulled_addr"]}

    def meta(self, group: str, name: str) -> dict:
        with self._lock:
            r = self._row(group, name)
        if not r:
            raise SecretStoreError(f"no secret {group}/{name}", "not_found", 404)
        return self._view(r)

    def list(self) -> list[dict]:
        """Metadata only. There is no method that returns a value to the admin UI."""
        with self._lock:
            return [self._view(r) for r in self.conn.execute(
                "SELECT * FROM secrets ORDER BY grp <> 'shared', grp, name")]

    def groups(self) -> list[str]:
        with self._lock:
            return [r["grp"] for r in self.conn.execute(
                "SELECT DISTINCT grp FROM secrets ORDER BY 1")]

    def bundle(self, groups: list[str], names: Optional[list[str]] = None) -> list[dict]:
        """The set values of these groups (later groups win on a name clash), for a pull.
        [{group, name, file, value, set_at}]. Raises 503 while locked."""
        with self._lock:
            key = self._need_key()
            A = _aead()(key)
            out: dict[str, dict] = {}
            for g in groups:
                for r in self.conn.execute("SELECT * FROM secrets WHERE grp=? AND ciphertext IS "
                                           "NOT NULL ORDER BY name", (g,)):
                    if names and r["name"] not in names:
                        continue
                    v = A.decrypt(r["nonce"], r["ciphertext"],
                                  self._aad(r["grp"], r["name"], r["key_id"])).decode("utf-8")
                    out[r["name"]] = {"group": r["grp"], "name": r["name"], "file": r["file"],
                                      "value": v, "set_at": r["set_at"]}
            return [out[k] for k in sorted(out)]

    def unread(self) -> list[str]:
        """The tables that hold something `known_values` cannot give now, because the store is
        locked."""
        if self._key is not None:
            return []
        with self._lock:
            return [t for t in ("secrets", "studio_passwords", "slot_key_deliveries") if self.conn.execute(
                f"SELECT 1 FROM {t} WHERE ciphertext IS NOT NULL LIMIT 1").fetchone()]

    def known_values(self) -> set[str]:
        """Every stored value while unlocked, so diagnostic text can scrub them
        (configops.secret_values); the Studio passwords (v0.181.348) and the held slot keys
        (v0.181.354) too. Empty while locked. `missing` on it (v0.181.430) names the entries that
        cannot be opened, never what they hold."""
        from foundry_training.redact import Known
        out, lost = Known(), []
        with self._lock:
            if self._key is None:
                return out
            for table, name, opened in (
                    ("secrets", lambda r: f"secret {r['grp']}/{r['name']}",
                     lambda r: _aead()(self._key).decrypt(r["nonce"], r["ciphertext"], self._aad(
                         r["grp"], r["name"], r["key_id"])).decode("utf-8")),
                    ("studio_passwords", lambda r: f"{r['which']} Studio password of {r['machine']}", self._spw_open),
                    ("slot_key_deliveries", lambda r: f"held slot key of {r['machine']}", self._sk_open)):
                for r in self.conn.execute(f"SELECT * FROM {table} WHERE ciphertext IS NOT NULL").fetchall():
                    try:
                        v = opened(r)
                    except Exception:                            # noqa: BLE001
                        lost.append(name(r))
                        continue
                    if table != "secrets" or len(v) >= 6:
                        out.add(v)
        if lost:
            out.missing = "in the secret store these cannot be opened: " + ", ".join(lost) + " (set them again, or delete them)"
        return out

    @staticmethod
    def _changed() -> None:
        """v0.181.430: whoever keeps a list of the known secrets reads it again."""
        from foundry_training.redact import changed
        changed()

    # ------------------------------------------------------------------ Studio passwords

    SPW_RE = re.compile(r"^[A-Za-z0-9-]{16,64}\Z")
    ACCOUNT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,19}\Z")

    @staticmethod
    def _spw_aad(machine: str, which: str, attempt: str, key_id: str) -> bytes:
        return f"studio|{machine}|{which}|{attempt}|{key_id}".encode()

    def _spw_open(self, r) -> str:
        key = self._need_key()
        try:
            return _aead()(key).decrypt(r["nonce"], r["ciphertext"], self._spw_aad(
                r["machine"], r["which"], r["attempt"], r["key_id"])).decode("utf-8")
        except Exception:                                        # noqa: BLE001
            raise SecretStoreError("the stored Studio password cannot be opened (it was "
                                   "changed outside Foundry): the slot's next move to another "
                                   "user sets a new one", "corrupt", 500) from None

    def _spw_put(self, machine: str, which: str, attempt: str, value: str, account: str,
                 owner: str, signin_id: str) -> None:
        key = self._need_key()
        nonce = os.urandom(12)
        ct = _aead()(key).encrypt(nonce, value.encode("utf-8"),
                                  self._spw_aad(machine, which, attempt, self._key_id))
        self.conn.execute("INSERT INTO studio_passwords (machine, which, attempt, account, owner, "
                          "signin_id, ciphertext, nonce, key_id, set_at) VALUES "
                          "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(machine, which) DO UPDATE "
                          "SET attempt=excluded.attempt, account=excluded.account, "
                          "owner=excluded.owner, signin_id=excluded.signin_id, "
                          "ciphertext=excluded.ciphertext, nonce=excluded.nonce, "
                          "key_id=excluded.key_id, set_at=excluded.set_at",
                          (machine, which, attempt, account, owner, signin_id, ct, nonce,
                           self._key_id, self.clock()))

    def stage_studio_password(self, machine: str, attempt: str, value: str, owner: str,
                              signin_id: str) -> None:
        """A new password the coordinator is about to set on the slot (v0.181.348, D61): kept
        as `pending` until the slot set it (a later attempt replaces it). Raises 503 while
        locked: the reset does not run then."""
        if not isinstance(value, str) or not self.SPW_RE.match(value):
            raise SecretStoreError("password: 16 to 64 letters, digits and -", "invalid_value")
        if not re.fullmatch(r"[0-9a-f]{8,32}", str(attempt or "")):
            raise SecretStoreError("attempt: 8 to 32 hex digits", "invalid")
        with self._lock:
            self._spw_put(str(machine), "pending", attempt, value, "", str(owner or "")[:80],
                          str(signin_id or "")[:40])
        self._changed()

    def confirm_studio_password(self, machine: str, attempt: str, account: str,
                                signin_id: Optional[str] = None) -> str:
        """The slot set the pending password of `attempt` for `account`: it becomes the
        current one ("set"; "": no such pending attempt, nothing changes). Confirming the
        current password's own attempt again is answered "again" (a confirm whose answer was
        lost). v0.181.354 (C-6): with `signin_id`, only a password staged for that sign-in."""
        if not self.ACCOUNT_RE.match(str(account or "")):
            raise SecretStoreError("account: a local account name", "invalid")
        with self._lock:
            r = self.conn.execute("SELECT * FROM studio_passwords WHERE machine=? AND "
                                  "which='pending' AND attempt=?", (str(machine), str(attempt))
                                  ).fetchone()
            if r and signin_id is not None and r["signin_id"] != str(signin_id):
                return ""                     # staged for an earlier sign-in: stale
            if not r:
                done = self.conn.execute(
                    "SELECT account, signin_id FROM studio_passwords WHERE machine=? AND "
                    "which='current' AND attempt=?", (str(machine), str(attempt))).fetchone()
                return "again" if done and done["account"] == str(account) and (
                    signin_id is None or done["signin_id"] == str(signin_id)) else ""
            value = self._spw_open(r)
            self.conn.execute("BEGIN")
            try:
                self._spw_put(str(machine), "current", r["attempt"], value, account, r["owner"],
                              r["signin_id"])
                self.conn.execute("DELETE FROM studio_passwords WHERE machine=? AND "
                                  "which='pending'", (str(machine),))
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
        return "set"

    def studio_password_meta(self, machine: str) -> Optional[dict]:
        """The current password's facts, never its value (works while locked): {account,
        owner, signin_id, set_at, pending} or None."""
        with self._lock:
            rows = {r["which"]: r for r in self.conn.execute(
                "SELECT which, account, owner, signin_id, set_at FROM studio_passwords WHERE "
                "machine=?", (str(machine),))}
        cur = rows.get("current")
        if not cur and "pending" not in rows:
            return None
        return {"set": cur is not None, "account": cur["account"] if cur else "",
                "owner": cur["owner"] if cur else "", "signin_id": cur["signin_id"] if cur else "",
                "set_at": cur["set_at"] if cur else None, "pending": "pending" in rows}

    def studio_password(self, machine: str, which: str = "current") -> Optional[str]:
        """The current (or, for an admin, the pending) password of the machine's Studio
        account (None: none). Raises 503 while locked. Only the admin's Access -> Machines
        and the new owner's My account call this; no pull does."""
        if which not in ("current", "pending"):
            raise SecretStoreError("which: current or pending", "invalid")
        with self._lock:
            r = self.conn.execute("SELECT * FROM studio_passwords WHERE machine=? AND "
                                  "which=?", (str(machine), which)).fetchone()
            return self._spw_open(r) if r else None

    def drop_studio_password(self, machine: str) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM studio_passwords WHERE machine=?", (str(machine),))
        self._changed()

    # ------------------------------------------------------------------ slot key deliveries

    # v0.181.354 (D62 part 2, contract 1): the slot side reads `-` or this (foundry-slot reseed)
    SLOT_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{20,200}\Z")

    @staticmethod
    def _sk_aad(machine: str, signin_id: str, key_id: str) -> bytes:
        return f"slotkey|{machine}|{signin_id}|{key_id}".encode()

    def _sk_open(self, r) -> str:
        key = self._need_key()
        try:
            return _aead()(key).decrypt(r["nonce"], r["ciphertext"], self._sk_aad(
                r["machine"], r["signin_id"], r["key_id"])).decode("utf-8")
        except Exception:                                        # noqa: BLE001
            raise SecretStoreError("the held slot key cannot be opened (it was changed outside "
                                   "Foundry): make a new code for the slot on Access -> Machines",
                                   "corrupt", 500) from None

    def hold_slot_key(self, machine: str, signin_id: str, value: str, key_hash: str) -> None:
        """Keep a Windows slot's new slot key (its value, encrypted) for the move's sign-in
        until the slot took it (v0.181.354, D62): one per machine, a later move replaces it.
        Raises 503 while locked."""
        if not isinstance(value, str) or not self.SLOT_KEY_RE.match(value):
            raise SecretStoreError("slot key: 20 to 200 letters, digits, _ and -", "invalid_value")
        sid = str(signin_id or "")
        if not re.fullmatch(r"[0-9a-f]{8,40}", sid):
            raise SecretStoreError("signin_id: hex digits", "invalid")
        with self._lock:
            key = self._need_key()
            nonce = os.urandom(12)
            ct = _aead()(key).encrypt(nonce, value.encode("utf-8"),
                                      self._sk_aad(str(machine), sid, self._key_id))
            self.conn.execute("INSERT INTO slot_key_deliveries (machine, signin_id, key_hash, "
                              "ciphertext, nonce, key_id, made_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                              "ON CONFLICT(machine) DO UPDATE SET signin_id=excluded.signin_id, "
                              "key_hash=excluded.key_hash, ciphertext=excluded.ciphertext, "
                              "nonce=excluded.nonce, key_id=excluded.key_id, "
                              "made_at=excluded.made_at",
                              (str(machine), sid, str(key_hash or ""), ct, nonce, self._key_id,
                               self.clock()))
        self._changed()

    def slot_key_held(self, machine: str) -> Optional[dict]:
        """The held slot key's facts, never its value (works while locked): {signin_id,
        key_hash, made_at} or None."""
        with self._lock:
            r = self.conn.execute("SELECT signin_id, key_hash, made_at FROM slot_key_deliveries "
                                  "WHERE machine=?", (str(machine),)).fetchone()
        return dict(r) if r else None

    def slot_key_delivery(self, machine: str, signin_id: str) -> Optional[dict]:
        """{value, key_hash} of the slot key held for this machine and sign-in (None: none,
        or held for another sign-in). Raises 503 while locked. Only the coordinator's stage of
        that sign-in's Studio password reads it; no pull does."""
        with self._lock:
            r = self.conn.execute("SELECT * FROM slot_key_deliveries WHERE machine=? AND "
                                  "signin_id=?", (str(machine), str(signin_id or ""))).fetchone()
            if not r:
                return None
            return {"value": self._sk_open(r), "key_hash": r["key_hash"]}

    def drop_slot_key(self, machine: str, signin_id: Optional[str] = None) -> bool:
        """Forget the held slot key (only the one of `signin_id` when given). True when one
        was dropped."""
        with self._lock:
            if signin_id is None:
                n = self.conn.execute("DELETE FROM slot_key_deliveries WHERE machine=?",
                                      (str(machine),)).rowcount
            else:
                n = self.conn.execute("DELETE FROM slot_key_deliveries WHERE machine=? AND "
                                      "signin_id=?", (str(machine), str(signin_id))).rowcount
        self._changed()
        return bool(n)

    # ------------------------------------------------------------------ audit

    def record_pull(self, client: str, addr: str, agent: str, transport: str, project: str,
                    slot: str, served: list[dict], outcome: str, detail: str = "",
                    via: str = "") -> None:
        now = self.clock()
        names = [f"{s['group']}/{s['name']}" for s in served]
        with self._lock:
            self.conn.execute(
                "INSERT INTO secret_pulls (ts, client, addr, agent, transport, project, slot, "
                "names, outcome, detail, via) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (now, client[:80], addr[:80], agent[:160], transport[:10], project[:40],
                 slot[:40], json.dumps(names), outcome[:20], detail[:300], via[:10]))
            if outcome in ("ok", "unchanged"):
                for s in served:
                    self.conn.execute("UPDATE secrets SET last_pulled_at=?, last_pulled_by=?, "
                                      "last_pulled_addr=? WHERE grp=? AND name=?",
                                      (now, client[:80], addr[:80], s["group"], s["name"]))

    def has_pulled(self, client: str) -> bool:
        with self._lock:
            return self.conn.execute("SELECT 1 FROM secret_pulls WHERE client=? AND outcome IN "
                                     "('ok', 'unchanged') LIMIT 1", (client,)).fetchone() is not None

    def pullers(self, way: str) -> list[str]:
        """The clients whose newest answered pull came this way: "http", "own" (the router's own
        HTTPS listener; an https pull from before the way was kept counts too) or "proxy"."""
        with self._lock:
            rows = self.conn.execute(
                "SELECT client, transport, via, MAX(id) FROM secret_pulls WHERE outcome IN "
                "('ok', 'unchanged') AND transport IN ('http', 'https') GROUP BY client "
                "ORDER BY client").fetchall()
        # "own" and "http" both: a proxy on the listener that says its caller used plain http
        return [r["client"] for r in rows if way == (r["via"] or "own" if r["transport"] == "https"
                                                     else "http") or way == r["via"]]

    def pulls(self, limit: int = 100, client: str = "", project: str = "") -> list[dict]:
        q, args = "SELECT * FROM secret_pulls WHERE 1=1", []
        if client:
            q += " AND client=?"
            args.append(client)
        if project:
            q += " AND project=?"
            args.append(project)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(max(1, min(int(limit), 1000)))
        out = []
        with self._lock:
            rows = self.conn.execute(q, args).fetchall()
        for r in rows:
            d = dict(r)
            d["names"] = json.loads(d.get("names") or "[]")
            out.append(d)
        return out

    def prune(self, days: int) -> int:
        if not days or days <= 0:
            return 0
        cut = self.clock() - days * 86400
        with self._lock:
            return self.conn.execute("DELETE FROM secret_pulls WHERE ts < ?", (cut,)).rowcount
