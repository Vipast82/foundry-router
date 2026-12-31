"""Every Claude subscription by itself (v0.181.425, docs/USAGE_GUARD.md "Several Claude accounts").

An account is a connection's address and its `meridian_profile`: two connections with both equal are
one. Its id is the name its weekly figures have (`<its first connection>:claude`), kept in ug_state as
`acct:<hash of address and profile>`: a renamed or re-added connection finds its stop and figures.

  one or two   another address or profile can lead to the same subscription. Two whose figures of one
               round agree (week and reset) are taken for one (`same`). They become two again only when
               both have a fresh reading of the same round and the resets differ, or the week differs
               twice in a row (`compare`). Anything old, failed or missing changes nothing.
  held         a stop holds its own account, every one not yet shown to be another subscription, one
               without a named profile at the same address (Meridian decides whose it uses), and
               whatever serves Claude and is no subscription (`stop_on`).
  the rows     `stop:claude` stays one row, with `by` = {account: its stop}. A version before this one
               reads the outer part and stops all of Claude; a row without `by` holds every account
               there is. `allow:claude` is written only when every account has one, else `allow_by:claude`,
               which an older version does not know: it judges anew.
  the next     `order`: the connections of one model, a held or used up account last. A session stays
               with the account it has (usage_seats): the prompt cache is per account.

ChatGPT keeps one stop for the whole provider: its account is "" everywhere. "*" = all of Claude, for an
alarm that belongs to no account.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Optional

log = logging.getLogger("foundry_router.claude_accounts")

SCHEMA = ["CREATE TABLE IF NOT EXISTS usage_seats (session TEXT PRIMARY KEY, account TEXT, backend TEXT, "
          "ts REAL, since REAL, was TEXT)"]
ALL = "*"
NEAR_PCT, NEAR_S = 3.0, 600.0
WEEK_S = 7 * 86400
FIVE_KEPT_S = 1800                    # a full 5-hour window without a reset time counts this long
SEAT_S = 7 * 86400


def _h(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def profile_of(b: Any) -> str:
    return str(getattr(b, "meridian_profile", None) or "").strip()


def key_of(b: Any) -> str:
    from .usage_stop import usage_root
    return _h(f"{usage_root(getattr(b, 'url', '')).lower()}|{profile_of(b)}")


def join_rows(key: str, x: str, y: str) -> str:
    """Two versions of one stop row (json): every account that is stopped in either. One without `by`
    holds all, so the result has none either."""
    from .usage_stop import _known, by_cache
    a, b = _known(x), _known(y)
    if key != "stop:claude" or not a or not b:
        return y if b else x
    out = {**a, **b}
    if a.get("by") and b.get("by"):
        out["by"] = {**a["by"], **b["by"]}
        for k in set(a["by"]) & set(b["by"]):
            if by_cache(a["by"][k]) and not by_cache(b["by"][k]):
                out["by"][k] = {**b["by"][k], "unchecked": True}
    else:
        out.pop("by", None)
    if by_cache(a) or by_cache(b):
        out["unchecked"] = True
    return json.dumps(out)


OWN_LIMITS = ("daily_share_pct", "runout_from_pct")


def own_of(cfg: Any) -> dict:
    """{account key: {limit: percent}} of a configuration: the lowest of the connections with that key."""
    from .usage_stop import takes_plan
    out: dict = {}
    for c in cfg.backend_pool.internal.backends if hasattr(cfg, "backend_pool") else ():
        if takes_plan(c):
            mine = out.setdefault(key_of(c), {})
            for k in OWN_LIMITS:
                if (v := getattr(c, k, None)) is not None:
                    mine[k] = min(v, mine.get(k, v))
    return out


class AccountRules:
    """UsageGuard's accounts. The host gives db, svc, clock, cfg, _get, _put, _drop."""

    # ------------------------------------------------------------------ which there are

    def _conns(self) -> list[tuple]:
        """[(name, configuration)] of every connection in front of a Claude plan, in the pool's order."""
        from .usage_guard import claude_model
        from .usage_stop import takes_plan
        out = []
        for n, s in (getattr(getattr(self.svc, "pool", None), "backends", None) or {}).items():
            kind = takes_plan(s.config)
            if kind == "meridian" or kind and any(claude_model(m) for m in getattr(s, "models", None) or []):
                out.append((n, s.config))
        return out

    def _acct_rows(self) -> dict:
        return {r["key"][5:]: self._get(r["key"]) for r in self.db.query(
            "SELECT key FROM ug_state WHERE key LIKE 'acct:%'")}

    def accounts(self) -> dict:
        """{id: {id, name, connections, named}} of the Claude accounts in the pool, highest priority
        first: the order in which they take over from each other."""
        from .usage_stop import takes_plan, usage_root
        conns = self._conns()
        sig = tuple((n, key_of(c), getattr(c, "priority", 0)) for n, c in conns)
        kept = getattr(self, "_accts_kept", None)
        if kept and kept[0] == sig:
            return kept[1]
        rows, out = self._acct_rows(), {}
        for n, c in conns:                               # (in the pool's order: the first one names it)
            h = key_of(c)
            if h not in rows:
                taken, i, k = {r.get("id") for r in rows.values()}, f"{n}:claude", 2
                while i in taken:
                    i, k = f"{n}~{k}:claude", k + 1
                rows[h] = {"id": i, "same": "", "first": self.clock(),
                           "root": _h(usage_root(c.url).lower()),
                           "named": bool(profile_of(c)) or takes_plan(c) == "cliproxy"}
                self._put(f"acct:{h}", rows[h])
        for n, c in sorted(conns, key=lambda x: -(getattr(x[1], "priority", 0) or 0)):
            r = rows[key_of(c)]
            a = r.get("same") or r["id"]
            x = out.setdefault(a, {"id": a, "name": n, "connections": [], "named": True})
            x["connections"].append(n)
            x["named"] = x["named"] and bool(r.get("named"))
        self._accts_kept = (sig, out)
        return out

    def _acct_changed(self) -> None:
        self._accts_kept = None

    def account_of(self, name: str) -> str:
        """The account this connection uses ("" = it is in front of no Claude plan)."""
        return next((a for a, x in self.accounts().items() if name in x["connections"]), "")

    def account_named(self, reading: str) -> str:
        """The account a name of ug_weekly belongs to ("" = none that is known)."""
        base = reading.partition("#")[0]
        for r in self._acct_rows().values():
            if r.get("id") == base:
                return r.get("same") or base
        return self.account_of(base.rpartition(":")[0])

    def label(self, a: str) -> str:
        """What the page calls it: its connection now, or the one it had."""
        x = self.accounts().get(a)
        return x["name"] if x else a.rpartition(":")[0]

    def who(self, p: str, a: str = "") -> str:
        from .usage_stop import PROVIDERS
        many = p == "claude" and a not in ("", ALL) and (len(self.accounts()) > 1 or a not in self.accounts())
        return PROVIDERS[p] + (f" ({self.label(a)})" if many else "")

    def judged(self, p: str) -> list[str]:
        """The accounts of a provider, each stopped by itself."""
        return (list(self.accounts()) or [ALL]) if p == "claude" else [""]

    def alarm_account(self, p: str, aid: str) -> str:
        from .usage_stop import alarm_backend
        if p != "claude":
            return ""
        kind, _, what = aid.partition(":")
        return (self.account_of(alarm_backend(aid)) if kind == "cache" else self.account_named(what)) or ALL

    def mine(self, p: str, a: str, name: str) -> bool:
        """Is this connection one of the account's? (ChatGPT and "all of Claude": every one is.)"""
        if p != "claude" or a in ("", ALL):
            return True
        x = self.accounts().get(a)
        return name in x["connections"] if x else name == self.label(a)

    # ------------------------------------------------------------------ the rows

    def _by(self, what: str, p: str) -> dict:
        """{account: its row} of `stop` or `allow`."""
        row = self._get(f"{what}:{p}")
        if p != "claude":
            return {"": row} if row else {}
        if not row:
            return self._get("allow_by:claude") if what == "allow" else {}
        if isinstance(row.get("by"), dict) and row["by"]:
            return row["by"]
        out = {}
        for n, a in enumerate(self.judged(p)):           # a version before this one, or a restore: all of them
            out[a] = {**row, **({"id": row["id"] + n} if type(row.get("id")) is int else {}), "account": a}
        return out

    def _write(self, what: str, p: str, by: dict) -> None:
        from .usage_stop import by_cache
        key, by = f"{what}:{p}", {a: x for a, x in by.items() if x}
        if p != "claude":
            return self._put(key, by[""]) if by else self._drop(key)
        whole = what == "stop" or ALL in by or set(self.judged(p)) <= set(by)
        if what == "allow":
            if by and not whole:
                self._put("allow_by:claude", by)
            else:
                self._drop("allow_by:claude")
        if not by or not whole:
            return self._drop(key)
        outer = next((x for x in by.values() if by_cache(x)), None) or min(
            by.values(), key=lambda x: float(x.get("pct") or 1000))
        used: dict = {}
        for x in by.values():
            used.update(x.get("used") or {})
        self._put(key, {**outer, "used": used, "by": by})

    def _set_stop(self, p: str, a: str, s: Optional[dict]) -> None:
        self._write("stop", p, {**self._by("stop", p), a: s})

    def _allow(self, p: str, a: str) -> dict:
        by = self._by("allow", p)
        return by.get(a) or by.get(ALL) or {}

    def _set_allow(self, p: str, a: str, v: Optional[dict]) -> None:
        by = self._by("allow", p)
        if ALL in by and a != ALL:                       # what was given to all is from now on each one's own
            whole = by.pop(ALL)
            by = {**{x: whole for x in self.judged(p)}, **by}
        self._write("allow", p, {**by, a: v})

    def settle_rows(self) -> None:
        """A stop or permission of an older version becomes one of every account that exists now."""
        if not self.accounts():
            return
        for what in ("stop", "allow"):
            row = self._get(f"{what}:claude")
            if row and not row.get("by"):
                by = self._by(what, "claude")
                if what == "stop":
                    self._drop("allow_by:claude")
                self._write(what, "claude", by)

    # ------------------------------------------------------------------ whom a stop holds

    def _pair(self, h: str, g: str) -> str:
        return "pair:" + "|".join(sorted((h, g)))

    def another(self, h: str, a: str) -> bool:
        """Was it shown that connection key `h` and account `a` are two subscriptions, and does each
        of them say which one it uses (at one address an unnamed one could be either)?"""
        rows = self._acct_rows()
        live, me = self._live(), rows.get(h) or {}
        its = {k: r for k, r in rows.items() if (r.get("same") or r.get("id")) == a}
        # (what is in no connection any more counts only while nothing else is this account)
        its = {k: r for k, r in its.items() if k in live} or its or {
            k: r for k, r in rows.items() if r.get("id") == a}
        return bool(its) and all(
            k != h and self._get(self._pair(h, k)).get("different")
            and (r.get("root") != me.get("root") or (r.get("named") and me.get("named")))
            for k, r in its.items())

    def stop_on(self, name: str, p: str = "claude") -> dict:
        """The stop that holds what runs by itself on this connection, or {}."""
        by = self._by("stop", p) if p and self.cfg.enabled else {}
        if not by:
            return {}
        first = next(iter(by.values()))
        if p != "claude":
            return first
        a = self.account_of(name)
        if not a:
            return first
        if a in by or ALL in by:
            return by.get(a) or by[ALL]
        h = key_of(dict(self._conns())[name])
        return next((s for x, s in by.items() if not self.another(h, x)), {})

    # ------------------------------------------------------------------ one subscription or two

    def compare(self, now: float, figs: dict) -> None:
        """`figs` = {account key: (percent of the week, when it starts over)}: the readings that this
        round brought, and no other."""
        self.accounts()                                  # (every connection has its row, also in the first round)
        rows = self._acct_rows()
        for r in self.db.query("SELECT key FROM ug_state WHERE key LIKE 'pair:%'"):
            if not set(r["key"][5:].split("|")) <= set(figs) and self._get(r["key"]).get("n"):
                self._put(r["key"], {**self._get(r["key"]), "n": 0})         # not in a row any more
        keys = [h for h in figs if h in rows]
        for i, h in enumerate(keys):
            for g in keys[:i]:
                self._compare_two(rows, g, h, figs[g], figs[h], now)
            for g, r in rows.items():                    # one that is in no connection any more
                old = self._get(f"fig:{g}") if g not in figs and g not in self._live() else {}
                if old and now - old["ts"] < 8 * 86400 and old.get("resets_at") and figs[h][1]:
                    apart = abs(figs[h][1] - old["resets_at"]) % WEEK_S
                    if min(apart, WEEK_S - apart) <= NEAR_S and (
                            figs[h][0] >= old["used"] - NEAR_PCT or old["resets_at"] <= now):
                        self._one(rows, g, h)
        for h in keys:
            self._put(f"fig:{h}", {"ts": now, "used": figs[h][0], "resets_at": figs[h][1]})
        self._acct_changed()

    def _live(self) -> set:
        return {key_of(c) for _, c in self._conns()}

    def _compare_two(self, rows: dict, g: str, h: str, x: tuple, y: tuple, at: float) -> None:
        key = self._pair(g, h)
        was = self._get(key)
        if not x[1] or not y[1] or min(x[1], y[1]) <= at:
            return                                       # (without a reset, or with one that is past, nobody can tell)
        apart = abs(x[1] - y[1]) % WEEK_S
        apart = min(apart, WEEK_S - apart)
        if apart <= NEAR_S < abs(x[1] - y[1]):
            return                                       # one of them is still last week's: it says nothing
        if apart > NEAR_S:
            now = {"different": True, "n": 0}
        elif abs(x[0] - y[0]) > NEAR_PCT:
            n = int(was.get("n") or 0) + 1
            now = {"different": bool(was.get("different")) or n >= 2, "n": n}
        else:
            return self._one(rows, g, h)
        if now != was:
            self._put(key, now)
        if now["different"]:
            for a, b in ((g, h), (h, g)):
                if rows[a].get("same") and rows[a]["same"] == rows[b].get("id"):
                    self._part(rows[b]["id"], rows[a])
                    rows[a] = {**rows[a], "same": ""}
                    self._put(f"acct:{a}", rows[a])
                    self._note("router", f"{self.label(rows[a]['id'])} is a Claude subscription of its own",
                               "Its figures and those of the other one differ.")

    def _part(self, x: str, r: dict) -> None:
        """What was counted with account `x` is one of its own (`r`, its row). A stop that was on for both
        stays on for both: nobody can say any more whose it was, and only the owner ends one. No permission
        goes along, and what the week showed meanwhile counts for its pace."""
        a, by, allow = r["id"], self._by("stop", "claude"), self._by("allow", "claude")
        if x in by and a not in by:
            ids = [s["id"] for s in by.values() if type(s.get("id")) is int]
            by[a] = {**by[x], "account": a, **({"id": max(ids) + 1} if ids else {})}
            self._write("stop", "claude", by)
        if allow.pop(a, None):
            self._write("allow", "claude", allow)
        self.db.execute("INSERT OR IGNORE INTO ug_weekly (account, ts, used, resets_at) SELECT ?, ts, used, resets_at "
                        "FROM ug_weekly WHERE account=? AND ts>=?", (a, x, float(r.get("joined") or 0)))

    def _one(self, rows: dict, g: str, h: str) -> None:
        """These two are one subscription: the one that was there first keeps its name, its figures and
        its stop, and gets the other's stop when it has none."""
        if rows[h].get("first", 0) < rows[g].get("first", 0):
            g, h = h, g
        self._put(self._pair(g, h), {"different": False, "n": 0})
        a, b = rows[g].get("same") or rows[g]["id"], rows[h].get("same") or rows[h]["id"]
        if a == b:
            return
        for k, r in rows.items():
            if k != g and (r.get("same") == b or r["id"] == b):
                rows[k] = {**r, "same": a, "joined": self.clock()}
                self._put(f"acct:{k}", rows[k])
        by = self._by("stop", "claude")
        if b in by:
            s = by.pop(b)
            by.setdefault(a, {**s, "account": a})
            self._write("stop", "claude", by)
        allow = self._by("allow", "claude")
        if b in allow or a in by and a in allow:
            allow.pop(b, None)
            if a in by:
                allow.pop(a, None)
            self._write("allow", "claude", allow)
        self._acct_changed()
        self._note("router", f"{b.rpartition(':')[0]} and {a.rpartition(':')[0]} use the same Claude subscription",
                   "Their weekly figures and the time they start over are the same: they are counted as one.")

    # ------------------------------------------------------------------ whose usage is read

    def reading_of(self, c: Any) -> Optional[dict]:
        """Which profile's usage is asked for this connection: {profile, companion}. None = as before
        there were several accounts: one is there, and its connection names nothing."""
        get = c.get if isinstance(c, dict) else lambda k: getattr(c, k, None)
        if isinstance(c, dict) and "usage_profile" not in c:
            s = (getattr(getattr(self.svc, "pool", None), "backends", None) or {}).get(c.get("name"))
            if s is not None:
                return self.reading_of(s.config)
        own, routed = str(get("usage_profile") or "").strip(), str(get("meridian_profile") or "").strip()
        if own:
            return {"profile": own, "companion": True}
        if len({key_of(x) for _, x in self._conns()}) < 2:
            return None
        everybody = str(getattr(self.svc.config_store.config.meridian, "usage_profile", None) or "").strip()
        return {"profile": routed, "companion": bool(routed) and routed == everybody}

    def unnamed(self) -> list[str]:
        """The Meridian connections that name no profile although there are several accounts."""
        from .usage_stop import takes_plan
        return [n for n, c in self._conns() if takes_plan(c) != "cliproxy" and not profile_of(c)] \
            if len(self.accounts()) > 1 else []

    def check_named(self) -> list[str]:
        out = self.unnamed() if self.cfg.enabled else []
        names = {n for n, _ in self._conns()} | {
            r["key"].partition(":")[2] for r in self.db.query("SELECT key FROM ug_state WHERE key LIKE 'noprofile:%'")}
        for n in names:
            key, told = f"usage_no_profile:{n}", self._get(f"noprofile:{n}")
            if n in out and not told:
                self._put(f"noprofile:{n}", {"ts": self.clock()})
                self.svc.control.raise_alert(
                    key, "usage", "warning", f"{n} names no Claude account",
                    "There are several Claude accounts and this connection does not say which profile it "
                    "uses. Meridian then decides it, and each change of the account loses the prompt cache. "
                    "Set its 'profile (Claude account)' under Backends. Until then a stop of any account at "
                    "that address holds it too.", {"facts": {"provider": "Claude", "connection": n}})
            elif told and n not in out:
                self._drop(f"noprofile:{n}")
                self.svc.control._resolve(key, "it names its account now, or there is only one")
        return out

    # ------------------------------------------------------------------ the next account

    @property
    def signin(self):
        """The accounts' sign-in at Meridian (meridian_signin.py)."""
        s = getattr(self, "_signin", None)
        if s is None:
            from .meridian_signin import SignIn
            s = self._signin = SignIn(self)
        return s

    def signed_out(self, name: str) -> bool:
        """Meridian says that this connection's account is signed out."""
        return self.signin.signed_out(name)

    def used_up(self, name: str) -> bool:
        """Is this connection's account at its cutoff, as far as the last reading says, for the week or
        for the 5-hour window, or signed out?"""
        from .guardrails import effective_cutoff
        if self.signed_out(name) or self.window_full(name):
            return True
        r = self._get(f"reading:claude:{name}")
        try:
            return r.get("used") is not None and r["used"] >= effective_cutoff(self.svc.config_store.config, name)
        except Exception:                                        # noqa: BLE001 (no cutoff known: it goes on)
            return False

    def window_full(self, name: str) -> Optional[dict]:
        """{used, resets_at} of this connection's 5-hour window while it is at the cutoff, until it starts
        over. A paid call reads it too (usage.py), so the newer of both readings counts."""
        from .guardrails import effective_cutoff
        from .usage import usage_key
        w, now = self._get(f"reading:claude:{name}").get("five") or {}, self.clock()
        try:
            mu, c = self.svc.meridian_usage, dict(self._conns())[name]
            snap = mu.last_read(usage_key(mu, c)) or {}
            if float(snap.get("read_ts") or 0) > float(w.get("ts") or 0):
                w = {**(self.five_hours(snap) or {}), "ts": snap["read_ts"]}
        except Exception:                                        # noqa: BLE001 (the kept reading counts)
            pass
        if w.get("used") is None or now >= float(w.get("resets_at") or w["ts"] + FIVE_KEPT_S):
            return None
        try:
            return w if w["used"] >= effective_cutoff(self.svc.config_store.config, name) else None
        except Exception:                                        # noqa: BLE001 (no cutoff known: it goes on)
            return None

    def order(self, model: str, states: list, open_only: bool = False) -> list:
        """The connections that serve a Claude model, as the pool found them: this session's own account
        first, one that is stopped or used up last. Only when two accounts serve it. `open_only`: what
        runs by itself gets none of those last ones while another is left, not even when that one fails."""
        from .usage_stop import _claude, automated
        try:
            if len(states) < 2 or not self.cfg.enabled or not _claude(model):
                return states
            of = {s.config.name: self.account_of(s.config.name) for s in states}
            if len({a for a in of.values() if a}) < 2:
                return states
            seat, auto = self._seat_of(self._session()), automated()

            shut = {n: bool(auto and (self.stop_on(n) or self.unguarded(n))) or self.used_up(n) for n in of}
            if open_only and auto and not all(shut.values()):
                states = [s for s in states if not shut[s.config.name]]
            return sorted(states, key=lambda s: (shut[s.config.name], not getattr(s, "healthy", True),
                                                 not (seat and of[s.config.name] == seat["account"])))
        except Exception:                                        # noqa: BLE001 (the pool's own order)
            log.warning("the order of the Claude accounts is not known", exc_info=True)
            return states

    def _session(self, ctx=None) -> str:
        from .usage_next import _who
        return _who(ctx)[0]

    def _seat_of(self, session: str) -> Optional[dict]:
        r = self.db.query_one("SELECT * FROM usage_seats WHERE session=?", (session,)) if session else None
        return r if r and self.clock() - float(r["ts"] or 0) < SEAT_S else None

    def seat(self, ctx) -> None:
        """Write down which account a session's call goes to, when there are several."""
        from .usage_next import _ASIDE
        from .usage_stop import _CHECKING, _claude, automated
        name = getattr(ctx, "backend", "") or ""
        if _CHECKING.get() or _ASIDE.get() or not _claude(ctx.model) or len(self.accounts()) < 2:
            return
        sid, a, now = self._session(ctx), self.account_of(name), self.clock()
        if not sid or not a or self.stop_on(name) and automated(ctx):
            return                                       # (the last gate refuses it)
        r = self._seat_of(sid)
        if r and r["account"] == a and r["backend"] == name:
            if now - float(r["ts"]) > 60:
                self.db.execute("UPDATE usage_seats SET ts=? WHERE session=?", (now, sid))
            return
        moved = bool(r) and r["account"] != a
        self.db.execute("INSERT OR REPLACE INTO usage_seats (session, account, backend, ts, since, was) VALUES "
                        "(?,?,?,?,?,?)", (sid, a, name, now, now if moved or not r else r["since"],
                                          r["account"] if moved else (r["was"] if r else "")))
        self.db.execute("DELETE FROM usage_seats WHERE ts<?", (now - SEAT_S,))
        if moved:
            self.db.log_event("info", "usage_guard", f"a session goes on with the Claude account {self.label(a)} "
                              f"and stays with it, before: {self.label(r['account'])}"[:300], sid[:200])

    def free_account(self) -> str:
        """The account that would take the next sprint: the first that is not stopped, can be read and is
        below its cutoff ("" = none). An account that belongs to one user takes nobody else's."""
        from .user_access import belongs
        own = {n for n, c in self._conns() if belongs(self.svc, c)}
        return next((a for a, x in self.accounts().items() if not own & set(x["connections"]) and any(
            not self.stop_on(n) and not self.unguarded(n) and not self.used_up(n) for n in x["connections"])), "")

    # ------------------------------------------------------------------ what the page shows

    def pace_limits(self, prov: str, a: str, cfg=None) -> tuple:
        """(percent of the week in a day, percent used from which a pace counts) for this account: the
        stricter of its connections' own values, else Claude's."""
        day, runout = (cfg or self.cfg).pace_limits(prov)
        conf = [c for n, c in self._conns() if n in (self.accounts().get(a) or {}).get("connections", ())] \
            if prov == "claude" else []
        own = lambda k: min((v for c in conf if (v := getattr(c, k, None)) is not None), default=None)    # noqa: E731
        kept = self._get_own(conf)
        x, y = (min((v for v in (own(k), kept.get(k)) if v is not None), default=None) for k in OWN_LIMITS)
        return day if x is None else x, runout if y is None else y

    def _get_own(self, conf: list) -> dict:
        rows = [self._get(f"lim:{key_of(c)}").get("ok") or {} for c in conf]
        return {k: min(v) for k in OWN_LIMITS if (v := [r[k] for r in rows if r.get(k) is not None])}

    def own_limits(self) -> dict:
        """{account key: {limit: percent}}: what the owner set last for one account alone, also when its
        connection is gone or the settings were lost with an older version."""
        return {r["key"][4:]: v for r in self.db.query("SELECT key FROM ug_state WHERE key LIKE 'lim:%'")
                if (v := self._get(r["key"]).get("ok"))}

    def note_own_limits(self, before: Any = None) -> None:
        """Keep each account's own limits. A wider one only when the owner changed it in the save that was
        made just now (`before` = the ones until then); anything else only makes them tighter."""
        from .usage_stop import RESTORES, the_owner
        owns = before is not None and bool(the_owner()) and RESTORES.get() is None
        for h, now in own_of(self.svc.config_store.config).items():
            r = self._get(f"lim:{h}")
            if r.get("now") == now or not r and not now:
                continue
            ok = r.get("ok") or {}
            self._put(f"lim:{h}", {"now": now, "ok": now if owns and before.get(h, {}) != now else {
                k: min(v) for k in OWN_LIMITS if (v := [x[k] for x in (ok, now) if x.get(k) is not None])}})

    def account_rows(self) -> list[dict]:
        """Each account's week, cutoff, stop and reset time, in the order they take over."""
        from .usage_stop import plan_cutoffs
        out, cfg = [], self.svc.config_store.config
        cuts = plan_cutoffs(cfg) if hasattr(cfg, "backend_pool") else {}
        only = self.pinned()
        for a, x in self.accounts().items():
            w, held = self._week("claude", a), next(filter(None, map(self.stop_on, x["connections"])), {})
            day, runout = self.pace_limits("claude", a)
            out.append({**x, "day_limit": day, "runout_from": runout, "used": w.get("used"), "resets_at": w.get("resets_at"),
                        "cutoff": min((cuts[n] for n in x["connections"] if n in cuts), default=None),
                        "stop": {k: held.get(k) for k in ("id", "why", "since")} if held else None,
                        "held_by": self.label(held.get("account") or "") if held and held.get("account") not in (
                            a, ALL, None) else "",
                        "window_full": next(filter(None, map(self.window_full, x["connections"])), None),
                        "signed_out": all(map(self.signed_out, x["connections"])),
                        "unguarded": next(filter(None, map(self.unguarded, x["connections"])), ""),
                        "only": [{"persona": q, "connection": n} for q, n in only if n in x["connections"]]})
        return out

    def pinned(self) -> list[tuple]:
        """[(persona, connection)]: personas that use one Claude connection and never the next account."""
        if len(self.accounts()) < 2 or not getattr(self.svc, "personas", None):
            return []
        names = {n for x in self.accounts().values() for n in x["connections"]}
        return [(p["virtual_name"], p["backend"].strip()) for p in self.svc.personas.list()
                if p.get("enabled") and (p.get("backend") or "").strip() in names]
