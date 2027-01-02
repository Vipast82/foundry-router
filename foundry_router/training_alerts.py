"""Alerts for the health of the training data (v0.181.297).

Before this release an archive failure was one warning in Events, and a failed
dataset build, capture write errors or a spool that stopped draining said nothing
at all. These are control-center alerts of kind "training" (pushed to the
webhook as the "training" class, switchable on Admin -> Alerts & digest):

  training:archive_failed     the last archive run reported errors
  training:prep_error         the dataset worker ended with an error
  training:capture_errors     captured calls could not be written (clears after an hour
                              with no new error)
  training:sweep_error        the capture clean-up failed
  training:spool_backlog      records other machines sent wait longer than
                              training_capture.alert_spool_hours to be folded in
  training:mirror_bad         a batch from another machine could not be read (kept as .bad)
  training:clean_waits        a secret cannot be read, or rows are still cleaned once more, for
                              more than a day (clean_again.py raises it)
  training:prune_held         retention kept rows because the archive is not reachable
  training:prune_failed:<kind> an archive copy failed, so that kind was not pruned
  training:media_cap_held     media tool outputs over their size cap wait for a copy

The last three belong to the retention loop's prune gate alone (training_vault.Gate,
owner=True); the control center's hourly prune leaves its result for it, so a share
that drops in and out does not flip them between two passes.

Each one is raised once (the control center de-duplicates an open alert) and
cleared when its condition clears. `check(svc)` runs from the hourly retention
loop; the prune gate (training_vault.Gate.finish) raises the last two.
"""

from __future__ import annotations

import glob
import json
import logging
import os
import time

log = logging.getLogger(__name__)

KIND = "training"
_CAPTURE_SEEN = "training_alerts.capture_errors_seen"
_BOOT = f"{os.getpid()}-{time.time():.0f}"        # this router process


def raise_(svc, key: str, severity: str, title: str, detail: str) -> bool:
    cc = getattr(svc, "control", None)
    if cc is None:
        return False
    try:
        cc.raise_alert(key, KIND, severity, title, detail[:2000], {})
        return True
    except Exception:                                             # noqa: BLE001
        log.exception("training alert %s could not be raised", key)
        return False


def resolve(svc, key: str, why: str) -> None:
    cc = getattr(svc, "control", None)
    if cc is None:
        return
    try:
        cc._resolve(key, why)
    except Exception:                                             # noqa: BLE001
        log.exception("training alert %s could not be cleared", key)


