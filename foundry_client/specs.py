"""This machine against the router's recommended specs (Roblox game factory plan 9.4,
v0.181.312; the thresholds: foundry_router/machine_specs.py).

Reads the CPU cores (physical cores on a PC; the CPUs a container may use inside one), RAM,
free disk on the install drive, the GPU name and VRAM (Windows: the video controller list and
the display driver's memory size; Linux: lspci, plus nvidia-smi when present), the OS version
(Windows 10 or 11, 64-bit; Debian 13 or Ubuntu 24.04), and the router: reachable, round trip,
the link speed when the OS reports it. A slot host is checked by `foundry-slot spec-check`.

Each value is `ok`, `yellow` (between the minimum and the recommended value) or `red` (below the
minimum). Red needs an "install anyway" from the person; the check never blocks on its own. The
result is saved next to client.toml (specs.json), sent in the client's heartbeat and shown on
Fleet beside the machine. Standard library only: the installers run it before anything else is
installed.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import ssl
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Callable, Optional

import foundry_platform as _plat

RESULT_FILE = "specs.json"
GB = 1024 ** 3
# the router's defaults (foundry_router/config.py MachineSpecsConfig), used when it gave none
DEFAULTS = {
    "windows_workstation": {"min_cores": 6, "rec_cores": 8, "min_ram_gb": 16, "rec_ram_gb": 32,
                            "min_disk_gb": 100, "rec_disk_gb": 150, "rec_vram_gb": 8},
    "linux_workstation": {"min_cores": 4, "rec_cores": 8, "min_ram_gb": 16, "rec_ram_gb": 32,
                          "min_disk_gb": 80, "rec_disk_gb": 150, "rec_vram_gb": 0},
    "slot": {"min_cores": 6, "rec_cores": 6, "min_ram_gb": 16, "rec_ram_gb": 20,
             "min_disk_gb": 160, "rec_disk_gb": 160, "rec_vram_gb": 0},
    "slot_host_extra": {"min_cores": 2, "rec_cores": 2, "min_ram_gb": 4, "rec_ram_gb": 4,
                        "min_disk_gb": 20, "rec_disk_gb": 20, "rec_vram_gb": 0},
    "max_rtt_ms": 5, "rec_link_mbps": 1000,
}
NO_WINDOW = _plat.NO_WINDOW
ORDER = {"ok": 0, "info": 0, "yellow": 1, "red": 2}


def _run(argv: list, timeout: float = 10) -> str:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def ram_bytes() -> int:
    if _plat.is_windows():
        import ctypes

        class MS(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        m = MS()
        m.dwLength = ctypes.sizeof(MS)
        try:
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
                return int(m.ullTotalPhys)
        except (AttributeError, OSError):
            return 0
        return 0
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def free_disk(path: str) -> Optional[int]:
    p = Path(path or ".").resolve()
    while not p.exists() and p.parent != p:
        p = p.parent                           # the folder does not exist yet: its drive does
    try:
        return shutil.disk_usage(str(p)).free
    except OSError:
        return None


# Windows: one PowerShell call (each call costs a second or two): physical cores, the video
# controllers with the display driver's 64-bit memory size (AdapterRAM stops at 4 GB), and the
# speeds of the links that are up
WIN_FACTS = (
    "$ErrorActionPreference='SilentlyContinue';"
    "$c=(Get-CimInstance Win32_Processor | Measure-Object NumberOfCores -Sum).Sum;"
    "$m=@{};Get-ItemProperty 'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\Class\\"
    "{4d36e968-e325-11ce-bfc1-08002be10318}\\0*' | ForEach-Object { "
    "$q=$_.'HardwareInformation.qwMemorySize'; if ($q -and $_.DriverDesc) { $m[$_.DriverDesc]=[int64]$q } };"
    "$g=@(Get-CimInstance Win32_VideoController | ForEach-Object { "
    "$r=if ($m.ContainsKey($_.Name)) { $m[$_.Name] } else { [int64]$_.AdapterRAM }; "
    "@{name=[string]$_.Name; ram=$r} });"
    "$l=@(Get-NetAdapter | Where-Object Status -eq 'Up' | ForEach-Object { [int64]$_.ReceiveLinkSpeed });"
    "@{cores=$c; gpus=$g; links=$l} | ConvertTo-Json -Compress -Depth 4"
)
NOT_A_GPU = re.compile(r"basic display|remote display|virtual|hyper-v|microsoft remote|"
                       r"parsec|citrix|vmware svga|displaylink|idd ", re.I)


def win_facts(run: Callable = _run) -> dict:
    if not _plat.is_windows():
        return {}
    txt = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", WIN_FACTS], 12)
    try:
        d = json.loads(txt or "{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def in_container() -> bool:
    """An LXC, Docker or systemd-nspawn container (its CPUs are what it may use)."""
    if _plat.is_windows():
        return False
    # /run/systemd/container is readable by anyone (systemd writes "lxc", "docker", ...);
    # /proc/1/environ only by root
    try:
        with open("/run/systemd/container", encoding="utf-8") as f:
            if f.read().strip():
                return True
    except OSError:
        pass
    try:
        with open("/proc/1/environ", "rb") as f:
            if b"container=" in f.read():
                return True
    except OSError:
        pass
    if os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv"):
        return True
    try:
        r = subprocess.run(["systemd-detect-virt", "-cq"], capture_output=True, timeout=5)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def cores(win: Optional[dict] = None) -> int:
    """Physical cores (4 cores with 8 threads count 4). Inside a container, the CPUs it may
    use (a Proxmox LXC's "cores" are threads)."""
    if _plat.is_windows():
        try:
            n = int((win or {}).get("cores") or 0)
        except (TypeError, ValueError):
            n = 0
        return n or (os.cpu_count() or 0)
    try:
        allowed = set(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        allowed = set(range(os.cpu_count() or 0))
    if in_container():
        return len(allowed)
    seen, cpu, phys = set(), None, "0"
    try:
        with open("/proc/cpuinfo", encoding="utf-8") as f:
            for line in f:
                k, _, v = line.partition(":")
                k, v = k.strip(), v.strip()
                if k == "processor":
                    cpu, phys = int(v), "0"
                elif k == "physical id":
                    phys = v
                elif k == "core id" and cpu in allowed:
                    seen.add((phys, v))
    except (OSError, ValueError):
        seen = set()
    return len(seen) or len(allowed)


def gpus(run: Callable = _run, win: Optional[dict] = None) -> list[dict]:
    """[{name, vram_gb or None}]. VRAM from nvidia-smi when present, else (Windows) the display
    driver's memory size."""
    out: list[dict] = []
    smi = run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"])
    for line in smi.splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) == 2 and parts[1].isdigit():
            out.append({"name": parts[0], "vram_gb": round(int(parts[1]) / 1024, 1)})
    if _plat.is_windows():
        g = (win or {}).get("gpus") or []
        for item in g if isinstance(g, list) else [g]:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name or NOT_A_GPU.search(name) or any(x["name"] == name for x in out):
                continue
            try:
                ram = int(item.get("ram") or 0)
            except (TypeError, ValueError):
                ram = 0
            out.append({"name": name, "vram_gb": round(ram / GB, 1) if ram > 0 else None})
    else:
        smi_found = bool(out)
        for line in run(["lspci"]).splitlines():
            if re.search(r"VGA compatible|3D controller|Display controller", line):
                name = line.split(": ", 1)[-1].strip()
                if smi_found and "nvidia" in name.lower():
                    continue                       # nvidia-smi named it already
                if NOT_A_GPU.search(name) or any(x["name"] == name for x in out):
                    continue
                out.append({"name": name, "vram_gb": None})
    return out


def os_info() -> dict:
    """{name, supported (bool), text}."""
    if _plat.is_windows():
        ver = platform.version()                      # 10.0.22631
        build = int(ver.split(".")[-1]) if ver.split(".")[-1].isdigit() else 0
        name = f"Windows {'11' if build >= 22000 else platform.release()} (build {build})"
        bits64 = platform.machine().upper() in ("AMD64", "X86_64", "ARM64")
        ok = platform.release() in ("10", "11") and bits64
        return {"name": name, "supported": ok,
                "text": "" if ok else "Windows 10 or 11, 64-bit, is supported"}
    rel = {}
    try:
        with open("/etc/os-release", encoding="utf-8") as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                rel[k] = v.strip('"')
    except OSError:
        pass
    ident, ver = rel.get("ID", ""), rel.get("VERSION_ID", "")
    ok = (ident == "debian" and ver.split(".")[0] == "13") or (ident == "ubuntu" and ver == "24.04")
    return {"name": rel.get("PRETTY_NAME") or f"{platform.system()} {platform.release()}",
            "supported": ok, "text": "" if ok else "Debian 13 or Ubuntu 24.04 is supported"}


def router_rtt(router: str, timeout: float = 2, opener=None) -> Optional[float]:
    """The best of three round trips to the router's /health, in ms; None when unreachable.
    Timing only, nothing is sent or trusted: an https router's certificate (self-signed, pinned
    elsewhere) is not checked here."""
    if not router:
        return None
    url = router.rstrip("/") + "/health"
    best = None
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    open_ = opener or (lambda u: urllib.request.urlopen(  # noqa: S310 (the router's own URL)
        urllib.request.Request(u, headers={"User-Agent": "foundry-client-specs"}), timeout=timeout,
        context=ctx if u.startswith("https:") else None))
    for _ in range(3):
        t = time.perf_counter()
        try:
            with open_(url) as r:
                r.read(256)
        except Exception:                                         # noqa: BLE001
            if best is None:
                break                    # unreachable: no point waiting for two more misses
            continue
        ms = (time.perf_counter() - t) * 1000
        best = ms if best is None else min(best, ms)
    return None if best is None else round(best, 1)


def link_mbps(win: Optional[dict] = None) -> Optional[int]:
    """The fastest link that is up, when the OS reports it."""
    if _plat.is_windows():
        raw = (win or {}).get("links") or []
        vals = []
        for x in raw if isinstance(raw, list) else [raw]:
            try:
                vals.append(int(x))
            except (TypeError, ValueError):
                pass
        vals = [v for v in vals if v > 0]
        return max(vals) // 1_000_000 if vals else None
    best = None
    try:
        for dev in os.listdir("/sys/class/net"):
            if dev == "lo":
                continue
            try:
                with open(f"/sys/class/net/{dev}/operstate", encoding="utf-8") as f:
                    if f.read().strip() != "up":
                        continue
                with open(f"/sys/class/net/{dev}/speed", encoding="utf-8") as f:
                    v = int(f.read().strip())
            except (OSError, ValueError):
                continue
            if v > 0:
                best = v if best is None else max(best, v)
    except OSError:
        return None
    return best


def measure(root: str = "", router: str = "") -> dict:
    win, ram, disk = win_facts(), ram_bytes(), free_disk(root)      # (a full disk is 0, one that cannot be read None)
    return {"cores": cores(win), "ram_gb": round(ram / GB, 1),
            "disk_free_gb": round((disk or 0) / GB, 1), "disk_path": root or ".",
            "unread": [w for w, v in (("memory", ram or None), ("disk", disk)) if v is None],
            "gpus": gpus(win=win), "os": os_info(), "router": router,
            "rtt_ms": router_rtt(router), "link_mbps": link_mbps(win)}


def kind_for(os_name: str = "") -> str:
    os_name = os_name or ("windows" if _plat.is_windows() else "linux")
    return "windows_workstation" if os_name == "windows" else "linux_workstation"


# the OS reports less RAM than is installed (firmware and the GPU keep some): 32 GB shows as
# 31.1 GB. Within this share under a threshold counts as meeting it.
RAM_SLACK = 0.06


def _level(have, lo, hi, slack: float = 0.0) -> str:
    if have is None:
        return "info"
    eff = have * (1 + slack)
    if lo and eff < lo:
        return "red"
    if hi and eff < hi:
        return "yellow"
    return "ok"


def thresholds_of(thresholds: Optional[dict]) -> dict:
    """The router's values over the defaults, row by row (a row the router sent in part keeps
    the defaults for the rest)."""
    th = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULTS.items()}
    for k, v in (thresholds or {}).items() if isinstance(thresholds, dict) else []:
        if v is None:
            continue
        if isinstance(th.get(k), dict) and isinstance(v, dict):
            th[k].update({a: b for a, b in v.items() if b is not None})
        elif not isinstance(th.get(k), dict):
            th[k] = v
    return th


