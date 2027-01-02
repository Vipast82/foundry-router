"""Alerts that reach Victor without a watcher, and the daily digest.

Self-driving plan, parts 4 and 5 (reports/SELF_DRIVING_PLAN.md):

  coordinator down   The router is always on and receives the coordinator's
                     heartbeat. When the freshest one is older than
                     alerts.coordinator_down_minutes, ONE "coordinator down"
                     alert is raised (and one "recovered" alert when a
                     heartbeat arrives again). The state lives in the database,
                     so a router restart neither repeats nor loses it.
  alert policy       Every control-center alert stays on the page (bell,
                     browser notification). Only the classes of config.ALERT_CLASSES
                     may leave it, each switchable per place. Everything else waits
                     for the digest.
  places             Phone (ntfy), JSON address, e-mail: alert_ways.py, any number of
                     them (`alerts.ways`). One outbox row per alert and place, with
                     backoff retries; an address or token never reaches a log line or
                     an error message. With no place the row says "nowhere": the page
                     tells that nothing left it.
  until it is read   A critical alert that nobody has read on the page goes out again
                     (`repeat_minutes`, `repeat_times`). One that was read is not sent
                     any more. A place that is added later gets the unread ones too.
  quiet hours        What is not critical waits, and comes as one message afterwards.
  e-mail             Has its own text and a limit an hour; what is over it comes as one
                     mail that says how many.
  daily digest       At alerts.digest_hour (router local time) a digest of the
                     last 24 h of coordinator facts the router holds: task
                     transitions and completions, self-heal actions with their
                     reasons, parked tasks, decisions by class, notices avoided
                     (automation decisions resolved without Victor), time per
                     state and tokens per sprint. Shown in the control center
                     (last 7) and sent to the places that take it. Also on demand.

Decision class (wt-sd-decisions) is read defensively: decision["class"], then
decision["alert_class"], then decision["decision_class"] when it holds one of
product / user_action / automation; an older coordinator without classes falls
back to the decision kind.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import logging
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import quote

from foundry_platform import mailer

from . import alert_buttons as B, alert_ways as W
from .alert_ways import WebhookError
from .config import ALERT_CLASSES, AlertsConfig, AlertWay

log = logging.getLogger(__name__)

SCHEMA = [
    "CREATE TABLE IF NOT EXISTS al_state (key TEXT PRIMARY KEY, value TEXT)",
    """CREATE TABLE IF NOT EXISTS al_outbox (
      id INTEGER PRIMARY KEY AUTOINCREMENT, dedupe TEXT UNIQUE, ts REAL, cls TEXT,
      title TEXT, body TEXT, severity TEXT, status TEXT, attempts INTEGER DEFAULT 0,
      next_ts REAL, last_error TEXT, sent_ts REAL)""",
    "CREATE INDEX IF NOT EXISTS idx_al_outbox_status ON al_outbox(status, next_ts)",
    """CREATE TABLE IF NOT EXISTS al_digests (
      id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, period_from REAL, period_to REAL,
      trigger TEXT, actor TEXT, data TEXT, text TEXT, sent TEXT)""",
]

# v0.181.407: the place, the alert it is about, its how-many-eth message, the facts an e-mail may
# name, "stopped" or "over", and whether it waited for the end of the quiet hours
OUTBOX_COLUMNS = {"way": "TEXT DEFAULT ''", "alert_id": "TEXT DEFAULT ''", "nth": "INTEGER DEFAULT 1",
                  "facts": "TEXT", "how": "TEXT DEFAULT ''", "held": "INTEGER DEFAULT 0",
                  # v0.181.413: 1.. = on the phone with buttons (and how often taking it off was tried)
                  "shown": "INTEGER DEFAULT 0"}

CLASS_LABELS = {
    "product_decision": "Product decision",
    "user_action": "Needs you to act",
    "image_ask": "2D / image ask",
    "stack_down": "Stack down / recovered",
    "self_repair_exhausted": "Self-repair exhausted",
    "prep_failed": "Repo change did not land",
    "pause_forgotten": "Forgotten pause or hold",
    "watch": "Coordinator watch: something it could not fix itself",
    "training": "Training data: archive, dataset build, capture, retention kept",
    "usage": "Subscription usage: history read again, the week used up too fast",
    "money": "Calls paid per use: the first of a day, and shares of the limit",
    "router": "The router itself: its updates and where its releases come from",
    "storage": "Disks: one is nearly full or will be soon, something is over its limit, or the history file is not being filled",
    "goal": "A goal of yours is reached (Automation, Chat, Owner)",
}
MAX_ATTEMPTS = 6
RETRY_BASE_S = 30
DIGESTS_KEPT = 30
DIGEST_RETRY_S = 600
RETRY_MAX_S = 900
STALE_S = 86400                 # what could not be sent for so long is not sent any more
STALE_CRITICAL_S = 7 * 86400
HOUR_S = 3600
# whose page is Alerts & digest: a link opens it; every other one opens the start page
HERE = frozenset({"usage", "money", "router", "digest", "test"})
PARK_STATES = ("BLOCKED", "PARKED")
# decision kinds an older coordinator (no class field) opens for tooling, budget
# and infrastructure problems: digest only (decision_policy.PARK_KINDS)
AUTOMATION_KINDS = frozenset({"recovery_escalation", "no_progress", "review_access",
                              "lead_escalation", "obligation_conflict"})
HUMAN_AUTHORITIES = frozenset({"operator", "human", "victor", "owner"})


def _j(v) -> str:
    return json.dumps(v, separators=(",", ":"), sort_keys=True, default=str)


def _uj(v, default=None):
    try:
        return json.loads(v) if isinstance(v, str) else (v if v is not None else default)
    except (TypeError, ValueError):
        return default


def decision_class(d: dict) -> str:
    """product | user_action | automation for one decision (see module doc)."""
    for k in ("class", "alert_class", "decision_class"):
        v = d.get(k)
        if isinstance(v, str) and v in ("product", "user_action", "automation"):
            return v
    kind = str(d.get("kind") or "")
    blob = " ".join(str(x) for x in (d.get("evidence") or []) if isinstance(x, str))
    if kind in AUTOMATION_KINDS:
        return "automation"
    if kind == "implementer_blocked":
        return "user_action" if "user_action" in blob else "automation"
    if "user_action" in blob:
        return "user_action"
    return "product"


def is_image_ask(d: dict) -> bool:
    """The 2D-asset decision (foundry_coordinator/services.images_hold)."""
    opts = " ".join(str(x) for x in (d.get("options") or []))
    q = str(d.get("question") or "")
    return ("2D asset" in opts or "2D image" in q or bool(d.get("image_ask"))
            or str(d.get("kind") or "") in ("image_ask", "images"))


def _resolved_by_automation(d: dict) -> bool:
    auth = str(d.get("authority") or "").lower()
    actor = str(d.get("actor") or "").lower()
    return bool(auth) and auth not in HUMAN_AUTHORITIES and actor not in HUMAN_AUTHORITIES


def in_quiet_hours(t: _dt.datetime, start: str, end: str) -> bool:
    """By the clock on the wall, so a night with a clock change is right by itself."""
    now = f"{t:%H:%M}"
    return start <= now < end if start <= end else (now >= start or now < end)


class AlertService:
    def __init__(self, cc, cfg_fn: Callable[[], AlertsConfig],
                 clock: Callable[[], float] = time.time,
                 post: Callable[[str, bytes, dict, float], int] = W._default_post,
                 localtime: Callable[[float], _dt.datetime] = None,
                 mail: Callable = mailer.send, password: Callable = None):
        """`password(way)` -> (the mail server's password, why there is none)."""
        self.cc = cc
        self.db = cc.db
        self.cfg_fn = cfg_fn
        self.clock = clock
        self.post = post
        self.mail = mail
        self.password = password or (lambda way: ("", ""))
        self.localtime = localtime or (lambda ts: _dt.datetime.fromtimestamp(ts))
        self.started = clock()
        self._digest_retry = 0.0
        # _lock: what is due. _sending: one sender at a time, so a row is never sent twice. It
        # is never held while _lock is asked for: a server that hangs holds up no check
        self._lock = threading.RLock()
        self._sending = threading.Lock()
        self._went: set = set()          # sent, not yet written down
        for sql in (*SCHEMA, *B.SCHEMA):
            self.db.execute(sql)
        have = {r["name"] for r in self.db.query("PRAGMA table_info(al_outbox)")}
        for c, kind in OUTBOX_COLUMNS.items():
            if c not in have:
                self.db.execute(f"ALTER TABLE al_outbox ADD COLUMN {c} {kind}")

    # ------------------------------------------------------------------ state

    def _get(self, key: str, default=None):
        r = self.db.query_one("SELECT value FROM al_state WHERE key=?", (key,))
        return _uj(r["value"], default) if r else default

    def _put(self, key: str, value) -> None:
        self.db.execute("INSERT INTO al_state (key, value) VALUES (?,?) ON CONFLICT(key) DO "
                        "UPDATE SET value=excluded.value", (key, _j(value)))

    def cfg(self) -> AlertsConfig:
        c = self.cfg_fn()
        return c if isinstance(c, AlertsConfig) else AlertsConfig()

    # ------------------------------------------------------------------ tick

    def tick(self, send: bool = True) -> dict:
        """One pass (the router's watchdog loop, every 15 s): stack-down check, policy over new
        alerts, reminders, the digest when it is due, and the outbox. send=False leaves the
        outbox to send_soon()."""
        with self._lock:
            out: dict[str, Any] = {}
            cfg = self.cfg()
            if not cfg.enabled:
                return {"enabled": False}
            out["coordinator"] = self.check_coordinator(cfg)
            out["queued"] = self.scan_alerts(cfg)
            out["again"] = self.remind(cfg)
            out["digest"] = self.digest_if_due(cfg)
        if send:
            out["delivered"] = self.deliver(cfg)
        return out

    def send_soon(self) -> bool:
        """Send what is due in a thread of its own, unless one is at it."""
        if not self.cfg().enabled or self._sending.locked():
            return False

        def go():
            try:
                self.deliver(self.cfg())
            except Exception:                                    # noqa: BLE001
                log.exception("the alerts were not sent")
        threading.Thread(target=go, name="alerts-send", daemon=True).start()
        return True

    # ------------------------------------------------------------------ coordinator down

    def coordinator_age(self) -> Optional[float]:
        """Seconds since an admin's coordinator last heart-beat (a user's coordinator, marked
        user_key by v0.181.322, never keeps the admin's watchdog quiet)."""
        r = self.db.query_one("SELECT MAX(last_seen) AS t FROM cc_sources WHERE kind='coordinator' "
                              "AND COALESCE(CASE WHEN json_valid(detail) THEN "
                              "json_extract(detail, '$.user_key') END, 0) != 1")
        t = (r or {}).get("t")
        return None if t is None else self.clock() - float(t)

    def check_coordinator(self, cfg: AlertsConfig) -> str:
        """'unknown' (never seen) | 'up' | 'down' | 'went_down' | 'recovered'."""
        age = self.coordinator_age()
        if age is None:
            return "unknown"
        limit = cfg.coordinator_down_minutes * 60
        state = self._get("coordinator_down") or {}
        now = self.clock()
        if age > limit:
            if state.get("down"):
                return "down"
            if now - self.started < limit:
                # the router itself just started: the coordinator gets the full
                # window to heart-beat before a down alert (no false alarm after
                # a router restart)
                return "up"
            since = now - age
            self._put("coordinator_down", {"down": True, "since": since, "alert_ts": now})
            self.cc.raise_alert(
                "coordinator_down", "stack_down", "critical",
                f"Coordinator down: no heartbeat for {int(age // 60)} min",
                "The router has had no coordinator heartbeat since "
                f"{self.localtime(since):%Y-%m-%d %H:%M} (router time). The workstation may be "
                "off, asleep or rebooted without the Foundry Client starting, or the coordinator "
                "crashed. Nothing moves until it is back.", {})
            return "went_down"
        if state.get("down"):
            self._put("coordinator_down", {"down": False, "since": state.get("since"),
                                           "recovered_ts": now})
            mins = int((now - age - float(state.get("since") or now)) // 60)
            self.cc._resolve("coordinator_down", "coordinator heartbeat received again")
            self.cc.raise_alert(
                f"coordinator_recovered:{int(now)}", "stack_recovered", "info",
                f"Coordinator back after about {max(mins, 1)} min",
                "Heartbeats arrive again; the self-repair sweep picks up from here.", {})
            return "recovered"
        return "up"

    # ------------------------------------------------------------------ policy

    def classify(self, a: dict) -> str:
        """The push class of one control-center alert ('' = digest only)."""
        kind = str(a.get("kind") or "")
        if kind in ("stack_down", "stack_recovered"):
            return "stack_down"
        if kind in ("self_repair_exhausted", "prep_failed", "pause_forgotten", "watch"):
            return kind
        if kind in ("usage", "usage_over", "connection"):     # usage_guard.py, connections.py
            return "usage"
        if kind == "money":                        # spend_alerts.py
            return "money"
        if kind in ("router_update", "release_copy", "release_source"):
            return "router"
        if kind in ("storage", "history", "backup"):   # v0.181.411: disks.py, history.py; v0.181.434: nightly.py
            return "storage"
        if kind == "goal":                         # v0.181.413: owner_goals.py
            return "goal"
        if kind == "training":                     # v0.181.297: training_alerts.py
            return "training"
        if kind == "approval":
            return "product_decision"
        if kind == "question":
            return "product_decision"
        if kind in ("permission", "secrets_locked"):
            return "user_action"
        if kind == "git_server":                   # v0.181.332: a LAN git server's backup, disk
            return "user_action"
        tdata = {}
        if a.get("project_id") and a.get("task_id"):
            r = self.db.query_one("SELECT data FROM cc_tasks WHERE project_id=? AND task_id=?",
                                  (a["project_id"], a["task_id"]))
            tdata = _uj((r or {}).get("data"), {}) or {}
        if kind == "decision":
            did = str(a.get("dedupe_key") or "").split(":", 3)[-1]
            d = next((x for x in (tdata.get("decisions") or [])
                      if isinstance(x, dict) and x.get("decision_id") == did), None)
            if d is None:
                return "product_decision"          # unknown: never silence a real question
            if is_image_ask(d):
                return "image_ask"
            cls = decision_class(d)
            return {"product": "product_decision", "user_action": "user_action"}.get(cls, "")
        if kind == "blocker":
            bk = str(tdata.get("blocker_kind") or tdata.get("blocker_class") or "")
            return "user_action" if bk == "user_action" else ""
        return ""

    @staticmethod
    def _takes(way: AlertWay, cls: str, severity: str) -> bool:
        return way.enabled and way.ready() and way.class_on(cls) \
            and (severity == "critical" or not way.only_critical())

    @staticmethod
    def places(cfg: AlertsConfig) -> list:
        """Where something can go at all."""
        return [w for w in cfg.ways if w.enabled and w.ready()]

    def scan_alerts(self, cfg: AlertsConfig) -> int:
        """Queue a message for each NEW alert (seq after the cursor) and place that takes its
        class. The first pass only sets the cursor (no flood of history)."""
        cur = self._get("alerts_cursor")
        top = int((self.db.query_one("SELECT MAX(seq) AS m FROM cc_alerts") or {}).get("m") or 0)
        if cur is None:
            self._put("alerts_cursor", top)
            return 0
        n, places = 0, self.places(cfg)
        rows = self.db.query("SELECT * FROM cc_alerts WHERE seq > ? AND status='new' ORDER BY seq",
                             (int(cur),))
        for a in rows:
            cls = self.classify(a)
            if not cls:
                continue
            takers = [w for w in places if self._takes(w, cls, a.get("severity") or "high")]
            for way in takers:
                n += self._queue_alert(a, cls, way.name, 1)
            if not takers and (not places or a.get("severity") == "critical"):
                self._queue_alert(a, cls, "", 1)     # (remind() hands it to a place added later)
        if rows or top > int(cur):
            self._put("alerts_cursor", max(top, int(cur)))
        return n

    def _queue_alert(self, a: dict, cls: str, way: str, nth: int) -> int:
        title = a["title"] or a["kind"]
        body = (a.get("detail") or "").strip()
        ref = " · ".join(x for x in (a.get("project_id"), a.get("task_id")) if x)
        if ref and ref not in title:
            body = f"{ref}\n{body}".strip()
        how = "stopped" if str(a.get("dedupe_key") or "").startswith("usage_stop:") else \
            "over" if a["kind"] in ("usage_over", "stack_recovered") else ""
        return int(self._enqueue(
            f"alert:{a['alert_id']}:{int(float(a['updated_ts'] or 0))}:{way}:{nth}", cls, title, body,
            a.get("severity") or "high", way=way, alert_id=a["alert_id"], nth=nth, how=how,
            facts=a.get("facts") or ""))

    def remind(self, cfg: AlertsConfig) -> int:
        """Critical alerts nobody has read: again to every place that takes them, and for the
        first time to one that was added since. Only what was sent counts as a reminder: what a
        place refused is tried again. What was read is taken out of the outbox."""
        now, wait = self.clock(), cfg.repeat_minutes * 60
        rows = self.db.query(
            "SELECT id, alert_id, cls, way, nth, status, ts, next_ts, sent_ts, dedupe FROM al_outbox WHERE "
            "COALESCE(alert_id,'') != '' AND severity='critical' AND ts >= ? ORDER BY id",
            (now - STALE_CRITICAL_S,))
        by: dict[str, list] = {}
        for r in rows:
            by.setdefault(r["alert_id"], []).append(r)
        n, places = 0, self.places(cfg)
        for aid, sent in by.items():
            a = self.cc.alert(aid)
            if not a or a["status"] != "new":
                self.db.execute("UPDATE al_outbox SET status='read', last_error=NULL WHERE alert_id=? "
                                "AND status='pending'", (aid,))
                continue
            # (one that was over and came back has another time: its messages count anew)
            same = f"alert:{aid}:{int(float(a['updated_ts'] or 0))}:"
            sent = [r for r in sent if r["dedupe"].startswith(same)]
            if not sent:
                continue
            cls = sent[-1]["cls"]
            for way in places:
                if not self._takes(way, cls, "critical"):
                    continue
                mine = [r for r in sent if r["way"] == way.name]
                last = mine[-1] if mine else None
                if last is None:
                    n += self._queue_alert(a, cls, way.name, 1)
                elif last["status"] in ("failed", "skipped"):
                    if now - max(float(last["ts"]), float(last["next_ts"] or 0)) >= wait:
                        self.db.execute("UPDATE al_outbox SET status='pending', next_ts=? WHERE id=?",
                                        (now, last["id"]))
                elif last["status"] == "sent" and int(last["nth"] or 1) <= cfg.repeat_times \
                        and now - float(last["sent_ts"] or last["ts"]) >= wait:
                    n += self._queue_alert(a, cls, way.name, int(last["nth"] or 1) + 1)
        return n

    # ------------------------------------------------------------------ outbox

    def _enqueue(self, dedupe: str, cls: str, title: str, body: str, severity: str, *, way: str,
                 alert_id: str = "", nth: int = 1, how: str = "", facts: str = "") -> bool:
        now = self.clock()
        return bool(self.db.execute_count(
            "INSERT OR IGNORE INTO al_outbox (dedupe, ts, cls, title, body, severity, status, "
            "attempts, next_ts, way, alert_id, nth, how, facts) "
            "VALUES (?,?,?,?,?,?,?,0,?,?,?,?,?,?)",
            (dedupe, now, cls, title[:250], body[:3000], severity, "pending" if way else "nowhere",
             now, way, alert_id, nth, how, facts)))

    def link(self, cfg: AlertsConfig, cls: str) -> str:
        if not cfg.page_url:
            return ""
        to = "Storage" if cls == "storage" else "Alerts & digest" if cls in HERE else ""
        return cfg.page_url + ("#" + quote(to) if to and "#" not in cfg.page_url else "")

    def _hour(self, way: AlertWay) -> list:
        """When the e-mails of the last hour went out."""
        now = self.clock()
        return [t for t in self._get(f"mails:{way.name}") or [] if now - HOUR_S < t <= now]

    def _send(self, cfg: AlertsConfig, way: AlertWay, title: str, body: str, cls: str,
              severity: str, *, mail: tuple = (), more: Optional[dict] = None) -> None:
        """One message to one place. `mail` = (subject, text): what an e-mail says instead."""
        if not way.mail:
            if not self.token_fits(way):
                raise WebhookError(W.OTHER_ADDRESS, permanent=True)
            return W.send_hook(way, self.post, title, body, cls, severity, self.clock(),
                               self.link(cfg, cls), more)
        password, why = self.password(way) if way.user else ("", "")
        if way.user and not password:
            raise WebhookError(why or "the password is not set", waits=True)
        # counted before it goes: when that cannot be written, nothing goes out
        before = self._hour(way)
        self._put(f"mails:{way.name}", [*before, self.clock()])
        try:
            W.send_mail(way, self.mail, password, *mail)
        except WebhookError:
            self._put(f"mails:{way.name}", before)
            raise

    def token_fits(self, way: AlertWay) -> bool:
        """A token goes only to the address it was typed for. (One from before that was written
        down belongs to the address it is first used with.)"""
        if way.mail or not way.webhook_token:
            return True
        key, where = f"secret_for:{way.name}", W.belongs_to(way)
        kept = self._get(key)
        if not kept:
            self._put(key, where)
        return not kept or kept == where

    def _mail_of(self, cfg: AlertsConfig, r: dict) -> tuple:
        return W.mail_text(r["cls"], _uj(r.get("facts"), {}) or {}, float(r["ts"]),
                           self.link(cfg, r["cls"]), over=r.get("how") == "over",
                           stopped=r.get("how") == "stopped", repeat=int(r.get("nth") or 1) - 1,
                           localtime=self.localtime)

    def deliver(self, cfg: AlertsConfig) -> int:
        """Send what is due, place by place; failed sends retry with backoff (30 s, 1, 2, 4, 8,
        then every 15 min, for a day; a critical one for a week), a 4xx other than 408/429 is
        final. Returns how many alerts were sent."""
        with self._sending:
            return self._deliver(cfg)

    def _deliver(self, cfg: AlertsConfig) -> int:
        now, sent, places = self.clock(), 0, self.places(cfg)
        if places:                       # (from before there were several places)
            self.db.execute("UPDATE al_outbox SET way=? WHERE status='pending' AND "
                            "COALESCE(way,'')=''", (places[0].name,))
        self.db.execute(
            "UPDATE al_outbox SET status='skipped', last_error='this place is off or gone' WHERE "
            f"status='pending' AND way NOT IN ({','.join('?' * len(places)) or 'NULL'})"
            if places else "UPDATE al_outbox SET status='skipped', last_error='no place is set' "
            "WHERE status='pending'", tuple(w.name for w in places))
        self.db.execute("UPDATE al_outbox SET status='failed', last_error=COALESCE(last_error, "
                        "'it could not be sent for a day') WHERE status='pending' AND ts < "
                        "CASE severity WHEN 'critical' THEN ? ELSE ? END",
                        (now - STALE_CRITICAL_S, now - STALE_S))
        waits = {w.name for w in places if w.mail}
        for r in self.db.query("SELECT key FROM al_state WHERE key LIKE 'mail_waits:%' AND "
                               "COALESCE(value, 'null') != 'null'"):
            if r["key"].partition(":")[2] not in waits:          # that place is off or gone
                self._tell_waits(r["key"].partition(":")[2], "")
        quiet = cfg.quiet and in_quiet_hours(self.localtime(now), cfg.quiet_from, cfg.quiet_to)
        for way in places:
            try:
                sent += self._deliver_to(cfg, way, quiet)
            except Exception:                                    # noqa: BLE001
                log.exception("the outbox of %s failed", way.name)     # the others go on
        try:
            B.withdraw(self, places)
        except Exception:                                        # noqa: BLE001
            log.exception("answered questions were not taken off the phone")
        self.db.execute_count("DELETE FROM al_outbox WHERE ts < ? AND status != 'pending'",
                              (now - 30 * 86400,))
        return sent

    def _deliver_to(self, cfg: AlertsConfig, way: AlertWay, quiet: bool) -> int:
        now = self.clock()
        due = self.db.query("SELECT * FROM al_outbox WHERE status='pending' AND way=? AND "
                            "next_ts <= ? ORDER BY severity != 'critical', id LIMIT 200",
                            (way.name, now))
        went = [r["id"] for r in due if r["id"] in self._went]
        if went:                         # sent, but that could not be written down then
            self._sent(went, now)
            due = [r for r in due if r["id"] not in went]
        if quiet:
            wait = [r["id"] for r in due if r["severity"] != "critical" and not r["held"]]
            for i in wait:
                self.db.execute("UPDATE al_outbox SET held=1 WHERE id=?", (i,))
            due = [r for r in due if r["severity"] == "critical"]
        waited = [r for r in due if r["held"] and r["cls"] != "digest"]
        groups = [[r] for r in due if len(waited) < 2 or r not in waited]
        if len(waited) >= 2:
            groups.append(waited)
        if way.mail:
            groups = self._within_the_limit(way, groups)
        n = 0
        for g in groups[:20]:
            for r in g:                  # first, so that a full disk never sends one twice
                self.db.execute("UPDATE al_outbox SET next_ts=? WHERE id=?",
                                (now + self._pause(int(r["attempts"] or 0) + 1), r["id"]))
            try:
                self._send_group(cfg, way, g)
            except WebhookError as e:
                self._not_sent(way, g, e)
                if e.waits or not e.permanent:
                    break                # the place does not answer: the rest waits for the next look
                continue
            self._went.update(r["id"] for r in g)
            self._sent([r["id"] for r in g], now)
            n += len(g)
            self._tell_waits(way.name, "")
        return n

    @staticmethod
    def _pause(attempts: int) -> float:
        return min(RETRY_BASE_S * 2 ** min(attempts - 1, 10), RETRY_MAX_S)

    def _sent(self, ids: list, now: float) -> None:
        for i in ids:
            self.db.execute("UPDATE al_outbox SET attempts=attempts+1, status='sent', sent_ts=?, "
                            "last_error=NULL WHERE id=?", (now, i))
            self._went.discard(i)

    def _within_the_limit(self, way: AlertWay, groups: list) -> list:
        """At most `max_per_hour` e-mails: the last place of the hour is for one mail that says
        how many more there are. With one place left, a single critical alert goes first."""
        left = way.max_per_hour - len(self._hour(way))
        if left <= 0:
            return []
        if len(groups) <= left:
            return groups
        if left == 1 and sum(g[0]["severity"] == "critical" for g in groups) == 1:
            return groups[:1]
        return groups[:left - 1] + [[r for g in groups[left - 1:] for r in g]]

    def _send_group(self, cfg: AlertsConfig, way: AlertWay, g: list) -> None:
        r = g[0]
        if len(g) == 1:
            again = int(r["nth"] or 1) - 1
            title = (f"Still unread ({again}): " if again else "") + (r["title"] or "")
            if self._with_buttons(cfg, way, title, r):
                return None
            return self._send(cfg, way, title, r["body"], r["cls"], r["severity"],
                              mail=self._mail_of(cfg, r) if way.mail else ())
        critical = sum(x["severity"] == "critical" for x in g)
        worst = "critical" if critical else "high" if any(x["severity"] == "high" for x in g) else "info"
        # (their times: a night's messages say when each was)
        text = "\n".join(f"{self.localtime(float(x['ts'])):%H:%M} {x['title']}" for x in g[:30])
        self._send(cfg, way, f"{len(g)} alerts from the quiet hours", text
                   + (f"\n... and {len(g) - 30} more" if len(g) > 30 else ""), r["cls"], worst,
                   mail=W.many_text(len(g), critical, self.link(cfg, "test"),
                                    all(x["held"] for x in g)) if way.mail else ())

    def _with_buttons(self, cfg: AlertsConfig, way: AlertWay, title: str, r: dict) -> bool:
        """Sent with buttons (alert_buttons.py). False: it goes out without."""
        try:
            offer = B.offer(self, cfg, way, r)
        except Exception:                                        # noqa: BLE001 (the message matters more)
            log.exception("a message to %s goes out without buttons", way.name)
            offer = None
        if offer is None:
            return False
        try:
            self._send(cfg, way, title, offer.text, r["cls"], r["severity"],
                       more={"Actions": offer.actions, "X-Sequence-ID": r["alert_id"]})
        except WebhookError as e:
            if not e.permanent:          # it may have arrived all the same: its buttons stay good
                raise
            B.forget(self, offer.ids)
            return False
        try:
            self.db.execute("UPDATE al_outbox SET shown=1 WHERE id=?", (r["id"],))
        except Exception:                                        # noqa: BLE001
            # it is on the phone: that this was not written down must not send it again
            log.exception("a message of %s will not be taken off the phone by itself", way.name)
        return True

    def _not_sent(self, way: AlertWay, g: list, e: WebhookError) -> None:
        now = self.clock()
        if e.waits:                      # nothing was tried
            for r in g:
                self.db.execute("UPDATE al_outbox SET last_error=?, next_ts=? WHERE id=?",
                                (str(e)[:300], now, r["id"]))
            return self._tell_waits(way.name, str(e))
        for r in g:
            attempts = int(r["attempts"] or 0) + 1
            self.db.execute("UPDATE al_outbox SET attempts=?, last_error=?, status=?, "
                            "next_ts=? WHERE id=?",
                            (attempts, str(e)[:300], "failed" if e.permanent else "pending",
                             now + self._pause(attempts), r["id"]))
        log.warning("alert to %s (%s) failed (attempt %d%s): %s", way.name, W.shown(way), attempts,
                    ", giving up" if e.permanent else "", str(e)[:200])
        if e.permanent or attempts == MAX_ATTEMPTS:
            self.db.log_event("warning", "alerts",
                              f"message '{g[0]['title'][:80]}' to {way.name} failed after "
                              f"{attempts} attempt(s): {str(e)[:200]}")

    def _tell_waits(self, name: str, why: str) -> None:
        """An alert of its own (it reaches the phone) while e-mail waits for a password."""
        key = f"mail_waits:{name}"
        if why and not self._get(key):
            self._put(key, {"since": self.clock()})
            self.cc.raise_alert(key, "secrets_locked", "high", f"E-mail alerts wait: {name}",
                                f"{why}. Until then no alert goes out by e-mail; what waits is sent "
                                "afterwards, for a day.", {})
        elif not why and self._get(key):
            self._put(key, None)
            self.cc._resolve(key, "e-mail goes out again")

    # ------------------------------------------------------------------ test, and "did it arrive?"

    def test_alert(self, actor: str, name: str = "") -> dict:
        """"Send a test": one control-center alert, and a message right now to every place (or
        the one named). {page, ways: [{way, kind, ok, error, host}]}."""
        cfg, now = self.cfg(), self.clock()
        self.cc.raise_alert(f"alert_test:{int(now)}", "alert_test", "info",
                            "Test alert from Foundry",
                            f"Sent by {actor} from Alerts & digest settings.", {})
        out = []
        for way in cfg.ways:
            if name and way.name != name or not name and not (way.enabled and way.ready()):
                continue
            row = {"way": way.name, "kind": way.kind, "host": W.shown(way), "ok": False, "error": ""}
            out.append(row)
            if not way.ready():
                row["error"] = "its address is not complete"
                continue
            try:
                with self._sending:
                    if way.mail and len(self._hour(way)) >= way.max_per_hour:
                        raise WebhookError(f"the limit of {way.max_per_hour} e-mails an hour is used up")
                    text = f"Test alert sent by {actor}. If this reached your phone, alerts work."
                    offer = B.offer_test(self, cfg, way, text)
                    self._send(cfg, way, "Foundry test alert", offer.text if offer else text,
                               "stack_down", "default", more={"Actions": offer.actions} if offer else None,
                               mail=W.mail_text("test", {}, now, self.link(cfg, "test"),
                                                localtime=self.localtime) if way.mail else ())
                row["ok"] = True
                self._tell_waits(way.name, "")
            except WebhookError as e:
                row["error"] = str(e)
        return {"page": True, "ways": out}

    def _where(self, way: AlertWay) -> str:
        """The place as a hash: a "Yes, it arrived" counts for this one only."""
        # (another address for the phone: it may no longer arrive there)
        out = f"|{way.outside_url}" if way.outside_url else ""
        return hashlib.sha256(f"{W.belongs_to(way)}|{way.webhook_url}|{way.to}{out}".encode(
            "utf-8", "replace")).hexdigest()[:32]

    def arrived(self, name: str, yes: bool, actor: str = "") -> bool:
        """A person says whether the test reached them."""
        way = next((w for w in self.cfg().ways if w.name == name), None)
        if way is None:
            return False
        self._put(f"arrived:{name}", {"ts": self.clock(), "by": str(actor)[:80],
                                      "where": self._where(way)} if yes else None)
        return True

    def connected(self, way: AlertWay) -> Optional[float]:
        """Since when a person has said that messages arrive there."""
        v = self._get(f"arrived:{way.name}") or {}
        return v.get("ts") if v.get("where") == self._where(way) else None

    def unread(self) -> list[dict]:
        """The critical alerts nobody has read yet, newest first."""
        return self.db.query("SELECT alert_id, kind, title, detail, updated_ts FROM cc_alerts WHERE "
                             "severity='critical' AND status='new' ORDER BY updated_ts DESC LIMIT 20")

    def outbox(self, limit: int = 30) -> list[dict]:
        return self.db.query("SELECT id, ts, cls, title, severity, status, attempts, last_error, "
                             "sent_ts, way, nth, held FROM al_outbox ORDER BY id DESC LIMIT ?", (limit,))

    # ------------------------------------------------------------------ digest

    def digest_if_due(self, cfg: AlertsConfig) -> Optional[int]:
        if not cfg.digest_enabled:
            return None
        now = self.clock()
        lt = self.localtime(now)
        if lt.hour < cfg.digest_hour:
            return None
        day = lt.strftime("%Y-%m-%d")
        if self._get("digest_day") == day or now < self._digest_retry:
            return None
        try:
            did = self.build_digest("schedule", "foundry", cfg)["id"]
        except Exception:                                        # noqa: BLE001
            self._digest_retry = now + DIGEST_RETRY_S
            log.exception("the daily digest was not built; tried again in %d s", DIGEST_RETRY_S)
            return None
        self._put("digest_day", day)
        return did

    def build_digest(self, trigger: str = "manual", actor: str = "",
                     cfg: Optional[AlertsConfig] = None, hours: float = 24) -> dict:
        cfg = cfg or self.cfg()
        with self._lock:
            out = self._build_digest(trigger, actor, cfg, hours)
        if trigger == "manual" and cfg.enabled:      # the daily one goes out with the next look
            self.deliver(cfg)
        return out

    def _build_digest(self, trigger: str, actor: str, cfg: AlertsConfig, hours: float) -> dict:
        now = self.clock()
        since = now - hours * 3600
        data = self.digest_data(since, now)
        text = self.digest_text(data)
        did = self.db.execute("INSERT INTO al_digests (ts, period_from, period_to, trigger, "
                              "actor, data, text, sent) VALUES (?,?,?,?,?,?,?,?)",
                              (now, since, now, trigger, actor, _j(data), text, ""))
        title, to = f"Foundry digest {self.localtime(now):%a %d %b}", 0
        for way in self.places(cfg):
            if way.takes_digest():
                to += self._enqueue(f"digest:{did}:{way.name}", "digest", title, text, "info",
                                    way=way.name)
        self.db.execute("UPDATE al_digests SET sent=? WHERE id=?", ("queued" if to else "", did))
        self.db.execute_count("DELETE FROM al_digests WHERE id NOT IN (SELECT id FROM al_digests "
                              "ORDER BY id DESC LIMIT ?)", (DIGESTS_KEPT,))
        return self.digest(did) or {"id": did}

    def digest(self, did: int) -> Optional[dict]:
        r = self.db.query_one("SELECT * FROM al_digests WHERE id=?", (did,))
        if not r:
            return None
        r["data"] = _uj(r["data"], {})
        return r

    def digests(self, limit: int = 7) -> list[dict]:
        rows = self.db.query("SELECT * FROM al_digests ORDER BY id DESC LIMIT ?",
                             (max(1, min(30, limit)),))
        for r in rows:
            r["data"] = _uj(r["data"], {})
        return rows

    def digest_data(self, since: float, now: float) -> dict:
        db = self.db
        # transitions
        trs = db.query("SELECT project_id, task_id, ts, from_state, to_state, data FROM "
                       "cc_transitions WHERE ts >= ? AND ts <= ? ORDER BY ts", (since, now))
        by_state: dict[str, int] = {}
        completed, parked_ids = [], []
        for t in trs:
            by_state[t["to_state"] or "?"] = by_state.get(t["to_state"] or "?", 0) + 1
            if t["to_state"] == "COMPLETE":
                completed.append({"project_id": t["project_id"], "task_id": t["task_id"],
                                  "ts": t["ts"]})
        # time per state (window-clipped) per task
        time_state: dict[str, float] = {}
        per_task: dict[tuple, dict] = {}
        keys = {(t["project_id"], t["task_id"]) for t in trs}
        for pid, tid in keys:
            rows = db.query("SELECT ts, from_state, to_state FROM cc_transitions WHERE "
                            "project_id=? AND task_id=? AND ts <= ? ORDER BY ts", (pid, tid, now))
            prior = [r for r in rows if r["ts"] < since]
            inside = [r for r in rows if r["ts"] >= since]
            state = prior[-1]["to_state"] if prior else (inside[0]["from_state"] if inside else "")
            cur_ts = since
            spans: dict[str, float] = {}
            for r in inside:
                if state:
                    spans[state] = spans.get(state, 0.0) + max(0.0, r["ts"] - cur_ts)
                state, cur_ts = r["to_state"], r["ts"]
            if state and state not in ("COMPLETE", "CANCELLED"):
                spans[state] = spans.get(state, 0.0) + max(0.0, now - cur_ts)
            for s, v in spans.items():
                time_state[s] = time_state.get(s, 0.0) + v
            per_task[(pid, tid)] = {k: round(v) for k, v in spans.items()}
        # parked tasks (now) and how they got there
        parked = []
        for r in db.query("SELECT project_id, task_id, state, data FROM cc_tasks WHERE state IN "
                          f"({','.join('?' * len(PARK_STATES))})", PARK_STATES):
            d = _uj(r["data"], {}) or {}
            parked.append({"project_id": r["project_id"], "task_id": r["task_id"],
                           "state": r["state"],
                           "why": str(d.get("blocker") or d.get("reason") or "")[:200],
                           "class": str(d.get("blocker_kind") or d.get("blocker_class") or "")})
            parked_ids.append(r["task_id"])
        # coordinator events: self-heal actions, notices
        evs = db.query("SELECT project_id, task_id, kind, ts, detail FROM cc_coord_events WHERE "
                       "ts >= ? AND ts <= ? ORDER BY ts", (since, now))
        heals, notices, ev_kinds = [], {"total": 0, "by_class": {}}, {}
        for e in evs:
            d = _uj(e["detail"], {}) or {}
            ev_kinds[e["kind"]] = ev_kinds.get(e["kind"], 0) + 1
            if e["kind"] == "self_heal" and d.get("digest", True) is not False:
                heals.append({"project_id": e["project_id"], "task_id": e["task_id"],
                              "ts": e["ts"],
                              "action": str(d.get("action") or d.get("rule") or "")[:80],
                              "reason": str(d.get("reason") or d.get("text") or d.get("why")
                                            or "")[:240],
                              "outcome": str(d.get("outcome") or "")[:60]})
            elif e["kind"] == "operator_notice":
                notices["total"] += 1
                c = str(d.get("class") or d.get("blocker_kind") or "unclassified")
                notices["by_class"][c] = notices["by_class"].get(c, 0) + 1
        # decisions by class, and notices avoided
        dec_opened: dict[str, int] = {}
        avoided, avoided_list = 0, []
        for r in db.query("SELECT project_id, task_id, data FROM cc_tasks"):
            d = _uj(r["data"], {}) or {}
            for x in d.get("decisions") or []:
                if not isinstance(x, dict):
                    continue
                cls = "image_ask" if is_image_ask(x) else decision_class(x)
                if since <= float(x.get("opened_ts") or 0) <= now:
                    dec_opened[cls] = dec_opened.get(cls, 0) + 1
                if (cls == "automation" and x.get("status") != "open"
                        and since <= float(x.get("answered_ts") or 0) <= now
                        and _resolved_by_automation(x)):
                    avoided += 1
                    if len(avoided_list) < 20:
                        avoided_list.append({"task_id": r["task_id"], "kind": x.get("kind"),
                                             "authority": x.get("authority")})
        # tokens per sprint: Foundry's own measured calls
        tokens = []
        try:
            for r in db.query("SELECT project_id, work_task_id AS task_id, COUNT(*) AS calls, "
                              "SUM(COALESCE(input_tokens,0)) AS i, "
                              "SUM(COALESCE(output_tokens,0)) AS o FROM usage_events WHERE ts >= ? "
                              "AND ts <= ? AND status IN ('settled','error') AND "
                              "COALESCE(work_task_id,'') != '' GROUP BY project_id, work_task_id "
                              "ORDER BY i + o DESC LIMIT 20", (since, now)):
                tokens.append({"project_id": r["project_id"], "task_id": r["task_id"],
                               "calls": r["calls"], "input": int(r["i"] or 0),
                               "output": int(r["o"] or 0)})
        except Exception:                                        # noqa: BLE001
            tokens = []
        pushed = db.query("SELECT cls, status, COUNT(*) AS n FROM al_outbox WHERE ts >= ? AND "
                          "cls != 'digest' GROUP BY cls, status", (since,))
        down = self._get("coordinator_down") or {}
        return {
            "since": since, "until": now,
            "transitions": {"total": len(trs), "by_state": by_state},
            "completed": completed,
            "parked": parked,
            "self_heal": heals,
            "notices": notices,
            "decisions_opened": dec_opened,
            "notices_avoided": {"count": avoided, "items": avoided_list},
            "time_per_state_s": {k: round(v) for k, v in sorted(time_state.items(),
                                                                key=lambda kv: -kv[1])},
            "time_per_task_s": [{"project_id": k[0], "task_id": k[1], "states": v}
                                for k, v in sorted(per_task.items())][:30],
            "tokens_per_sprint": tokens,
            "events": ev_kinds,
            "alerts_pushed": [dict(r) for r in pushed],
            "coordinator": {"down": bool(down.get("down")), "since": down.get("since")},
        }

    @staticmethod
    def _dur(s: float) -> str:
        s = int(s or 0)
        return f"{s // 3600}h{(s % 3600) // 60:02d}" if s >= 3600 else f"{s // 60}m"

    def digest_text(self, d: dict) -> str:
        lines = []
        if d["coordinator"]["down"]:
            lines.append("⚠ The coordinator is DOWN right now.")
        done = d["completed"]
        lines.append(f"Sprints completed: {len(done)}"
                     + (f" ({', '.join(x['task_id'] for x in done[:8])})" if done else ""))
        tr = d["transitions"]
        lines.append(f"Task transitions: {tr['total']}"
                     + (" (" + ", ".join(f"{k} {v}" for k, v in sorted(tr["by_state"].items()))
                        + ")" if tr["by_state"] else ""))
        heals = d["self_heal"]
        lines.append(f"Self-repairs: {len(heals)}")
        for h in heals[:10]:
            lines.append(f"  - {h['task_id'] or h['project_id']}: {h['action'] or 'repair'}"
                         + (f": {h['reason']}" if h["reason"] else ""))
        lines.append(f"Parked tasks: {len(d['parked'])}")
        for p in d["parked"][:8]:
            lines.append(f"  - {p['task_id']} ({p['state']}" + (f", {p['class']}" if p["class"]
                                                                 else "") + ")"
                         + (f": {p['why'][:120]}" if p["why"] else ""))
        dec = d["decisions_opened"]
        lines.append("Decisions opened: " + (", ".join(f"{k} {v}" for k, v in sorted(dec.items()))
                                             or "none"))
        lines.append(f"Stops avoided (automation decisions resolved without you): "
                     f"{d['notices_avoided']['count']}")
        tps = d["time_per_state_s"]
        if tps:
            lines.append("Time per state: " + ", ".join(f"{k} {self._dur(v)}"
                                                        for k, v in list(tps.items())[:6]))
        toks = d["tokens_per_sprint"]
        if toks:
            lines.append("Tokens per sprint: " + ", ".join(
                f"{t['task_id']} {round((t['input'] + t['output']) / 1000)}k"
                for t in toks[:6]))
        return "\n".join(lines)

    # ------------------------------------------------------------------ settings view

    def settings_view(self) -> dict:
        """What the page shows. No token, no password: only whether one is set."""
        cfg = self.cfg()
        ways = []
        for w in cfg.ways:
            d = w.model_dump(exclude={"webhook_token"})
            password, why = self.password(w) if w.mail else ("", "")
            last = self.db.query_one("SELECT status, ts, sent_ts, last_error FROM al_outbox WHERE way=? "
                                     "AND status IN ('sent','failed') ORDER BY id DESC LIMIT 1", (w.name,))
            waiting = self.db.query_one("SELECT COUNT(*) AS n FROM al_outbox WHERE way=? AND "
                                        "status='pending'", (w.name,))
            ways.append({**d, "secret_set": bool(password) if w.mail else
                         bool(w.webhook_token) and self.token_fits(w),
                         "secret_why": (why if w.user else "") if w.mail else
                         "" if self.token_fits(w) else W.OTHER_ADDRESS, "ready": w.ready(),
                         "classes": {c: w.class_on(c) for c in ALERT_CLASSES},
                         "critical_only": w.only_critical(), "digest": w.takes_digest(),
                         "connected": self.connected(w), "last": last,
                         "waiting": int((waiting or {}).get("n") or 0), **B.view(self, cfg, w)})
        lost = self.db.query_one("SELECT COUNT(*) AS n, MAX(ts) AS ts FROM al_outbox WHERE "
                                 "status IN ('nowhere','failed') AND ts > ?", (self.clock() - 7 * 86400,))
        return {**{k: getattr(cfg, k) for k in (
                    "enabled", "coordinator_down_minutes", "repeat_minutes", "repeat_times", "quiet",
                    "quiet_from", "quiet_to", "money", "money_steps", "page_url", "digest_enabled",
                    "digest_hour")},
                "ways": ways, "class_labels": CLASS_LABELS,
                "leaves_page": bool(cfg.enabled and self.places(cfg)),
                "not_sent": {"n": int((lost or {}).get("n") or 0), "ts": (lost or {}).get("ts")},
                "unread": self.unread(),
                "coordinator": {"age_s": self.coordinator_age(),
                                **(self._get("coordinator_down") or {})},
                "outbox": self.outbox(30)}
