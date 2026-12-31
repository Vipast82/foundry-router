"""The sign-in of each Claude account at Meridian (v0.181.425, docs/MERIDIAN_AUTH.md).

Everything names the profile of one connection: its state (GET /profiles/list), signing in again and
renewing its token. The owner opens a link, signs in and pastes the code; the code goes straight to
Meridian. Meridian 1.80 and later does this over HTTP. An older one needs the companion on its host
(contrib/meridian-auth-service).

Kept per account (ug_state `signin:<claude_accounts.key_of>`): signed in or not, until when, when it was
looked at, which other connections have the same account. Neither the e-mail address or organization that
Meridian also tells, nor a code or a link, is ever stored, logged or put in an alert.
"""

from __future__ import annotations

import logging
import re
import secrets
from typing import Any, Optional

from .claude_accounts import key_of, profile_of

log = logging.getLogger("foundry_router.meridian_signin")

LOGIN_S = 600.0                      # how long Meridian keeps a sign-in open
FRESH_S = 3600.0                     # an older "signed out" holds nobody
LOOKS, APART_S = 2, 45.0             # so many looks in a row say it, each this long after the one before
WARN_DAYS = (7, 1)
COMPANION = 2                        # from this version it gives a profile's files back to their owner
_CODE = re.compile(r"^[A-Za-z0-9._~:/?#&%=+-]{1,4096}$")      # the code, or the whole address it came in

_WHY = {
    "no_code": "that is not the whole code: copy it again and paste all of it",
    "state_mismatch": "this code belongs to another sign-in: open the link shown here and paste its code",
    "expired_login": "this sign-in is no longer open: start it again",
    "login_denied": "Claude did not allow the sign-in",
    "exchange_failed": "Claude did not take the code: start the sign-in again",
    "write_failed": "Meridian could not save the sign-in: look at the rights of its profile folder",
    "credentials_readonly": "this profile's sign-in is read only at Meridian",
    "missing_config_dir": "this profile has no folder of its own at Meridian",
    "unsupported_profile_type": "this kind of profile has no Claude sign-in",
    "unknown_profile": "Meridian has no profile with this name",
}


def _error(text: str, code: str = "signin", status: int = 400):
    from .usage_stop import StopError
    return StopError(text, code, status)


def _json(r: Any) -> dict:
    try:
        d = r.json()
    except Exception:                                            # noqa: BLE001
        return {}
    return d if isinstance(d, dict) else {}


def _said(r: Any) -> str:
    """Why Meridian refused, in our own words (its answer may name an account)."""
    d = _json(r)
    e = d.get("error")
    code = d.get("code") or (e.get("type") if isinstance(e, dict) else "") or ""
    if code in _WHY:
        return _WHY[code]
    if r.status_code in (401, 403):
        return "Meridian refused this connection's key"
    return f"Meridian answered HTTP {r.status_code}"