def check(facts: dict, thresholds: Optional[dict] = None, kind: str = "",
          asset_pipeline: bool = False) -> dict:
    """The result for `facts` (measure()) against the router's thresholds for a workstation."""
    th = thresholds_of(thresholds)
    kind = kind or kind_for()
    row = th.get(kind) or DEFAULTS.get(kind) or {}
    rows = []

    def add(rid, label, have, lo, hi, unit, text="", slack=0.0):
        lvl = _level(have, lo, hi, slack)
        if not text:
            if lvl == "red":
                text = f"below the minimum of {lo}{unit}"
            elif lvl == "yellow":
                text = f"under the recommended {hi}{unit}"
            elif lvl == "info":
                text = "could not be read"
        rows.append({"id": rid, "label": label,
                     "have": "" if have is None else f"{have}{unit}",
                     "min": lo or None, "rec": hi or None, "level": lvl, "text": text})
    add("cores", "CPU cores", facts.get("cores") or None, row.get("min_cores"),
        row.get("rec_cores"), "")
    add("ram", "RAM", facts.get("ram_gb") or None, row.get("min_ram_gb"), row.get("rec_ram_gb"),
        " GB", slack=RAM_SLACK)
    add("disk", "Free disk", facts.get("disk_free_gb"), row.get("min_disk_gb"),
        row.get("rec_disk_gb"), " GB")
    if rows[-1]["level"] != "ok":
        rows[-1]["text"] += " (on the install drive)"
    gl = facts.get("gpus") or []
    vram = max([g["vram_gb"] for g in gl if g.get("vram_gb")] or [0]) or None
    names = ", ".join(g["name"] for g in gl)[:80]
    if kind == "windows_workstation":
        if not gl:
            rows.append({"id": "gpu", "label": "GPU", "have": "none found", "min": None,
                         "rec": None, "level": "yellow",
                         "text": "Studio needs a DirectX 11 GPU; none was found"})
        else:
            need = row.get("rec_vram_gb") if asset_pipeline else 0
            lvl = "yellow" if need and vram is not None and vram < need else "ok"
            rows.append({"id": "gpu", "label": "GPU", "have": names + (f" ({vram} GB)" if vram
                                                                       else ""),
                         "min": None, "rec": need or None, "level": lvl,
                         "text": f"{need} GB VRAM is recommended with the asset pipeline (Blender)"
                         if lvl == "yellow" else ""})
    else:
        rows.append({"id": "gpu", "label": "GPU", "have": names or "none found", "min": None,
                     "rec": None, "level": "ok" if gl else "info",
                     "text": "" if gl else "none needed; a GPU helps Blender"})
    o = facts.get("os") or {}
    rows.append({"id": "os", "label": "Operating system", "have": str(o.get("name") or "?"),
                 "min": None, "rec": None, "level": "ok" if o.get("supported") else "red",
                 "text": o.get("text") or ""})
    if facts.get("router"):
        rtt, cap = facts.get("rtt_ms"), th.get("max_rtt_ms") or 0
        if rtt is None:
            rows.append({"id": "router", "label": "Router", "have": "no answer", "min": None,
                         "rec": None, "level": "yellow",
                         "text": "no answer from the router's /health in time: check the "
                                 "address and the network"})
        else:
            lvl = "yellow" if cap and rtt > cap else "ok"
            rows.append({"id": "router", "label": "Router round trip", "have": f"{rtt} ms",
                         "min": None, "rec": cap or None, "level": lvl,
                         "text": f"over {cap} ms: wired, on the router's LAN, is recommended"
                         if lvl == "yellow" else ""})
    sp, want = facts.get("link_mbps"), th.get("rec_link_mbps") or 0
    if sp is not None:
        lvl = "yellow" if want and sp < want else "ok"
        rows.append({"id": "link", "label": "Network link", "have": f"{sp} Mbit/s", "min": None,
                     "rec": want or None, "level": lvl,
                     "text": f"under {want} Mbit/s" if lvl == "yellow" else ""})
    level = max((r["level"] for r in rows), key=lambda x: ORDER.get(x, 0), default="ok")
    level = level if level in ("ok", "yellow", "red") else "ok"
    return {"kind": kind, "ts": time.time(), "level": level, "rows": rows, "accepted": False,
            "root": facts.get("disk_path") or "", "router": facts.get("router") or "",
            "thresholds": th, "asset_pipeline": bool(asset_pipeline)}


