"""Tells the owner when the Foundry router does not answer, and when it is back (v0.181.407).

A router that is down can send no alert, so this workstation does it: the router does not answer
for `router_down.minutes`, asked once more right then, and not counted while the PC slept. The
message goes to the router's own ntfy (address and a write-only token, handed over with a
heartbeat while all is well); if that takes it not, by e-mail (`router_down.mail`: settings and
password typed on this client's page, the password only in the system's own credential store); if
neither took it, as a notification on this PC. The PC being off as well: nobody notices.

What was told is kept in <state folder>/router-watch.json: a restarted client tells nothing twice.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from foundry_platform import mailer

from . import config, secrets

TOKEN = "ROUTER_DOWN_NTFY_TOKEN"          # handed over by the router
PASSWORD = "ROUTER_DOWN_MAIL_PASSWORD"    # typed on this client's page
WAIT_S = (60, 300, 900, 3600)             # between tries when nothing took the message
BACK_TRIES = 6                            # "it is back" is given up after this many
ASLEEP_S = 180                            # no look for this long: the PC slept, count again
_URL = re.compile(r"^https?://[A-Za-z0-9\[\]:.\-]{1,255}/[A-Za-z0-9_\-]{1,64}$")
NO_STORE = ("this machine keeps secrets in a file, not in the system's own credential store: no "
            "e-mail password is kept here")


def validate(c: dict) -> list[str]:
    errs = []
    for k in ("enabled", "mail"):
        if not isinstance(c.get(k), bool):
            errs.append(f"router_down.{k} must be true or false")
    for k, lo, hi in (("minutes", 2, 1440), ("port", 1, 65535), ("max_per_hour", 1, 60)):
        v = c.get(k)
        if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
            errs.append(f"router_down.{k} must be a whole number from {lo} to {hi}")
    if c.get("security") not in mailer.SECURITY:
        errs.append("router_down.security must be tls or starttls")
    for k, check in (("server", mailer.check_host), ("sender", mailer.check_address),
                     ("to", mailer.check_address)):
        v = c.get(k)
        if not isinstance(v, str):
            errs.append(f"router_down.{k} must be text")
        elif v or c.get("mail") is True:
            try:
                check(v)
            except ValueError as e:
                errs.append(f"router_down.{k}: {e}")
    if not isinstance(c.get("user"), str) or any(not x.isprintable() for x in c.get("user") or ""):
        errs.append("router_down.user must be one line of text")
    return errs


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):          # the token goes to the address it is for
        return None


def post(url: str, title: str, body: str, token: str, tag: str, timeout: float = 10.0) -> None:
    """One message to ntfy. Raises OSError with words that hold no token."""
    req = urllib.request.Request(url, data=body.encode("utf-8"), method="POST", headers={
        "Authorization": f"Bearer {token}", "Title": title, "Priority": "urgent", "Tags": tag,
        "Content-Type": "text/plain; charset=utf-8"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout) as r:
            r.read(1000)
    except urllib.error.HTTPError as e:
        raise OSError(f"it answered HTTP {e.code}") from None
    except Exception as e:                                       # noqa: BLE001
        raise OSError(f"no answer ({type(e).__name__})") from None


def place_mark(url: str, token: str) -> str:
    """What the client tells the router it holds, so the token is not sent every time."""
    return hashlib.sha256(f"{url}\n{token}".encode()).hexdigest()[:16]


class RouterWatch:
    def __init__(self, cfg: Callable[[], dict], link, folder: Callable[[], str],
                 clock: Callable[[], float] = time.time, alert: Callable = lambda *a, **k: None,
                 clear_alert: Callable = lambda *a: None, event: Callable = lambda *a: None,
                 notify: Callable[[str, str], bool] = lambda title, text: False,
                 post: Callable = post, mail: Callable = mailer.send):
        self.cfg, self.link, self.folder, self.clock = cfg, link, folder, clock
        self.alert, self.clear_alert, self.event = alert, clear_alert, event
        self.notify, self.post, self.mail = notify, post, mail
        self.lock = threading.RLock()
        self.state = self._read()
        self.last_look = 0.0
        self.no_answer_since = 0.0          # this run's own count
        self.next_try = 0.0

    # ------------------------------------------------------------------ kept
    # {ntfy: url, down_since, told: [ways], owed: down|back|"", back_ts, tries, mails: [ts],
    #  password_for, last: {ts, what, ways, error}}

    def _path(self) -> Path:
        return Path(self.folder()) / "router-watch.json"

    def _read(self) -> dict:
        try:
            d = json.loads(self._path().read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self) -> None:
        p = self._path()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + ".new")
            tmp.write_text(json.dumps(self.state), encoding="utf-8")
            os.replace(tmp, p)
        except OSError as e:
            self.event("client", f"router-watch.json not saved: {type(e).__name__}")

    # ------------------------------------------------------------------ settings

    def settings(self) -> dict:
        c = self.cfg().get("router_down")
        return {**config.DEFAULTS["router_down"], **(c if isinstance(c, dict) else {})}

    def on(self) -> bool:
        """Off on a slot: only the workstation tells, once."""
        return bool(self.settings()["enabled"]) and \
            not (self.cfg().get("lane") or {}).get("enabled")

    @staticmethod
    def _belongs(s: dict) -> str:
        return hashlib.sha256(f"{s['server'].lower()}\n{s['port']}\n{s['user']}".encode()).hexdigest()[:16]

    def password(self) -> tuple[str, str]:
        """(password, "") or ("", why there is none)."""
        s = self.settings()
        if secrets.store_in_use() != "keyring":
            return "", NO_STORE
        pw = secrets.get(PASSWORD) or ""
        if not pw:
            return "", "no password is set"
        if not s["server"]:
            return "", "the mail server is not set"
        with self.lock:
            kept = self.state.get("password_for")
            if not kept:                       # the first settings it is used with
                self.state["password_for"] = self._belongs(s)
                self._write()
            elif kept != self._belongs(s):
                return "", "the mail server or user changed: type the password again"
        return pw, ""

    def set_password(self, value: str) -> None:
        if value and secrets.store_in_use() != "keyring":
            raise ValueError(NO_STORE)
        secrets.set_secret(PASSWORD, value)
        with self.lock:
            self.state.pop("password_for", None)
            self._write()

    def mail_ready(self) -> str:
        """"" = ready, else why not."""
        if not self.settings()["mail"]:
            return "e-mail is off"
        return self.password()[1]

    # ------------------------------------------------------------------ from and to the router

    def beat(self) -> dict:
        """With every heartbeat: the router's page says whether anybody watches it."""
        url = self.state.get("ntfy") or ""
        tok = (secrets.get(TOKEN) or "") if url else ""
        return {"on": self.on(), "minutes": self.settings()["minutes"],
                "mail": self.on() and not self.mail_ready(),
                "have": place_mark(url, tok) if url and tok else ""}

    def take(self, place: Optional[dict]) -> None:
        """The router's answer: {url, token} = its ntfy, {same: true}, {} = it has none. An older
        router says nothing (None): what is here stays."""
        if not isinstance(place, dict) or place.get("same"):
            return
        url, token = str(place.get("url") or ""), str(place.get("token") or "")
        if place and not (_URL.fullmatch(url) and token.isascii() and token.isprintable()
                          and 0 < len(token) < 300):
            return
        with self.lock:
            if not url and not self.state.get("ntfy"):
                return
            secrets.set_secret(TOKEN, token)
            self.state["ntfy"] = url
            self._write()
        self.event("client", "alerts when the router is down: " + ("go to its ntfy" if url else
                                                                   "it has no ntfy any more"))

    # ------------------------------------------------------------------ the watch

    def tick(self) -> None:
        """After every look at the router (manager.net_loop, every 30 s)."""
        now, s = self.clock(), self.settings()
        up = self.link.snapshot().get("reachable")
        slept = bool(self.last_look) and not 0 <= now - self.last_look <= ASLEEP_S
        self.last_look = now
        if not self.on():
            self.no_answer_since = 0.0
            self.clear_alert("router_down")
            if self.state.get("down_since"):
                self._forget()
            return
        if up is None:
            return
        with self.lock:
            if up:
                self.no_answer_since = 0.0
                self.clear_alert("router_down")
                if self.state.get("down_since") and self.state.get("owed") != "back":
                    if self.state.get("told"):
                        self.state.update(owed="back", back_ts=now, tries=0)
                        self.next_try = 0.0
                        self._write()
                    else:
                        self._forget()                 # nobody was told: nothing to take back
            else:
                if self.state.get("owed") == "back":   # down again before "it is back" went out
                    self.state.update(owed="", tries=0)
                    self.state.pop("back_to", None)
                    self._write()
                if not self.no_answer_since or slept:
                    self.no_answer_since = now
                if not self.state.get("down_since"):
                    if now - self.no_answer_since < s["minutes"] * 60:
                        return
                    if self.link.poll().get("reachable"):          # asked once more
                        self.no_answer_since = 0.0
                        return
                    self.state.update(down_since=self.no_answer_since, told=[], owed="down", tries=0)
                    self.next_try = 0.0
                    self._write()
                    self.event("client", "the router does not answer")
                self.alert("router_down", "The Foundry router does not answer since "
                           + self._at(self.state["down_since"]), "bad")
            if self.state.get("owed") and now >= self.next_try:
                self._tell(now, s)

    def _forget(self) -> None:
        for k in ("down_since", "told", "owed", "back_ts", "back_to", "tries"):
            self.state.pop(k, None)
        self._write()

    @staticmethod
    def _at(ts: float) -> str:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))

    def _words(self) -> tuple[str, str]:
        since = self.state["down_since"]
        if self.state["owed"] == "back":
            return ("The Foundry router is back",
                    f"It did not answer from {self._at(since)} to {self._at(self.state['back_ts'])}.")
        return ("The Foundry router does not answer",
                f"No answer since {self._at(since)}, asked from the workstation every half minute. "
                "Chats and sprints that need it wait. Look at the machine it runs on.")

    def _tell(self, now: float, s: dict) -> None:
        title, body = self._words()
        back, told = self.state["owed"] == "back", list(self.state.get("told") or [])
        had = list(self.state.get("back_to") or []) if back else []      # who knows that it is back
        self.state["tries"] = int(self.state.get("tries") or 0) + 1
        took, errors = [], []
        # "it is back" goes where "it is down" went, and to the phone, whose ntfy may have been
        # down with the router. "It is down" goes to the first that takes it.
        for way in ("ntfy", "mail", "pc"):
            if back:
                if way in had or (way != "ntfy" and way not in told):
                    continue
            elif took or (way == "pc" and "pc" in told):
                continue
            err = self._send(way, title, body, now, s, "white_check_mark" if back else "rotating_light")
            if err:
                errors.append(f"{way}: {err}")
            else:
                took.append(way)
        self.state["last"] = {"ts": now, "what": self.state["owed"], "ways": took,
                              "error": "; ".join(errors)[:300]}
        if back:
            self.state["told"] = [w for w in told if w not in took]
            self.state["back_to"] = [*had, *took]
            if not self.state["told"] or (told == ["pc"] and took) \
                    or self.state["tries"] >= BACK_TRIES:
                self._forget()
                return
        else:
            self.state["told"] = sorted(set(told) | set(took))
            if set(took) & {"ntfy", "mail"} or not self._outside():
                self.state["owed"] = ""                # somebody has it, or nothing else is set up
        self.next_try = now + WAIT_S[min(self.state["tries"] - 1, len(WAIT_S) - 1)]
        self._write()

    def _outside(self) -> bool:
        return bool(self.state.get("ntfy")) or bool(self.settings()["mail"])

    def _send(self, way: str, title: str, body: str, now: float, s: dict, tag: str) -> str:
        """"" = it took it, else why not."""
        try:
            if way == "ntfy":
                url, tok = self.state.get("ntfy") or "", secrets.get(TOKEN) or ""
                if not url or not tok:
                    return "not set up"
                self.post(url, title, body, tok, tag)
            elif way == "mail":
                why = self.mail_ready()
                if why:
                    return why
                with self.lock:
                    sent = [t for t in self.state.get("mails") or [] if 0 <= now - t < 3600]
                    if len(sent) >= s["max_per_hour"]:
                        return "as many mails as allowed in an hour were sent"
                    self.state["mails"] = [*sent, now]
                self.mail(server=s["server"], port=s["port"], security=s["security"],
                          user=s["user"], password=self.password()[0], sender=s["sender"],
                          to=s["to"], subject=title, body=body)
            elif not self.notify(title, body):
                return "no notification can be shown here"
        except (OSError, mailer.MailError) as e:
            return str(e)[:200]
        except Exception as e:                                   # noqa: BLE001
            return type(e).__name__
        return ""

    # ------------------------------------------------------------------ the page

    def view(self) -> dict:
        url = self.state.get("ntfy") or ""
        return {"on": self.on(), "slot": bool((self.cfg().get("lane") or {}).get("enabled")),
                "ntfy": bool(url and secrets.get(TOKEN)), "mail": self.mail_ready(),
                "mail_offered": secrets.store_in_use() == "keyring", "no_store": NO_STORE,
                "password_set": bool(secrets.get(PASSWORD)),
                "down_since": self.state.get("down_since") or 0, "told": self.state.get("told") or [],
                "last": self.state.get("last") or {}}

    def test(self) -> list[dict]:
        """One made-up message to each way, whatever the router does."""
        now, s, out = self.clock(), self.settings(), []
        for way in ("ntfy", "mail", "pc"):
            if way == "mail" and not s["mail"]:
                continue
            err = self._send(way, "Test from the Foundry Client",
                             "This is how you hear that the Foundry router does not answer.",
                             now, s, "bell")
            out.append({"way": way, "ok": not err, "error": err})
        with self.lock:
            self._write()
        return out