def check(svc, now: float = 0.0) -> dict:
    """One pass over the training-data health conditions. Never raises."""
    now = now or time.time()
    out: dict = {}
    from . import training_archive, training_mirror, training_prep
    cfg = svc.config_store.config.training_capture

    # the archive
    try:
        last = training_archive.last(svc)
        if training_archive.destination(svc) is not None and last.get("finished"):
            if not last.get("ok"):
                out["archive"] = "failed"
                raise_(svc, "training:archive_failed", "high", "Training archive copy failed",
                       "The last copy to the archive reported: " + "; ".join(
                           str(e) for e in (last.get("errors") or []))[:1500]
                       + ". Retention keeps what has no verified copy; fix the archive "
                       "(Logs -> Training -> Archive -> Test connection).")
            else:
                out["archive"] = "ok"
                resolve(svc, "training:archive_failed", "the last archive copy finished cleanly")
    except Exception:                                             # noqa: BLE001
        log.exception("training alerts: archive check failed")

    # the dataset worker
    try:
        run = (training_prep.status(svc) or {}).get("run") or {}
        if run.get("state") == "error" and run.get("building") is False:
            out["prep"] = "error"          # v0.181.397: a run that writes no version
            raise_(svc, "training:prep_error", "high", "Taking in training records failed",
                   f"The dataset worker stopped with: {run.get('error') or 'an error'}. The "
                   "records stay where they are, in the capture store and in the spool; the next "
                   "run carries on from where this one stopped.")
        elif run.get("state") == "error":
            out["prep"] = "error"
            raise_(svc, "training:prep_error", "high", "Training dataset build failed",
                   f"The dataset worker stopped with: {run.get('error') or 'an error'}. The capture "
                   "store keeps the records; the next run starts from where this one stopped. " + (
                       "It is tried again on the usual schedule (Training → Dataset)."
                       if training_prep._early_used(svc) else
                       "It tries once more on the next hourly pass at least 30 minutes after "
                       "the failure, then on the usual schedule (Training → Dataset)."))
        elif training_prep._failed(svc, run):
            # v0.181.397: the last build gave no version (it was interrupted, or failed before
            # the runs that only took records in); told once its early try is used too
            if run.get("state") != "running" and training_prep._early_used(svc):
                out["prep"] = "error"
                raise_(svc, "training:prep_error", "high", "Training dataset build did not finish",
                       "The last build of a dataset version was interrupted or failed, and so did "
                       "the second try. Records are still taken in; a version is tried again on "
                       "the usual schedule (Training → Dataset).")
        elif run.get("state") == "done":
            out["prep"] = "ok"
            resolve(svc, "training:prep_error", "the dataset worker finished its last run")
    except Exception:                                             # noqa: BLE001
        log.exception("training alerts: dataset check failed")

    # a build that is due and does not fit (v0.181.397)
    try:
        todo = training_prep.plan(svc, now)
        held = todo["held"]
        if held:
            out["prep_held"] = held
            raise_(svc, "training:prep_held", "warning", "No new training dataset version is written",
                   held[:1].upper() + held[1:] + ". Records are still taken in while 1 GB is free; below that they "
                   "wait where they are. Free space on the router's disk, or see that the archive copy runs "
                   "(Logs -> Training -> Archive).")
        elif todo["known"]:
            resolve(svc, "training:prep_held", "a dataset version can be written again")
    except Exception:                                             # noqa: BLE001
        log.exception("training alerts: room check failed")

    # capture writes and the clean-up
    try:
        cap = getattr(svc, "capture", None)
        errs = int(getattr(cap, "errors", 0) or 0)
        try:
            prev = json.loads(svc.db.kv_get(_CAPTURE_SEEN) or "{}")
            prev = prev if isinstance(prev, dict) else {}
        except ValueError:
            prev = {}
        # the error count starts at 0 with each router process: a count stored by an
        # earlier process is not this one's baseline
        seen = int(prev.get("n") or 0) if prev.get("boot") == _BOOT else 0
        raised = float(prev.get("raised") or 0)
        if errs > seen:
            out["capture_errors"] = errs
            raise_(svc, "training:capture_errors", "high",
                   f"Training capture could not write {errs - seen} call(s)",
                   f"Last error: {getattr(cap, 'last_error', '') or '?'}. Those calls are not in "
                   "the capture store.")
            raised = now
        elif raised and now - raised >= 3600:
            resolve(svc, "training:capture_errors", "no capture write errors for an hour")
            raised = 0.0
        svc.db.kv_set(_CAPTURE_SEEN, json.dumps({"n": errs, "boot": _BOOT, "raised": raised}))
        store = getattr(cap, "_store", None)
        sw = dict(getattr(store, "sweep", {}) or {}) if store is not None else {}
        if sw.get("state") == "error":
            raise_(svc, "training:sweep_error", "warning", "Capture clean-up failed",
                   str(sw.get("error") or "")[:500])
        elif sw.get("state") == "done":
            resolve(svc, "training:sweep_error", "the clean-up finished")
    except Exception:                                             # noqa: BLE001
        log.exception("training alerts: capture check failed")

    # records other machines sent
    try:
        hours = int(getattr(cfg, "alert_spool_hours", 48) or 0)
        w = training_mirror.waiting(svc)
        oldest = w.get("oldest_other", w.get("oldest"))     # Claude Code's sessions wait for room, by design
        n = int(w.get("files") or 0) - int(w.get("careful") or 0)
        if hours > 0 and oldest and now - float(oldest) > hours * 3600 and not training_prep.running():
            out["spool"] = n
            raise_(svc, "training:spool_backlog", "warning",
                   f"{n} batch(es) from other machines waiting",
                   f"The oldest has waited {int((now - float(oldest)) // 3600)} h to be folded into "
                   "the prepared store. The dataset worker takes them in at the start of its run: "
                   "check that it runs (Logs -> Training -> Dataset).")
        else:
            resolve(svc, "training:spool_backlog", "the records from other machines were folded in")
        bad = glob.glob(str(training_mirror.spool_dir(svc) / "*.bad"))
        if bad:
            out["mirror_bad"] = len(bad)
            raise_(svc, "training:mirror_bad", "warning",
                   f"{len(bad)} batch(es) from other machines could not be read",
                   "They are kept in the router's training/incoming folder as .bad files (never "
                   "deleted). Send them again from the workstation or look at them by hand.")
        else:
            resolve(svc, "training:mirror_bad", "no unreadable batches left")
    except Exception:                                             # noqa: BLE001
        log.exception("training alerts: mirror check failed")
    return out