def report(res: dict) -> dict:
    """What the heartbeat carries (the router bounds it again): no thresholds, no paths."""
    out = {k: res.get(k) for k in ("level", "kind", "ts", "accepted", "rows")} if res else {}
    if res and res.get("failed"):
        out.update(failed=res["failed"], failed_at=res.get("failed_at"))
    return out


def recheck(thresholds: Optional[dict], router: str, cfg_dir: Optional[Path] = None,
            facts: Optional[dict] = None, root: str = "") -> dict:
    """`foundry-client status`: the check again, on the folder the installer checked (else
    `root`, the client's install folder), with the router's current thresholds (or the ones
    saved last time) and the asset pipeline as the installer saw it. Keeps whether it was
    accepted. v0.181.424: when the disk or the memory could not be read, the last result stays and
    says so (`failed`, `failed_at`)."""
    old = load(cfg_dir)
    th = thresholds or old.get("thresholds")
    root = old.get("root") or root or str(cfg_dir or result_path().parent)
    kind = old.get("kind") if old.get("kind") in ("windows_workstation", "linux_workstation") \
        else kind_for()
    facts = facts or measure(root, router)
    if facts.get("unread") and old.get("rows"):
        res = {**old, "failed": f"the {' and the '.join(facts['unread'])} could not be read", "failed_at": time.time()}
    else:
        res = check(facts, th, kind, bool(old.get("asset_pipeline")))
        res["accepted"] = bool(old.get("accepted")) and res["level"] == "red"
    try:
        save(res, cfg_dir)
    except OSError:
        pass                        # shown anyway; saved next time
    return res


