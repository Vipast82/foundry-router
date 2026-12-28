"""The places alerts go to (v0.181.407): ntfy, a JSON address, e-mail. alerts.py decides what goes
out and when; this file sends one message to one place, and writes the e-mail's own text.

  secrets   ntfy / JSON   the access token: provider-keys.env, named ${ALERT_TOKEN_<NAME>} in
                          config.yaml. It is there after a restart, so the phone works at once.
            e-mail        the password: the secret store, which is locked after a restart. Mail
                          waits until somebody unlocks it.
            Both belong to the address they were typed for: with another server, another user or
            another host they are not used until they are typed again.
  e-mail    leaves the home network. Its text is made here from the kind of the alert and a few
            checked facts, never from the alert's own title or text: those may hold a project's
            words, a path or an error.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import logging
import re
from email.header import Header
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from foundry_platform import mailer

log = logging.getLogger(__name__)

GROUP = "router-only"            # git_servers.ROUTER_GROUP: no client key can read it
TITLE = "Foundry"
# what an e-mail says about a kind of alert. "": the class's words
MAIL_WORDS = {
    "product_decision": ("A decision waits for you", "Open the page and answer it."),
    "user_action": ("Something needs you", "Open the page: it says what to do."),
    "image_ask": ("A picture is asked for", "Open the page and answer it."),
    "stack_down": ("The coordinator does not answer", "Is the workstation on? Nothing is built until "
                   "it is back."),
    "self_repair_exhausted": ("A repair did not help", "Open the page: it says where."),
    "prep_failed": ("A change did not land", "Open the page: it says which."),
    "pause_forgotten": ("Something has been paused for long", "Open the page and let it go on, or leave "
                        "it."),
    "watch": ("The coordinator could not fix something by itself", "Open the page: it says what."),
    "training": ("The training data needs a look", "Open the page: it says why."),
    "usage": ("A subscription's usage needs a look", "Open the page, Alerts & digest."),
    "money": ("Calls paid per use", "Open the page, Alerts & digest."),
    "router": ("The router has a problem of its own", "Open the page: it says which."),
    "storage": ("A disk needs a look", "Open the page, Logs -> Storage."),
    "goal": ("A goal is reached", "Open the page: Automation, Chat, Owner."),
    "digest": ("The daily digest is ready", "It is on the page."),
    "test": ("Test message", "If you can read this, alerts by e-mail work."),
}
MAIL_DONE = {"stack_down": "The coordinator answers again", "usage": "A usage alarm is over"}
# a fact is a number, or one of the router's own names: letters, digits, spaces and - _ . only
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}$")
_KEYISH = re.compile(r"(?i)^(?:sk|tk|ghp|gho|glpat|xox[a-z]|fk)[-_]|[A-Za-z0-9]{20,}")
FACTS = ("provider", "connection", "reason", "percent", "limit_percent", "dollars", "limit_dollars",
         "period", "count")
REASONS = {"cache": "Conversations are read again on every call instead of coming from the cache.",
           "daily": "Too much of the week was used within a day.",
           "runout": "At this pace the week is used up too early.",
           "watch": "Usage went up too fast right after it was let go on."}
PERIODS = {"day": "today", "24h": "in the last 24 hours", "week": "in the last 7 days"}


class WebhookError(Exception):
    def __init__(self, msg: str, permanent: bool = False, waits: bool = False):
        super().__init__(msg)
        self.permanent = permanent
        self.waits = waits               # not tried at all: something has to be done here first


def host_of(url: str) -> str:
    try:
        return urlsplit(url).netloc.rsplit("@", 1)[-1] or "?"
    except ValueError:
        return "?"


def origin(url: str) -> str:
    """Whom a token is sent to."""
    try:
        u = urlsplit(url)
        return f"{u.scheme.lower()}://{(u.hostname or '').lower()}:{u.port or ''}"
    except ValueError:
        return "?"


def shown(way) -> str:
    """The place, as the page and the log name it: never the topic."""
    return f"{way.server}:{way.port}" if way.mail else host_of(way.webhook_url)


def token_name(name: str) -> str:
    return "ALERT_TOKEN_" + name.upper().replace("-", "_")


def password_name(name: str) -> str:
    return "ALERT_PASSWORD_" + name.upper().replace("-", "_")


def belongs_to(way) -> str:
    """What the secret was typed for, as a hash."""
    who = f"{way.server.lower()}|{way.port}|{way.security}|{way.user}" if way.mail \
        else origin(way.webhook_url)
    return hashlib.sha256(who.encode("utf-8", "replace")).hexdigest()[:32]


OTHER_ADDRESS = "its token was typed for another address: type it again on Alerts & digest"


def password_of(svc, way) -> tuple:
    """(the password, why there is none): only for the server and user it was typed for."""
    st = svc.secret_store
    if st.state() == "locked":
        return "", ("the secret store is locked since the last start: unlock it on Access → Secrets, "
                    "e-mail waits until then")
    if svc.alerts._get(f"secret_for:{way.name}") != belongs_to(way):
        return "", "the mail server's password is not set: type it on Alerts & digest"
    try:
        got = st.bundle([GROUP], [password_name(way.name)])
    except Exception as e:                                       # noqa: BLE001
        log.warning("the password of %s was not read: %s", way.name, type(e).__name__)
        got = []
    return (got[0]["value"], "") if got else (
        "", "the mail server's password is not set: type it on Alerts & digest")


# ------------------------------------------------------------------------------ the e-mail's text

def clean_facts(facts: Optional[dict]) -> dict:
    """Only the known facts, and of those only numbers and plain names."""
    out: dict[str, Any] = {}
    for k in FACTS:
        v = (facts or {}).get(k)
        if isinstance(v, bool) or v is None:
            continue
        if isinstance(v, (int, float)):
            if abs(v) < 1e12:
                out[k] = v
        elif isinstance(v, str) and _NAME.fullmatch(v) and not _KEYISH.search(v) \
                and not re.search(r"\d+\.\d+\.\d+", v):          # an address, a version: no name
            out[k] = v
    return out


def _money(v) -> str:
    return f"${float(v):,.2f}"


def mail_text(cls: str, facts: Optional[dict], ts: float, page_url: str, *, over: bool = False,
              stopped: bool = False, repeat: int = 0,
              localtime: Callable[[float], _dt.datetime] = _dt.datetime.fromtimestamp) -> tuple:
    """(subject, text) of one alert."""
    f = clean_facts(facts)
    head, what = MAIL_WORDS.get(cls) or ("Something needs a look", "Open the page.")
    who = " ".join(str(f[k]) for k in ("provider",) if k in f)
    if over:
        head, what = MAIL_DONE.get(cls, "It is over"), ""
    elif stopped:
        head = f"{who or 'A subscription'} is stopped"
        what = ("Nothing that runs by itself gets it until you let it go on. Your own chats go on. "
                "Open the page, Alerts & digest, write down the cause and run the check there.")
    elif who:
        head = f"{who}: {head[0].lower()}{head[1:]}"
    lines = [head + "."]
    if f.get("reason") in REASONS and not over:
        lines.append(REASONS[f["reason"]])
    if "connection" in f:
        lines.append(f"Connection: {f['connection']}")
    if "percent" in f:
        lines.append(f"Used: {f['percent']:g}%" + (f" (limit {f['limit_percent']:g}%)"
                                                    if "limit_percent" in f else ""))
    if "dollars" in f:
        lines.append(f"Paid {PERIODS.get(f.get('period'), 'so far')}: {_money(f['dollars'])}"
                     + (f" of {_money(f['limit_dollars'])}" if "limit_dollars" in f else ""))
    if "count" in f:
        lines.append(f"How many: {f['count']:g}")
    lines.append(f"Time: {localtime(ts):%Y-%m-%d %H:%M} (router time)")
    if repeat:
        lines.append(f"Nobody has read it on the page yet: this is reminder {repeat}.")
    if what:
        lines += ["", what]
    lines += ["", "Details are on the page only."] + ([page_url] if page_url else [])
    return f"{TITLE}: {head}", "\n".join(lines)


def many_text(n: int, critical: int, page_url: str, quiet: bool = False) -> tuple:
    """What was over the limit, or waited for the end of the quiet hours, as one mail."""
    head = f"{n} {'' if quiet else 'more '}alert{'s' if n != 1 else ''}, see the page"
    return f"{TITLE}: {head}", "\n".join(
        [head + "."] + ([f"{critical} of them critical."] if critical else [])
        + ["", "They came during your quiet hours." if quiet else
           "More came within an hour than your limit for e-mail lets through."]
        + ([page_url] if page_url else []))


# ------------------------------------------------------------------------------ one message

def _default_post(url: str, body: bytes, headers: dict, timeout: float, method: str = "POST") -> int:
    import httpx
    return httpx.request(method, url, content=body, headers=headers, timeout=timeout).status_code


def scrub(text: str, way) -> str:
    text = str(text or "")
    for s in (way.webhook_url, way.webhook_token):
        if s:
            text = text.replace(s, "<webhook>")
    # an exception text may carry the URL in another spelling (no query, etc.)
    return re.sub(r"https?://\S+", "<url>", text)[:300]


def header_text(text: str) -> str:
    """Text for a header, which carries ASCII only: other letters in the form of RFC 2047, which ntfy
    reads back."""
    if text.isascii() and text.isprintable():
        return text
    text = text.encode("utf-8", "replace").decode("utf-8")       # (half an emoji)
    return Header(text, "utf-8").encode().replace("\n", "")


def send_hook(way, post: Callable, title: str, body: str, cls: str, severity: str, ts: float,
              page_url: str = "", more: Optional[dict] = None) -> None:
    """`more`: further headers for ntfy (its buttons, and the id the message can be taken back by)."""
    url = way.webhook_url
    if not url:
        raise WebhookError("no address is set", permanent=True)
    headers: dict[str, str] = {}
    if way.webhook_token:
        headers["Authorization"] = f"Bearer {way.webhook_token}"
    if way.kind == "ntfy":
        headers["Title"] = header_text(" ".join(title.split())[:200])
        headers["Priority"] = {"critical": "urgent", "high": "high",
                               "info": "default"}.get(severity, "default")
        headers["Tags"] = {"stack_down": "rotating_light", "digest": "newspaper"}.get(cls, "bell")
        headers["Content-Type"] = "text/plain; charset=utf-8"
        if page_url and page_url.isascii():
            headers["Click"] = page_url
        headers.update(more or {})
        # (ntfy takes 4,096 bytes as a text; what is longer it would take for a file)
        data = (body or title).encode("utf-8")
        if len(data) > 4000:
            data = data[:3990].decode("utf-8", "ignore").encode("utf-8") + b"\n..."
    else:
        headers["Content-Type"] = "application/json"
        data = json.dumps({"title": title, "text": body, "class": cls, "severity": severity,
                           "ts": ts, "source": "foundry-router",
                           **({"link": page_url} if page_url else {})}).encode("utf-8")
    try:
        status = int(post(url, data, headers, 15.0))
    except Exception as e:                                       # noqa: BLE001
        raise WebhookError(f"{type(e).__name__}: {scrub(str(e), way)}") from None
    if 300 <= status < 400:
        raise WebhookError(f"HTTP {status}: it points to another address; set that one", permanent=True)
    if status >= 400:
        why = {401: "the token is not accepted", 403: "the token may not write there",
               404: "there is nothing at that address"}.get(status, "")
        raise WebhookError(f"HTTP {status}" + (f" ({why})" if why else ""),
                           permanent=400 <= status < 500 and status not in (408, 429))


def send_mail(way, send: Callable, password: str, subject: str, body: str) -> None:
    try:
        send(server=way.server, port=way.port, security=way.security, user=way.user,
             password=password, sender=way.sender, to=way.to, subject=subject, body=body)
    except mailer.MailError as e:
        raise WebhookError(str(e), permanent=e.final) from None
