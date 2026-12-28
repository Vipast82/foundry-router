"""Functional health: can each backend actually SERVE, not just answer HTTP?

The pool's health loop only proves a backend's HTTP server responds (model
list / props). This module tracks whether it can complete a generation:

- Evidence from real traffic first: the budget ledger records every call, so
  the last successful call and the last failed one per backend are free.
- A tiny probe ("reply OK", 16 tokens, thinking off) only when a backend has
  had no successful call for `health.probe_minutes` and is idle. Local
  backends are probed automatically; paid/subscription backends only on
  demand (or with health.probe_paid), because a probe spends quota.

Status per backend:
  serving     a successful generation (real or probe) within fresh_minutes,
              and no failure after it
  failing     the most recent generation attempt failed
  unverified  the HTTP server answers but nothing has generated recently
  down        the pool's health check is failing
  disabled    parked in config
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

log = logging.getLogger(__name__)


def _newer(err: dict, ok: dict, ids: Optional[dict] = None) -> bool:
    """The failure is newer than the success. Two ledger rows stamped in the same clock tick
    (time.time() is coarse on Windows with Python 3.12) are ordered by row id (the order the
    calls started; `ids` = {"ok": id, "err": id} of the ledger rows, given only while both
    dicts are those rows) (v0.181.335: a failure right after a success read as "serving",
    and the health test failed now and then)."""
    if err["at"] != ok["at"]:
        return err["at"] > ok["at"]
    if ids and ids.get("err") is not None and ids.get("ok") is not None:
        return ids["err"] > ids["ok"]
    return True                          # a tie with a probe: the failure counts


class HealthMonitor:
    def __init__(self, svc):
        self.svc = svc
        self.probes: dict[str, dict] = {}       # backend -> last probe result
        self._status: dict[str, str] = {}       # last reported status (event on change)

    @property
    def cfg(self):
        return self.svc.config_store.config.health

    # -- evidence ---------------------------------------------------------------

    def _ledger_evidence(self, since: float) -> dict:
        """Per backend: the last success, the last failure and the last hour's counts.
        v0.181.126: the database sums the day (it was every row of the day fetched and
        walked in Python on the event loop: 1.5 s each time, and this runs for every
        health view and gate).
        A call the backend refused (a safety filter, a prompt too long) is neither a
        success nor a failure of the backend (v0.181.292): until then each refusal
        turned Meridian "failing" for a minute while it answered everything else."""
        out: dict = {}
        # the rows' ids per backend, for _newer's ties (read by status() right after the call)
        row_ids: dict = {}
        self._row_ids = row_ids
        from .pool.internal import REFUSED
        bad = f"status != 'settled' AND COALESCE(detail,'') NOT LIKE '{REFUSED}%'"
        hour = time.time() - 3600
        try:
            groups = self.svc.db.query(
                "SELECT backend, SUM(CASE WHEN ts >= ? THEN 1 ELSE 0 END) AS calls_1h, "
                f"SUM(CASE WHEN ts >= ? AND {bad} THEN 1 ELSE 0 END) AS errors_1h, "
                "MAX(CASE WHEN status = 'settled' THEN id END) AS ok_id, "
                f"MAX(CASE WHEN {bad} THEN id END) AS err_id "
                "FROM usage_events WHERE ts >= ? AND status IN ('settled','error','released') "
                "GROUP BY backend", (hour, hour, since))
            ids = [i for g in groups for i in (g["ok_id"], g["err_id"]) if i is not None]
            last = {r["id"]: r for r in self.svc.db.query(
                "SELECT id, model, status, ts, settled_ts, detail FROM usage_events "
                f"WHERE id IN ({','.join('?' * len(ids))})", ids)} if ids else {}
        except Exception:                                         # noqa: BLE001
            return out
        for g in groups:
            e = out[g["backend"]] = {"last_ok": None, "last_error": None,
                                     "calls_1h": int(g["calls_1h"] or 0),
                                     "errors_1h": int(g["errors_1h"] or 0)}
            ok, err = last.get(g["ok_id"]), last.get(g["err_id"])
            row_ids[g["backend"]] = {"ok": ok["id"] if ok else None,
                                     "err": err["id"] if err else None}
            if ok:
                e["last_ok"] = {"at": ok["settled_ts"] or ok["ts"], "model": ok["model"],
                                "source": "real call"}
            if err:
                e["last_error"] = {"at": err["settled_ts"] or err["ts"], "model": err["model"],
                                   "detail": err["detail"] or err["status"]}
        return out

    def _paid(self, cfg) -> bool:
        from .budget import is_paid
        return is_paid(cfg)

    def status(self) -> list[dict]:
        now = time.time()
        fresh = max(1, self.cfg.fresh_minutes) * 60
        self._row_ids = {}
        ev = self._ledger_evidence(now - 86400)
        rid = self._row_ids                      # empty when the evidence came from elsewhere
        out = []
        pool = self.svc.pool
        ledger = getattr(self.svc, "ledger", None)
        streams = {x["backend"]: x for x in (ledger.backend_streams() if ledger else [])}
        for s in (getattr(pool, "backends", None) or {}).values():
            c = s.config
            e = ev.get(c.name, {"last_ok": None, "last_error": None, "calls_1h": 0, "errors_1h": 0})
            probe = self.probes.get(c.name)
            last_ok = e["last_ok"]
            pair = rid.get(c.name)               # both from the ledger until a probe is newer
            if probe and probe["ok"] and (not last_ok or probe["at"] > last_ok["at"]):
                last_ok = {"at": probe["at"], "model": probe["model"], "source": "probe"}
                pair = None
            last_err = e["last_error"]
            if probe and not probe["ok"] and (not last_err or probe["at"] > last_err["at"]):
                last_err = {"at": probe["at"], "model": probe["model"],
                            "detail": "probe: " + (probe.get("detail") or "failed")}
                pair = None
            if getattr(s, "failing_live", False):
                # it lists its models and fails its generations: out of
                # rotation, but not down (v0.181.213)
                st = "failing"
            elif s.ever_checked and not s.healthy:
                st = "down"
            elif last_err and (not last_ok or _newer(last_err, last_ok, pair)) \
                    and now - last_err["at"] < fresh:
                st = "failing"
            elif last_ok and now - last_ok["at"] < fresh:
                st = "serving"
            else:
                st = "unverified"
            out.append({
                "backend": c.name, "type": c.type, "flavor": c.effective_flavor,
                "paid": self._paid(c), "status": st,
                "reachable": (getattr(s, "listing_ok", None)
                              if getattr(s, "listing_ok", None) is not None
                              else (s.healthy if s.ever_checked else None)),
                "out_of_rotation": bool(getattr(s, "failing_live", False)),
                "reachable_error": s.last_error or None,
                "last_ok": _aged(last_ok, now), "last_error": _aged(last_err, now),
                "calls_1h": e["calls_1h"], "errors_1h": e["errors_1h"],
                "busy": s.busy, "probe": _aged(probe, now) if probe else None,
                "streams": streams.get(c.name),
                "auto_probe": (self.cfg.probe_minutes > 0
                               and (not self._paid(c) or self.cfg.probe_paid)),
            })
            self._note_change(c.name, st, out[-1])
        for c in getattr(pool, "disabled", []) or []:
            out.append({"backend": c.name, "type": c.type, "flavor": c.effective_flavor,
                        "paid": self._paid(c), "status": "disabled", "reachable": None,
                        "last_ok": None, "last_error": None, "calls_1h": 0, "errors_1h": 0,
                        "busy": 0, "probe": None, "auto_probe": False})
        return out

    def _note_change(self, name: str, st: str, row: dict) -> None:
        prev = self._status.get(name)
        self._status[name] = st
        if prev is None or prev == st:
            return
        if st in ("failing", "down"):
            why = (row.get("last_error") or {}).get("detail") or row.get("reachable_error") or ""
            self.svc.db.log_event("warning", "health", f"backend {name}: {prev} → {st}", why[:300])
        elif st == "serving":
            self.svc.db.log_event("info", "health", f"backend {name}: {prev} → serving")

    # -- probes -----------------------------------------------------------------

    def _probe_model(self, s) -> Optional[str]:
        from .media import is_image_model
        held = getattr(self.svc.pool, "blocked", None)
        for m in s.models:
            if callable(held) and held(s.config, m):
                continue                         # paid per use and kept out (connections.py)
            meta = self.svc.registry.get(m) or {}
            if meta.get("embedding") or is_image_model(m):
                continue
            return m
        return None

    def _embedding_model(self, s) -> Optional[str]:
        from .registry.tagging import is_embedding_name
        for m in s.models:
            if (self.svc.registry.get(m) or {}).get("embedding") or is_embedding_name(m):
                return m
        return None

    async def probe(self, name: str, model: Optional[str] = None) -> dict:
        """One tiny real generation on exactly this backend."""
        s = (getattr(self.svc.pool, "backends", None) or {}).get(name)
        if s is None:
            raise KeyError(name)
        held = getattr(self.svc.pool, "blocked", None)
        if model and callable(held) and (why := held(s.config, model)):
            return {"ok": False, "at": time.time(), "model": model, "ms": None, "detail": why}
        model = model or self._probe_model(s)
        if not model:
            # v0.181.122: a backend that only serves embeddings (the CPU embeddings
            # service) has no chat model to probe. It was reported "failing: no chat
            # model listed" although it answered every embedding request. Probe it
            # with one tiny embedding instead.
            emb = self._embedding_model(s)
            if emb:
                return await self._probe_embedding(name, s, emb)
            res = {"ok": False, "at": time.time(), "model": None, "ms": None,
                   "detail": "no chat model listed by this backend"}
            why = next((w for m in s.models if (w := held(s.config, m))), "") if callable(held) else ""
            if why:                              # all of them kept out: no fault of the backend
                return {**res, "detail": why}
            self.probes[name] = res
            return res
        return await asyncio.create_task(self._probe(name, model))   # isolated context

    async def _probe(self, name: str, model: str) -> dict:
        from . import client_auth, request_context
        client_auth._client.set({"client_id": "foundry:health", "internal": True,
                                 "scopes": ["inference"], "personas": []})
        request_context._request_id.set(f"health-{name}-{int(time.time())}")
        request_context.pin_backend(name)
        t0 = time.monotonic()
        try:
            r, _b = await asyncio.wait_for(self.svc.pool.chat(
                model, [{"role": "user", "content": "Reply with the single word OK."}],
                max_tokens=16, think=False), timeout=max(10, self.cfg.probe_timeout_seconds))
            ok = bool((r.content or "").strip() or r.thinking or r.completion_tokens)
            res = {"ok": ok, "detail": "" if ok else "empty reply",
                   "reply": (r.content or "")[:40]}
        except asyncio.TimeoutError:
            res = {"ok": False, "detail": f"no reply within {self.cfg.probe_timeout_seconds}s"}
        except Exception as e:                                    # noqa: BLE001
            res = {"ok": False, "detail": str(e)[:300]}
        res.update(at=time.time(), model=model, ms=round((time.monotonic() - t0) * 1000))
        self.probes[name] = res
        return res

    async def _probe_embedding(self, name: str, s, model: str) -> dict:
        t0 = time.monotonic()
        try:
            data = await asyncio.wait_for(s.protocol.embed(model, ["ping"]),
                                          timeout=max(10, self.cfg.probe_timeout_seconds))
            vecs = (data or {}).get("embeddings") or [
                d.get("embedding") for d in (data or {}).get("data") or []]
            ok = bool(vecs and vecs[0])
            res = {"ok": ok, "detail": "" if ok else "empty embedding",
                   "reply": f"embedding, {len(vecs[0])} dimensions" if ok else ""}
        except asyncio.TimeoutError:
            res = {"ok": False, "detail": f"no reply within {self.cfg.probe_timeout_seconds}s"}
        except Exception as e:                                    # noqa: BLE001
            res = {"ok": False, "detail": str(e)[:300]}
        res.update(at=time.time(), model=model, ms=round((time.monotonic() - t0) * 1000))
        self.probes[name] = res
        return res

    async def loop(self) -> None:
        """Probe idle backends that have no recent success (local only unless
        probe_paid). Busy or recently-successful backends are never probed."""
        while True:
            await asyncio.sleep(60)
            minutes = self.cfg.probe_minutes
            if minutes <= 0:
                continue
            try:
                for row in self.status():
                    if row["status"] in ("disabled", "down") or not row["auto_probe"] or row["busy"]:
                        continue
                    last = max([x["at"] for x in (row["last_ok"], row["last_error"]) if x] or [0])
                    if time.time() - last >= minutes * 60:
                        await self.probe(row["backend"])
            except Exception:                                     # noqa: BLE001
                log.exception("functional health loop error")


def _aged(d: Optional[dict], now: float) -> Optional[dict]:
    if not d:
        return None
    return {**d, "age_s": round(now - d["at"])}