def text_lines(res: dict) -> list[str]:
    mark = {"ok": "ok   ", "yellow": "note ", "red": "LOW  ", "info": "?    "}
    out = []
    for r in res.get("rows") or []:
        bits = ([f"minimum {r['min']}"] if r.get("min") else []) \
            + ([f"recommended {r['rec']}"] if r.get("rec") else [])
        lim = f" ({', '.join(bits)})" if bits else ""
        out.append(f"{mark.get(r['level'], '?    ')}{r['label']:<20} {r['have'] or '?'}{lim}"
                   + (f": {r['text']}" if r.get("text") else ""))
    return out


def result_path(cfg_dir: Optional[Path] = None) -> Path:
    if cfg_dir is None:
        from .config import config_path
        cfg_dir = Path(config_path()).parent
    return Path(cfg_dir) / RESULT_FILE


def save(res: dict, cfg_dir: Optional[Path] = None) -> Path:
    import tempfile
    p = result_path(cfg_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(res, f, indent=1)
        for i in range(5):            # Windows: a reader holding specs.json for a moment
            try:
                os.replace(tmp, p)
                break
            except PermissionError:
                if i == 4:
                    raise
                time.sleep(0.1)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return p


def load(cfg_dir: Optional[Path] = None) -> dict:
    try:
        d = json.loads(result_path(cfg_dir).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def run_check(thresholds: Optional[dict], root: str, router: str = "", os_name: str = "",
              asset_pipeline: bool = False, accept: bool = False, interactive: bool = False,
              ask: Callable = input, say: Callable = print, cfg_dir: Optional[Path] = None,
              facts: Optional[dict] = None, save_result: bool = True,
              warn_only: bool = False) -> int:
    """The installer step. Prints the rows; red needs `accept` (--install-anyway), or a typed
    "yes" when interactive. 0 = go on, 3 = stopped (red, not accepted). The result is saved.
    warn_only (a machine already in service): never stops, and nobody accepted anything."""
    res = check(facts or measure(root, router), thresholds, kind_for(os_name), asset_pipeline)
    for line in text_lines(res):
        say("   " + line)
    if warn_only:
        if res["level"] == "red":
            say("   (a machine already in service: this is a warning only)")
        res["accepted"] = False
        if save_result:
            save(res, cfg_dir)
        return 0
    if res["level"] == "red" and not accept:
        if interactive:
            say("   This machine is below the recommended minimum (the LOW lines). Foundry may "
                "run slowly or fail on it.")
            try:
                accept = str(ask("   Install anyway? Type yes to go on: ") or "").strip().lower() \
                    == "yes"
            except (EOFError, KeyboardInterrupt):
                accept = False
        if not accept:
            say("   Stopped: below the recommended minimum. The one-time code is used now: make a "
                "New code (Access -> Machines) and run it again with --install-anyway (Windows: "
                "-InstallAnyway) to install anyway.")
            res["accepted"] = False
            if save_result:
                save(res, cfg_dir)
            return 3
    res["accepted"] = res["level"] == "red"
    if save_result:
        save(res, cfg_dir)
    return 0
