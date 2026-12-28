"""A Windows slot host against the router's recommended specs (v0.181.349, D49 W4).

The twin of the Linux `foundry-slot spec-check` (contrib/studio-slot/proxmox/foundry-slot.sh):
the same thresholds (`slot` per slot plus `slot_host_extra`, from <root>/specs.json, which
install/slot.ps1 saves from the router; else the defaults below), the same rows (cores, ram,
disk, free, gpu, os), levels and exit code (4 below a minimum, else 0), and with --new the
40 GB free a new slot needs. The Windows foundry-slot runs it as the admin account:

    python -P -m foundry_client.slot_specs --root C:/Foundry [--slots n] [--new] [--json]

The result is written to <root>/specs-result.json (a new file in the same folder, renamed into
place); the coordinator's upkeep reads it (foundry_coordinator/slotkeep.py read_specs). The
measuring is foundry_client.specs' (RAM, the GPU list, the OS), except the cores (below).
Standard library and foundry_platform only.

Where it differs from the Linux twin:
- GPU: none found is yellow here ("Studio needs a DirectX 11 GPU"), since Studio runs on this
  machine itself; on Linux it is ok ("optional").
- Cores: every logical CPU of the machine (os.cpu_count); the Linux one counts the logical
  CPUs its process may run on (sched_getaffinity), the same number on a host without limits.
- Disk slack: DISK_SLACK (0.09) here, 0.06 on Linux: a disk sold at the minimum in decimal GB
  (160 GB = 149 GiB, C: a little less) passes; RAM keeps 0.06 on both.
- OS: Windows 10 or 11, 64-bit; no container case (no "Host's own share" row); the 40 GB free
  row's text says "install", not "build".
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from typing import Optional

from . import specs as S

DEFAULTS = {"slot": {"min_cores": 6, "rec_cores": 6, "min_ram_gb": 16, "rec_ram_gb": 20,
                     "min_disk_gb": 160, "rec_disk_gb": 160},
            "slot_host_extra": {"min_cores": 2, "rec_cores": 2, "min_ram_gb": 4, "rec_ram_gb": 4,
                                "min_disk_gb": 20, "rec_disk_gb": 20}}
NEW_FREE_GB = 40                    # a new slot's tools and first checkout (plan 9.4)
# sizes are measured in GiB (1024 ** 3) against thresholds in GB:
# RAM is sold in GiB, so only the firmware's share is missing (16 GB shows ~15.2-15.9)
SLACK = 0.06
# a disk is sold in decimal GB: 160 GB is 149.0 GiB (1e9 / 1024 ** 3 = 0.931; 1 / 0.931 = 1.074),
# and C: is ~0.9 GB smaller still (the EFI, MSR and recovery partitions): ~148.1 GiB, which
# needs 1.080; 0.09 lets a disk sold at the minimum pass with a little room (148.1 * 1.09 = 161.4)
DISK_SLACK = 0.09
THRESHOLDS_FILE = "specs.json"
RESULT_FILE = "specs-result.json"
ORDER = {"ok": 0, "info": 0, "yellow": 1, "red": 2}


def load_thresholds(root: str) -> dict:
    """<root>/specs.json, {} when missing or unreadable (a BOM from PowerShell is fine)."""
    try:
        with open(os.path.join(root, THRESHOLDS_FILE), encoding="utf-8-sig") as f:
            th = json.load(f)
    except (OSError, ValueError):
        return {}
    return th if isinstance(th, dict) else {}


def row_of(th: dict, key: str) -> dict:
    v = th.get(key)
    if not isinstance(v, dict):
        return dict(DEFAULTS[key])
    return {**DEFAULTS[key], **{a: b for a, b in v.items()
                                if isinstance(b, (int, float)) and not isinstance(b, bool)}}


def _existing(path: str) -> str:
    p = os.path.abspath(path or ".")
    while not os.path.exists(p) and os.path.dirname(p) != p:
        p = os.path.dirname(p)              # not made yet: its drive
    return p


def measure(root: str) -> dict:
    win = S.win_facts()
    try:
        du = shutil.disk_usage(_existing(root))
        total, free = round(du.total / S.GB, 1), round(du.free / S.GB, 1)
    except OSError:
        total = free = 0.0
    return {"cores": os.cpu_count() or 0, "ram_gb": round(S.ram_bytes() / S.GB, 1),
            "disk_gb": total, "free_gb": free, "gpus": S.gpus(win=win), "os": S.os_info()}


def _lvl(have, lo, hi, slack: float = 0.0) -> str:
    eff = have * (1 + slack)
    return "red" if lo and eff < lo else "yellow" if hi and eff < hi else "ok"


def check(facts: dict, th: dict, n: int, new: bool = False) -> dict:
    a, b = row_of(th, "slot"), row_of(th, "slot_host_extra")
    need = {k: (a.get(k) or 0) * n + (b.get(k) or 0) for k in DEFAULTS["slot"]}
    what = f"{n} slot(s) and the host"
    rows = []
    for rid, label, have, lo, hi, unit, slack in (
            ("cores", "CPU cores", facts["cores"], need["min_cores"], need["rec_cores"], "", 0.0),
            ("ram", "RAM", facts["ram_gb"], need["min_ram_gb"], need["rec_ram_gb"], " GB", SLACK),
            ("disk", "Disk size", facts["disk_gb"], need["min_disk_gb"], need["rec_disk_gb"],
             " GB", DISK_SLACK)):
        lv = _lvl(have, lo, hi, slack)
        rows.append({"id": rid, "label": label, "have": f"{have}{unit}", "min": lo or None,
                     "rec": hi or None, "level": lv,
                     "text": f"below the minimum of {lo}{unit} for {what}" if lv == "red" else
                     f"under the recommended {hi}{unit} for {what}" if lv == "yellow" else ""})
    free = facts["free_gb"]
    if new:
        lv = "red" if free < NEW_FREE_GB else "ok"
        rows.append({"id": "free", "label": "Free disk", "have": f"{free} GB", "min": NEW_FREE_GB,
                     "rec": None, "level": lv,
                     "text": f"a new slot needs {NEW_FREE_GB} GB free to install" if lv == "red"
                     else ""})
    else:
        rows.append({"id": "free", "label": "Free disk", "have": f"{free} GB", "min": None,
                     "rec": None, "level": "ok", "text": ""})
    gl = facts.get("gpus") or []
    rows.append({"id": "gpu", "label": "GPU", "have": ", ".join(g["name"] for g in gl)[:80]
                 or "none found", "min": None, "rec": None, "level": "ok" if gl else "yellow",
                 "text": "" if gl else "Studio needs a DirectX 11 GPU; none was found"})
    o = facts.get("os") or {}
    rows.append({"id": "os", "label": "Operating system", "have": str(o.get("name") or "?"),
                 "min": None, "rec": None, "level": "ok" if o.get("supported") else "red",
                 "text": "" if o.get("supported") else
                 (o.get("text") or "Windows 10 or 11, 64-bit, is supported")})
    level = max((r["level"] for r in rows), key=ORDER.get)
    level = "ok" if level == "info" else level
    return {"kind": "slot_host", "slots": n, "container": False, "ts": time.time(),
            "level": level, "rows": rows}


def write_result(root: str, res: dict) -> str:
    """<root>/specs-result.json: a new file beside it (never written through an existing name),
    renamed into place; nothing is left behind on a failure."""
    out = os.path.join(root, RESULT_FILE)
    tmp = os.path.join(root, f".{RESULT_FILE}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                     0o644)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            json.dump(res, f, indent=1)
        for i in range(5):              # a reader holding the old file for a moment
            try:
                os.replace(tmp, out)
                break
            except PermissionError:
                if i == 4:
                    raise
                time.sleep(0.1)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return out


def text_lines(res: dict) -> list:
    mark = {"ok": "ok   ", "yellow": "note ", "red": "LOW  ", "info": "?    "}
    out = []
    for r in res["rows"]:
        bits = ([f"minimum {r['min']}"] if r["min"] else []) \
            + ([f"recommended {r['rec']}"] if r["rec"] else [])
        out.append(f"   {mark[r['level']]}{r['label']:<18} {r['have']}"
                   + (f" ({', '.join(bits)})" if bits else "")
                   + (f": {r['text']}" if r["text"] else ""))
    return out


def _slots(v: str) -> int:
    try:
        n = int(v)
    except ValueError:
        raise argparse.ArgumentTypeError("takes a number of slots (1 or more)")
    if n < 1:
        raise argparse.ArgumentTypeError("takes a number of slots (1 or more)")
    return n


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(prog="slot_specs",
                                 description="this Windows slot host against the router's specs")
    ap.add_argument("--root", default="C:/Foundry",
                    help="the slot's base folder: specs.json, specs-result.json, the disk")
    ap.add_argument("--slots", type=_slots, default=1, help="slots on this host (default 1)")
    ap.add_argument("--new", action="store_true", help="a slot about to be installed (40 GB free)")
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    a = ap.parse_args(argv)
    root = a.root
    res = check(measure(root), load_thresholds(root), a.slots, a.new)
    if os.path.isdir(root):
        try:
            write_result(root, res)
        except OSError as e:
            print(f"slot_specs: cannot write {os.path.join(root, RESULT_FILE)}: {e}",
                  file=sys.stderr)
    if a.json:
        print(json.dumps(res, indent=1))
    else:
        for line in text_lines(res):
            print(line)
    return 4 if res["level"] == "red" else 0


if __name__ == "__main__":
    raise SystemExit(main())