class SignIn:
    """One per usage guard (`guard.signin`): it has the accounts, their rows and the clock."""

    def __init__(self, guard):
        self.guard, self.svc, self.clock = guard, guard.svc, guard.clock
        self.open: dict[str, dict] = {}          # id -> the sign-in that waits for its code, in memory only

    # ------------------------------------------------------------------ which there are

    def _conns(self) -> list[tuple]:
        """[(name, configuration)] of the Meridian connections, also of one in the other dialect."""
        from .usage_stop import takes_plan
        return [(n, c) for n, c in self.guard._conns() if takes_plan(c) != "cliproxy"]

    def _of(self, name: str) -> Any:
        c = next((c for n, c in self._conns() if n == name), None)
        if c is None:
            raise _error("there is no Meridian connection with this name", "unknown", 404)
        return c

    def state(self, c: Any) -> dict:
        return self.guard._get(f"signin:{key_of(c)}")

    def profile(self, c: Any) -> str:
        """The profile this connection signs in: the one it names, or the only one its Meridian has."""
        return profile_of(c) or str(self.state(c).get("only") or "")

    def signed_out(self, name: str) -> bool:
        c = next((c for n, c in self._conns() if n == name), None)
        return c is not None and self._gone(c)

    def _gone(self, c: Any) -> bool:
        """Two looks in a row said that it is signed out, and no call got through since. One look says
        little: the token may just have run out, and Meridian renews it with the next call."""
        r = self.state(c)
        return (r.get("in") is False and int(r.get("n") or 1) >= LOOKS
                and self.clock() - float(r.get("ts") or 0) <= FRESH_S and not self._worked(c, r["ts"]))

    def in_doubt(self) -> bool:
        """Did the last look say it of an account for the first time? Then it is asked again in a minute."""
        return any(r.get("in") is False and int(r.get("n") or 1) < LOOKS and self.clock() - float(
            r.get("ts") or 0) <= FRESH_S and not self._worked(c, r["ts"])
            for c in (c for _, c in self._conns()) for r in [self.state(c)])

    def _worked(self, c: Any, since: float) -> bool:
        """Did a Claude call on this account that began after `since` succeed?"""
        from .usage_guard import claude_model
        key = key_of(c)
        names = {n for n, x in self._conns() if key_of(x) == key}
        return any(x["backend"] in names and claude_model(x["model"]) for x in self.guard.db.query(
            "SELECT DISTINCT backend, model FROM usage_events WHERE ts>? AND status='settled'", (since,)))

    # ------------------------------------------------------------------ talking to Meridian

    async def _ask(self, c: Any, method: str, path: str, body: Optional[dict] = None, timeout: float = 30,
                   **headers: str) -> Any:
        from .usage_stop import usage_root
        if c.api_key:
            headers = {**headers, "Authorization": f"Bearer {c.api_key}", "x-api-key": c.api_key}
        try:
            return await self.svc.meridian_usage.client.request(
                method, usage_root(c.url) + path, headers=headers, timeout=timeout,
                **({"json": body} if body is not None else {}))
        except Exception as e:                                   # noqa: BLE001
            raise _error(f"Meridian was not reached ({type(e).__name__})", "unreachable", 502) from None

    async def read(self) -> int:
        """The state of every account's sign-in, one question per Meridian. Never fails."""
        from .usage_stop import usage_root
        roots: dict = {}
        for n, c in self._conns():
            roots.setdefault((usage_root(c.url), c.api_key or ""), []).append((n, c))
        done = 0
        for rows in roots.values():
            try:
                done += await self._read_one(rows)
            except Exception as e:                               # noqa: BLE001 (the last state stays, with its age)
                log.debug("the sign-ins of a Meridian were not read: %s", type(e).__name__)
        try:
            await self._read_companion()
            self.warn()
        except Exception:                                        # noqa: BLE001
            log.warning("the sign-in of the Claude accounts was not checked", exc_info=True)
        return done

    async def _read_one(self, rows: list[tuple]) -> int:
        r, now, done = await self._ask(rows[0][1], "GET", "/profiles/list", timeout=10), self.clock(), 0
        found = _json(r).get("profiles")
        for n, c in rows:
            key, was = f"signin:{key_of(c)}", self.state(c)
            if r.status_code >= 400 or not isinstance(found, list):
                self.guard._put(key, {**was, "error": "old" if r.status_code in (404, 405) else "failed",
                                      "tried": now})
                continue
            listed = {str(p.get("id") or p.get("name") or ""): p for p in found if isinstance(p, dict)}
            only = next(iter(listed)) if len(listed) == 1 else ""
            p = listed.get(profile_of(c) or only)
            if p is None:
                self.guard._put(key, {"ts": now, "only": "", "error": "unknown" if profile_of(c) else "unnamed"})
                continue
            until, looked = p.get("refreshTokenExpiresAt"), p.get("lastCheckedAt")
            until = until / 1000 if isinstance(until, (int, float)) and until > 0 else None
            if until is None and isinstance(p.get("daysUntilRenewal"), (int, float)):
                until = now + p["daysUntilRenewal"] * 86400
            names = {profile_of(x): m for m, x in rows}
            # (Meridian has not looked at this one yet: nothing is known)
            is_in = p.get("loggedIn") if isinstance(p.get("loggedIn"), bool) else None
            is_in = None if p.get("authProvenance") == "never" and not is_in else is_in
            times, last = 1, float(was.get("ts") or 0)
            if is_in is False and was.get("in") is False and not self._worked(c, last):
                times = int(was.get("n") or 1) + (now - last >= APART_S)
            self.guard._put(key, {
                "ts": now, "only": only, "error": "",
                "in": is_in, **({"n": times} if is_in is False else {}),
                "until": until, "checked": looked / 1000 if isinstance(looked, (int, float)) else now,
                "twins": [names.get(str(d)) or "another profile" for d in p.get("duplicateOf") or []][:8]})
            done += 1
        return done

    async def _read_companion(self) -> None:
        from .meridian_auth import _companion
        url, _ = _companion(self.svc)
        if not url:
            return self.guard._drop("signin_companion")
        try:
            r = await self.svc.meridian_usage.client.get(url + "/health", timeout=5)
            d = _json(r) if r.status_code < 400 else {}
        except Exception:                                        # noqa: BLE001
            d = {}
        self.guard._put("signin_companion", {"ok": bool(d.get("ok")), "version": int(d.get("version") or 1)})

    # ------------------------------------------------------------------ in time

    def warn(self) -> list[str]:
        """An alert 7 days and 1 day before a sign-in runs out, and at once when an account is signed out."""
        out, names, now = [], set(), self.clock()
        for n, c in self._conns():
            names.add(n)
            r, told = self.state(c), self.guard._get(f"signin_told:{n}")
            if r.get("in") is None or r.get("error") or now - float(r.get("ts") or 0) > FRESH_S:
                continue                                         # nothing new is known: nothing changes
            gone = self._gone(c)
            if r["in"] is False and not gone and not self._worked(c, r["ts"]):
                continue                                         # (said once: it is asked again)
            left = (r["until"] - now) / 86400 if r.get("until") else None
            level = "out" if gone else next((
                f"{d}d" for d in sorted(WARN_DAYS) if left is not None and left <= d), "")
            if level == (told.get("level") or ""):
                continue
            for key in [told["key"]] if told.get("key") else []:
                self.svc.control._resolve(key, "it is signed in again" if not level else "it is more urgent now")
            if not level:
                self.guard._drop(f"signin_told:{n}")
                continue
            out.append(n)
            key = f"signin:{n}:{level}:{int(now)}"
            self.guard._put(f"signin_told:{n}", {"level": level, "key": key})
            day = "a day" if level == "1d" else f"{level[:-1]} days"
            self.svc.control.raise_alert(
                key, "usage", "critical" if gone else "warning",
                f"{n}: signed out of Claude" if gone else f"{n}: its Claude sign-in runs out within {day}",
                (f"Nothing runs over {n} until somebody signs it in again. Work goes on with the next Claude "
                 "account or the next model on a persona's list; the other accounts are untouched. " if gone else
                 "After that nothing runs over it. ") + "Backends → Claude sign-in → Sign in again.",
                {"facts": {"provider": "Claude", "connection": n}})
        for row in self.guard.db.query("SELECT key FROM ug_state WHERE key LIKE 'signin_told:%'"):
            n = row["key"].partition(":")[2]
            if n not in names:                                   # the connection is gone
                self.svc.control._resolve(self.guard._get(row["key"]).get("key") or "", "the connection was removed")
                self.guard._drop(row["key"])
        return out

    # ------------------------------------------------------------------ the page

    def view(self) -> dict:
        from .meridian_auth import auth_settings
        rows, comp = [], self.guard._get("signin_companion")
        for n, c in self._conns():
            r, now_in = self.state(c), self.state(c).get("in")
            if now_in is False and not self._gone(c):
                now_in = True if self._worked(c, r["ts"]) else None
            rows.append({"connection": n, "profile": self.profile(c), "named": bool(profile_of(c)),
                         "signed_in": now_in, "doubt": now_in is None and r.get("in") is False, "until": r.get("until"), "checked": r.get("checked"),
                         "read": r.get("ts"), "error": r.get("error") or "", "twins": r.get("twins") or []})
        return {"rows": rows, "accounts": self.guard.account_rows(), "unnamed": self.guard.unnamed(), "companion": {"set": bool(auth_settings(self.svc.db)["url"]), **comp,
                                            "old": bool(comp.get("ok")) and comp.get("version", 1) < COMPANION}}

    # ------------------------------------------------------------------ what the owner does

    def _named(self, c: Any) -> str:
        p = self.profile(c)
        if not p:
            raise _error("this connection names no profile, and its Meridian has several or did not say which: "
                         "set 'profile (Claude account)' on the connection first", "no_profile", 409)
        return p

    async def start(self, name: str) -> dict:
        """{id, url, until}: the link to sign this account in again."""
        c = self._of(name)
        p, now = self._named(c), self.clock()
        self.open = {k: v for k, v in self.open.items() if v["until"] > now and v["connection"] != name}
        r = await self._ask(c, "POST", "/profiles/login/start", {"profile": p})
        d, way = _json(r), "meridian"
        if r.status_code in (404, 405) and d.get("code") not in _WHY:      # it has no such address: before 1.80
            d, way = await self._companion_start(p), "companion"
        elif r.status_code >= 400:
            raise _error(_said(r), "refused", 409)
        url = str(d.get("pasteAuthorizeUrl") or d.get("authorizeUrl") or d.get("url") or "")
        ref = str(d.get("loginId") or d.get("session_id") or "")
        if not url.startswith("https://") or not ref:
            raise _error("Meridian gave no link to sign in", "no_link", 502)
        if way == "meridian" and str(d.get("profile") or p) != p:
            raise _error("Meridian started this for another profile: nothing was done", "other_profile", 502)
        sid = secrets.token_urlsafe(16)
        self.open[sid] = {"connection": name, "profile": p, "ref": ref, "way": way, "until": now + LOGIN_S}
        return {"id": sid, "connection": name, "url": url, "until": now + LOGIN_S, "way": way}

    async def _companion_start(self, p: str) -> dict:
        from .meridian_auth import login_start
        try:
            d = await login_start(self.svc, p)
        except Exception as e:                                   # noqa: BLE001
            raise _error(f"the companion was not reached ({type(e).__name__})", "unreachable", 502) from None
        if d.get("configured") is False:
            raise _error("this Meridian is older than 1.80 and cannot sign in from here: update it, or set up "
                         "the companion below", "too_old", 409)
        if not d.get("ok"):
            raise _error("the companion got no link from Meridian: look at its log on that machine", "no_link", 502)
        return d

    async def complete(self, name: str, sid: str, code: str, who: str) -> dict:
        """Hand the code to Meridian, then look at this profile's sign-in."""
        o, code = self.open.get(sid), str(code or "").strip()
        if not o or o["connection"] != name or o["until"] <= self.clock():
            self.open.pop(sid, None)
            raise _error(_WHY["expired_login"], "expired", 410)
        if not _CODE.match(code):
            raise _error(_WHY["no_code"], "bad_code", 400)
        c = self._of(name)
        if self.profile(c) != o["profile"]:
            self.open.pop(sid, None)
            raise _error("this connection names another profile now: start the sign-in again", "expired", 409)
        if o["way"] == "companion":
            from .meridian_auth import login_complete
            self.open.pop(sid, None)
            try:
                d = await login_complete(self.svc, o["ref"], code)
            except Exception as e:                               # noqa: BLE001
                raise _error(f"the companion did not finish it ({type(e).__name__})", "refused", 502) from None
            if not d.get("ok"):
                raise _error("the sign-in did not work: start it again", "refused", 409)
        else:
            r = await self._ask(c, "POST", "/profiles/login/complete", {"loginId": o["ref"], "code": code}, 60)
            d = _json(r)
            if r.status_code >= 400 or d.get("success") is False:
                if not d.get("retryable"):
                    self.open.pop(sid, None)
                raise _error(_said(r), "refused", 409)
            self.open.pop(sid, None)
            if str(d.get("profile") or o["profile"]) != o["profile"]:
                raise _error("Meridian signed in another profile than this connection's: check its profiles",
                             "other_profile", 502)
        return await self._after(name, c, who, "signed in again")

    async def refresh(self, name: str, who: str) -> dict:
        """A new token for this connection's profile, without a sign-in."""
        c = self._of(name)
        p = self._named(c)
        r = await self._ask(c, "POST", "/auth/refresh", **{"x-meridian-profile": p})
        d = _json(r)
        if r.status_code in (404, 405):
            from .meridian_auth import companion_refresh
            try:
                d = await companion_refresh(self.svc, p)
            except Exception as e:                               # noqa: BLE001
                raise _error(f"the companion was not reached ({type(e).__name__})", "unreachable", 502) from None
            if d.get("configured") is False:
                raise _error("this Meridian cannot do it from here: update it", "too_old", 409)
            if not d.get("ok"):
                raise _error("no new token: sign in again", "refused", 409)
        elif r.status_code >= 400 or d.get("success") is False:
            raise _error("no new token: sign in again" if r.status_code == 500 else _said(r), "refused", 409)
        elif d.get("profile") != p and not self.state(c).get("only"):
            raise _error("this Meridian does not say which profile it renewed: update it", "other_profile", 502)
        return await self._after(name, c, who, "renewed its token")

    async def _after(self, name: str, c: Any, who: str, did: str) -> dict:
        self.guard._note(who, f"{name}: {did}")
        self.svc.meridian_usage.clear_cache(limited=True)        # a person did it: read now
        self.guard._read = 0.0                                   # and its week at the next look
        await self.read()
        return next(x for x in self.view()["rows"] if x["connection"] == name)

