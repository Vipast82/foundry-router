"""v0.181.337 (gap audit release 3, the router's side): Access → Machines shows each slot's
owner and what it does now (free, idle, bound, gate running, reseeding, error); Assign to and
Force move name the owners (D22); Fleet shows "needs sign-in" and the slot host's spec check;
the slot installer's command carries the router's recommended specs when they were changed."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from foundry_router import fleet as F
from foundry_router import machines as M
from foundry_router import slot_pool as SP
from tests.test_slot_pool_v307 import _inline, _slot, _svc  # noqa: F401  (_inline is autouse)

ROOT = Path(__file__).resolve().parents[1]
UI = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")


def _beat(svc, project, **detail):
    svc.control.heartbeat({"source": {"id": "coordinator:ws", "kind": "coordinator",
                                      "version": "0.181.337"},
                           "contract": "foundry.cc.v1", "coordinator_version": "0.181.337",
                           "features": ["slot_pool"], "projects": [project], **detail},
                          {"client_id": "coord", "projects": []})


def test_the_slot_pool_names_owners_and_what_uses_the_slot(app, client):
    svc = _slot(app, client)
    v = client.get("/admin/api/slot-pool").json()
    row = next(x for x in v["slots"] if x["name"] == "slot-2")
    assert row["use"] == "" and "owner" in row and "to_owner" in row
    assert set(v["owners"]) == set(v["projects"])
    _beat(svc, "animaluprising", slot_use={"animaluprising": {"slot-2": "gate"}})
    row = next(x for x in client.get("/admin/api/slot-pool").json()["slots"]
               if x["name"] == "slot-2")
    assert row["use"] == "gate"
    _beat(svc, "animaluprising", slot_use={"animaluprising": {"slot-2": "bound"}})
    assert SP.slot_use(svc, "animaluprising", "slot-2") == "bound"
    assert SP.slot_use(svc, "", "slot-2") == ""


def test_a_users_own_slot_view_never_carries_the_owner_fields(app, client):
    from foundry_router import my_slots
    svc = _slot(app, client)
    m = svc.machines.get("slot-2")
    view = my_slots._slot_view(svc, m, ["animaluprising"])
    assert "owner" not in view and "to_owner" not in view and "use" not in view


def test_the_machines_page_shows_owner_state_and_names_owners_on_force():
    for s in ('pill("gate running", "warn")', 'pill("bound to a track")', 'pill("free")',
              'owner: ${esc(p.owner)}', "(pool.owners || {})[x]",
              "${m0.project || \"-\"} (${p.owner || \"?\"}) to ${to} (${p.to_owner || \"?\"})",
              "The slot host's lock and gate markers still hold the reseed until they clear"):
        assert s in UI, s


def test_fleet_shows_needs_signin_and_the_slot_host_check(app, client):
    svc = _slot(app, client)
    spec = {"level": "yellow", "ts": 5.0,
            "rows": [{"label": "RAM", "have": "16 GB", "level": "yellow", "text": "under"}]}
    _beat(svc, "animaluprising", tracks={"animaluprising": {"slots": {"slot-2": {
        "specs": spec, "account": "needs sign-in"}}}})
    rows = client.get(F.A).json()
    rows = rows.get("machines") or rows.get("rows") or rows
    r = next(x for x in rows if x.get("slot") == "slot-2")
    assert r["needs_signin"] is True
    assert r["specs"]["level"] == "yellow" and r["specs"]["kind"] == "slot_host"
    assert 'needs sign-in</span>' in UI and "r.needs_signin" in UI


def test_fleet_reads_a_pending_signin_from_the_router_row(app, client):
    svc = _slot(app, client)
    svc.machines.db.execute("UPDATE machines SET signin_id=?, signin_ok='' WHERE name=?",
                            ("s-1", "slot-2"))
    assert SP.pending(svc.machines.get("slot-2"))
    rows = client.get(F.A).json()
    rows = rows.get("machines") or rows.get("rows") or rows
    assert next(x for x in rows if x.get("slot") == "slot-2")["needs_signin"] is True


def _req(app):
    return SimpleNamespace(app=app, headers={"host": "192.168.0.10:11435"})


def test_the_slot_installer_command_carries_changed_specs_only(app):
    assert M._slot_spec_args(_req(app)) == ""      # defaults: the command is unchanged
    svc = app.state.services

    def mutate(raw):
        raw["machine_specs"] = {"slot": {"min_cores": 8, "rec_cores": 8, "min_ram_gb": 24,
                                         "rec_ram_gb": 32},
                                "slot_host_extra": {"min_cores": 4, "rec_cores": 4}}
    svc.config_store.save(mutate)
    args = M._slot_spec_args(_req(app))
    assert args == " --min-cores 8 --min-ram-gb 24 --rec-ram-gb 32 --host-cores 4"
    cmds = M._install_commands(_req(app), {"kind": "slot"}, "CODE")
    assert cmds["proxmox_host"].endswith("bash create-slot-lxc.sh" + args)


def test_create_slot_lxc_takes_the_specs_and_refuses_bad_values():
    import subprocess
    from tests.coordinator.test_slot_push_v329 import _bash
    lxc = ROOT / "contrib" / "studio-slot" / "proxmox" / "create-slot-lxc.sh"
    text = lxc.read_text(encoding="utf-8")
    assert "S_CORES=6 S_RAM=16 S_DISK=160 S_RAM_REC=20 H_CORES=2 H_RAM=4" in text
    assert '[ "$CORES" -ge "$S_CORES" ]' in text and "$((S_RAM * 1024))" in text
    head = text[:text.index('[ "$(id -u)" = 0 ]')] + "\necho \"$S_CORES $S_RAM $H_CORES\"\n"
    bash = _bash()
    r = subprocess.run([bash, "-c", head, "x", "--min-cores", "8", "--host-cores", "3"],
                       capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.strip().endswith("8 16 3"), r.stdout + r.stderr
    for bad in (["--min-cores", "8x"], ["--min-cores"], ["--other", "1"],
                ["--min-ram-gb", "123456"], ["--min-cores", "08"]):
        r = subprocess.run([bash, "-c", head, "x", *bad], capture_output=True, text=True)
        assert r.returncode == 2, bad
