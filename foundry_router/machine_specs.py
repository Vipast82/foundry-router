"""Recommended machine specs (Roblox game factory plan 9.4, v0.181.312).

The router holds the thresholds; the machines check themselves against them:
  * the workstation installers (install/workstation.ps1, install/workstation.sh) and the Foundry
    Client's Setup wizard, through `foundry-client workstation spec-check`, which reads them from
    the enrollment answer (`specs`);
  * `foundry-client status`, which reads them again with the client's telemetry key;
  * the slot installer (setup-host.sh saves them from its enrollment answer, `foundry-slot
    spec-check` reads them) for the slot host.
Below a minimum is a red warning that the person has to accept ("install anyway"); between the
minimum and the recommended value a yellow note. The check never blocks on its own, and a repair
or an update of a machine already in service only warns.

    GET  /admin/api/machine-specs                 the values and the defaults (admin)
    POST /admin/api/config/machine_specs          {windows_workstation?, linux_workstation?, slot?,
                                                   slot_host_extra?, max_rtt_ms?, rec_link_mbps?}
    GET  /v1/foundry/telemetry/machine-specs      the values, for a Foundry Client's status

The workstation's result comes back in the Foundry Client's heartbeat (`specs`) and Fleet shows it
beside the machine.
"""

from __future__ import annotations

import math

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter()
KINDS = ("windows_workstation", "linux_workstation", "slot", "slot_host_extra")
ALLOWED = KINDS + ("max_rtt_ms", "rec_link_mbps")
ROW_KEYS = ("min_cores", "rec_cores", "min_ram_gb", "rec_ram_gb", "min_disk_gb", "rec_disk_gb",
            "rec_vram_gb")
LEVELS = ("ok", "yellow", "red")


def thresholds(cfg) -> dict:
    """The router's values (the defaults where nothing is set)."""
    return cfg.machine_specs.model_dump()


def defaults() -> dict:
    from .config import MachineSpecsConfig
    return MachineSpecsConfig().model_dump()


def _changed(values: dict) -> dict:
    """Only what differs from the defaults (the config file keeps no copy of the defaults)."""
    d = defaults()
    out = {}
    for k, v in values.items():
        if isinstance(v, dict):
            sub = {kk: vv for kk, vv in v.items() if (d.get(k) or {}).get(kk) != vv}
            if sub:
                out[k] = sub
        elif d.get(k) != v:
            out[k] = v
    return out


def summary(specs) -> dict:
    """A machine's reported result, bounded (the heartbeat's `specs`): level, kind, when, whether
    a red result was accepted, and one row per value."""
    if not isinstance(specs, dict) or specs.get("level") not in LEVELS:
        return {}                   # no check yet (or nothing readable): nothing on Fleet

    def num(v):
        ok = isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
        return v if ok else None

    def text(v, n):
        return str(v)[:n] if isinstance(v, (str, int, float)) and not isinstance(v, bool) else ""
    rows = []
    raw = specs.get("rows")
    for r in (raw if isinstance(raw, list) else [])[:16]:
        if not isinstance(r, dict):
            continue
        lvl = r.get("level") if r.get("level") in LEVELS + ("info",) else "info"
        rows.append({"id": text(r.get("id"), 20), "label": text(r.get("label"), 40),
                     "have": text(r.get("have"), 80), "min": num(r.get("min")),
                     "rec": num(r.get("rec")), "level": lvl, "text": text(r.get("text"), 200)})
    if not rows:
        return {}
    return {"level": specs["level"],
            "kind": text(specs.get("kind"), 30), "ts": num(specs.get("ts")),
            "accepted": bool(specs.get("accepted")), "rows": rows,
            **({"failed": text(specs["failed"], 160), "failed_at": num(specs.get("failed_at"))}
               if specs.get("failed") else {})}


@router.get("/admin/api/machine-specs")
async def get_machine_specs(request: Request):
    cfg = request.app.state.services.config_store.config
    return {"values": thresholds(cfg), "defaults": defaults(), "kinds": list(KINDS),
            "row_keys": list(ROW_KEYS)}


@router.post("/admin/api/config/machine_specs")
async def set_machine_specs(request: Request):
    from .config import MachineSpecsConfig
    svc = request.app.state.services
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"error": "send a JSON object", "code": "invalid"}, status_code=400)
    unknown = sorted(k for k in body if k not in ALLOWED)
    if unknown:
        return JSONResponse({"error": f"unknown setting: {', '.join(unknown)}", "code": "invalid"},
                            status_code=400)
    cur = thresholds(svc.config_store.config)
    for k in ALLOWED:
        if k not in body:
            continue
        if k in KINDS:
            if not isinstance(body[k], dict) or any(kk not in ROW_KEYS for kk in body[k]):
                return JSONResponse({"error": f"{k} takes {', '.join(ROW_KEYS)}",
                                     "code": "invalid"}, status_code=400)
            cur[k] = {**cur[k], **body[k]}
        else:
            cur[k] = body[k]
    try:
        new = MachineSpecsConfig.model_validate(cur)
    except Exception as e:                                       # noqa: BLE001
        return JSONResponse({"error": f"invalid specs: {e}", "code": "invalid"}, status_code=400)
    keep = _changed(new.model_dump())

    def mutate(raw):
        if keep:
            raw["machine_specs"] = keep
        else:
            raw.pop("machine_specs", None)
    svc.config_store.save(mutate)
    return {"ok": True, "values": thresholds(svc.config_store.config)}


@router.get("/v1/foundry/telemetry/machine-specs")
async def client_machine_specs(request: Request):
    """For `foundry-client status`: the thresholds (nothing secret)."""
    return {"specs": thresholds(request.app.state.services.config_store.config)}
