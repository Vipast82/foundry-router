"""v0.181.312: recommended machine specs (Roblox game factory plan 9.4). The router holds the
thresholds (Fleet → Setup → Recommended specs, machine_specs.py), the enrollment answers carry
them, the workstation installers and the Setup wizard check the machine (foundry_client/specs.py)
and ask "install anyway" below a minimum on a new install only, `foundry-client status` checks
again, the heartbeat brings the result to Fleet, and the slot installer checks the slot host
(foundry-slot spec-check)."""

import shutil
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_client import specs as S
from foundry_router import __version__
from tests.test_control_center import OP_KEY, cc  # noqa: F401
from tests.test_fleet import _beat
from tests.test_machines import _add, _deployed

ROOT = Path(__file__).resolve().parents[1]
GOOD = {"cores": 16, "ram_gb": 31.1, "disk_free_gb": 400.0, "disk_path": "C:/Foundry",
        "gpus": [{"name": "NVIDIA RTX 4070", "vram_gb": 12.0}],
        "os": {"name": "Windows 11", "supported": True, "text": ""}, "router": "",
        "rtt_ms": None, "link_mbps": 1000}


def _facts(**kw):
    return {**GOOD, **kw}


# ------------------------------------------------------------------------- router

def test_the_router_holds_the_thresholds_and_saves_only_changes(app, client):
    d = client.get("/admin/api/machine-specs").json()
    assert d["values"]["windows_workstation"]["min_cores"] == 6
    assert d["values"]["slot"]["min_disk_gb"] == 160 and d["values"]["max_rtt_ms"] == 5
    assert d["values"] == d["defaults"]
    r = client.post("/admin/api/config/machine_specs",
                    json={"linux_workstation": {"min_ram_gb": 24}, "max_rtt_ms": 8})
    assert r.status_code == 200, r.text
    raw = app.state.services.config_store.raw
    assert raw["machine_specs"] == {"linux_workstation": {"min_ram_gb": 24}, "max_rtt_ms": 8}
    v = client.get("/admin/api/machine-specs").json()["values"]
    # a row saved in part keeps the defaults for its other values (not 0 = not checked)
    assert v["linux_workstation"] == {**d["defaults"]["linux_workstation"], "min_ram_gb": 24}
    from foundry_router.config import AppConfig
    again = AppConfig.model_validate({"machine_specs": raw["machine_specs"]}).machine_specs
    assert again.linux_workstation.min_cores == 4 and again.linux_workstation.rec_disk_gb == 150
    # a change that puts a min above its row's recommended value is refused
    r = client.post("/admin/api/config/machine_specs", json={"windows_workstation": {"min_cores": 10}})
    assert r.status_code == 400 and "rec_cores" in r.text
    # back to the defaults: the key leaves the config file
    assert client.post("/admin/api/config/machine_specs", json=d["defaults"]).status_code == 200
    assert "machine_specs" not in app.state.services.config_store.raw


@pytest.mark.parametrize("body,word", [
    ({"slot": {"min_cores": 8, "rec_cores": 4}}, "rec_cores"),
    ({"windows_workstation": {"cores": 4}}, "takes"),
    ({"gpu": 1}, "unknown"),
    ({"max_rtt_ms": -1}, "invalid"),
])
def test_bad_values_are_refused(client, body, word):
    r = client.post("/admin/api/config/machine_specs", json=body)
    assert r.status_code == 400 and word in r.text


def test_enrollment_answers_carry_the_thresholds(app, client):
    _deployed(app)
    client.post("/admin/api/config/machine_specs", json={"slot": {"min_ram_gb": 18,
                                                                  "rec_ram_gb": 24}})
    code = _add(client).json()["code"]
    e = client.post("/v1/foundry/enroll", json={"code": code}).json()
    assert e["specs"]["slot"]["min_ram_gb"] == 18 and e["specs"]["slot_host_extra"]["min_cores"] == 2
    # a repair read with the slot's own key gets them too
    r = client.get("/v1/foundry/secrets/enrollment", headers={"Authorization": f"Bearer {e['key']}"})
    assert r.status_code == 200 and r.json()["specs"]["slot"]["min_ram_gb"] == 18
    from foundry_router import machines
    src = Path(machines.__file__).read_text(encoding="utf-8")
    assert '"tls": _tls(request), "specs": _specs(svc),\n            "asset_pipeline": ' \
        '_asset_pipeline(svc, project),' in src                      # the workstation answer


def test_the_asset_pipeline_setting_reaches_the_workstation_answer():
    from foundry_router import machines
    svc = SimpleNamespace(automation=SimpleNamespace(deployed=lambda p: docs.get(p)))
    docs = {"a": {"doc": {"settings": {"roblox": {"asset_pipeline": False}}}},
            "b": {"doc": {"settings": {"animaluprising": {"asset_pipeline": False}}}},
            "c": {"doc": {"settings": {}}}}
    assert machines._asset_pipeline(svc, "a") is False and machines._asset_pipeline(svc, "b") is False
    assert machines._asset_pipeline(svc, "c") is True and machines._asset_pipeline(svc, "x") is True
    from foundry_client.workstation import asset_pipeline_on
    assert asset_pipeline_on({"asset_pipeline": True}) and not asset_pipeline_on({})


def test_the_heartbeat_brings_the_result_to_fleet_bounded(app, client, cc):  # noqa: F811
    res = S.check(_facts(disk_free_gb=60.0), None, "windows_workstation")
    res["accepted"] = True
    res["rows"].append({"id": "x" * 99, "label": "<b>" * 30, "have": 7, "level": "boom"})
    _beat(client, "client", "ws-pc", __version__, client_version=__version__,
          specs={**S.report(res), "thresholds": {"secret": 1}})
    rows = client.get("/admin/api/fleet").json()["machines"]
    ws = next(r for r in rows if r["name"] == "ws-pc")
    sp = ws["specs"]
    assert sp["level"] == "red" and sp["accepted"] is True and sp["kind"] == "windows_workstation"
    assert "thresholds" not in sp
    disk = next(r for r in sp["rows"] if r["id"] == "disk")
    assert disk["level"] == "red" and disk["min"] == 100
    odd = sp["rows"][-1]
    assert len(odd["id"]) == 20 and len(odd["label"]) == 40 and odd["level"] == "info"


def test_no_check_yet_shows_nothing_on_fleet_and_odd_rows_do_not_break_it(app, client, cc):  # noqa: F811
    from foundry_router.machine_specs import summary
    assert summary({}) == {} and summary({"level": "ok", "rows": []}) == {}
    assert summary({"level": "red", "rows": {"a": 1}}) == {} and summary({"level": "?"}) == {}
    _beat(client, "client", "ws-new", __version__, client_version=__version__, specs={})
    _beat(client, "client", "ws-odd", __version__, client_version=__version__,
          specs={"level": "red", "rows": 7})
    rows = {r["name"]: r for r in client.get("/admin/api/fleet").json()["machines"]}
    assert not rows["ws-new"].get("specs") and not rows["ws-odd"].get("specs")


def test_the_client_reads_the_thresholds_with_its_relay_key(client, cc):  # noqa: F811
    assert client.get("/v1/foundry/telemetry/machine-specs").status_code == 401
    r = client.get("/v1/foundry/telemetry/machine-specs",
                   headers={"Authorization": f"Bearer {OP_KEY}"})      # an operator (relay) key
    assert r.status_code == 200 and r.json()["specs"]["linux_workstation"]["min_cores"] == 4
    assert set(r.json()) == {"specs"}


def test_the_pages_have_the_controls():
    ui = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    for needle in ('<div class="card" id="ms-card">', "machineSpecsCard();",
                   'api("config/machine_specs", {method: "POST", body: collect()})',
                   "${sys}${fleetSpecs(r.specs)}"):
        assert needle in ui, needle
    page = (ROOT / "foundry_client" / "static" / "client.html").read_text(encoding="utf-8")
    assert 'id="su-specs"' in page and 'id="su-specs-ok"' in page
    assert "specs_ok: !!(so && so.checked)" in page


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_fleet_says_how_old_a_reading_is(tmp_path):
    """v0.181.424"""
    ui = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    cut = [ui[ui.index(f"function {n}("):] for n in ("fleetAgo", "fleetSpecs")]
    f = tmp_path / "t.js"
    f.write_text("const esc = s => String(s ?? '');\n" + "\n".join(x[:x.index("\n}") + 2] for x in cut) + """
const now = Date.now() / 1000, sp = m => fleetSpecs({level: "red", rows: [], ...m}).replace(/<[^>]*>/g, "");
console.log(JSON.stringify([sp({ts: now - 600}), sp({ts: now - 50 * 86400}), sp({ts: now - 7200, failed: "timed out", failed_at: now - 600}), sp({})]));
""", encoding="utf-8")
    out = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == ["below minimum 10 min ago", "below minimum old: 50 days ago",
                                      "below minimum 2 h agolast try failed 10 min ago", "below minimum"]


# ------------------------------------------------------------------------- the check

def test_levels_red_yellow_ok_and_the_ram_slack():
    r = S.check(_facts(), None, "windows_workstation")
    by = {x["id"]: x for x in r["rows"]}
    assert by["ram"]["level"] == "ok"                 # 31.1 GB reported from 32 GB installed
    assert by["cores"]["level"] == "ok" and by["disk"]["level"] == "ok" and r["level"] == "ok"
    r = S.check(_facts(cores=6, ram_gb=15.4, disk_free_gb=99.0), None, "windows_workstation")
    by = {x["id"]: x for x in r["rows"]}
    # 15.4 GB reported from 16 GB installed meets the minimum; under the recommended 32
    assert by["cores"]["level"] == "yellow" and by["ram"]["level"] == "yellow"
    assert S.check(_facts(ram_gb=14.0), None, "windows_workstation")["level"] == "red"
    assert by["disk"]["level"] == "red" and "install drive" in by["disk"]["text"]
    assert "C:/Foundry" not in json.dumps(S.report(r))           # no paths in the heartbeat
    assert r["level"] == "red"
    r = S.check(_facts(ram_gb=12.0), {"windows_workstation": {"min_ram_gb": 8, "rec_ram_gb": 16}},
                "windows_workstation")
    assert {x["id"]: x["level"] for x in r["rows"]}["ram"] == "yellow"


def test_gpu_os_router_and_link_rows():
    r = S.check(_facts(gpus=[], os={"name": "Windows 8", "supported": False,
                                    "text": "Windows 10 or 11"}, router="http://r:11435",
                       rtt_ms=None, link_mbps=100), None, "windows_workstation")
    by = {x["id"]: x for x in r["rows"]}
    assert by["gpu"]["level"] == "yellow" and "DirectX 11" in by["gpu"]["text"]
    assert by["os"]["level"] == "red" and by["router"]["level"] == "yellow"   # no answer: a note
    assert by["link"]["level"] == "yellow"
    r = S.check(_facts(router="http://r", rtt_ms=9.0, gpus=[{"name": "iGPU", "vram_gb": 2.0}]),
                None, "windows_workstation", asset_pipeline=True)
    by = {x["id"]: x for x in r["rows"]}
    assert by["router"]["level"] == "yellow" and by["gpu"]["level"] == "yellow"
    lin = S.check(_facts(gpus=[], os={"name": "Debian 13", "supported": True}), None,
                  "linux_workstation")
    assert {x["id"]: x["level"] for x in lin["rows"]}["gpu"] == "info"


def test_a_row_sent_in_part_keeps_the_defaults():
    th = S.thresholds_of({"linux_workstation": {"min_ram_gb": 24}, "max_rtt_ms": 9, "x": None})
    assert th["linux_workstation"] == {**S.DEFAULTS["linux_workstation"], "min_ram_gb": 24}
    assert th["max_rtt_ms"] == 9 and S.DEFAULTS["linux_workstation"]["min_ram_gb"] == 16
    from foundry_router.config import SPEC_ROW_DEFAULTS, MachineSpecsConfig
    full = MachineSpecsConfig().model_dump()
    for k in SPEC_ROW_DEFAULTS:                      # the client's copy matches the router's
        assert S.DEFAULTS[k] == full[k], k
    assert S.DEFAULTS["max_rtt_ms"] == full["max_rtt_ms"]


def test_hand_edited_and_odd_values_never_break_the_router():
    from foundry_router.config import MachineSpecsConfig
    from foundry_router.machine_specs import summary
    m = MachineSpecsConfig.model_validate({"slot": {"min_ram_gb": 24},
                                           "linux_workstation": {"rec_cores": 2}})
    assert m.slot.min_ram_gb == 24 and m.slot.rec_ram_gb == 24        # rec follows the min
    assert m.linux_workstation.rec_cores == 2 and m.linux_workstation.min_cores == 2
    sp = summary({"level": "red", "ts": float("nan"),
                  "rows": [{"id": "a", "level": "red", "min": float("inf"), "rec": 3}]})
    assert sp["ts"] is None and sp["rows"][0]["min"] is None and sp["rows"][0]["rec"] == 3


def test_status_keeps_the_vram_note_and_reads_the_install_drive(tmp_path, monkeypatch):
    monkeypatch.setattr(S._plat, "is_windows", lambda *a: True)   # a Windows workstation's rows
    seen = []
    monkeypatch.setattr(S, "measure", lambda root, router: seen.append(root) or
                        _facts(gpus=[{"name": "iGPU", "vram_gb": 2.0}]))
    r = S.recheck(None, "", cfg_dir=tmp_path, root="D:/Foundry")
    assert seen == ["D:/Foundry"]                     # no earlier result: the install folder
    S.save({**r, "asset_pipeline": True}, tmp_path)
    r = S.recheck(None, "", cfg_dir=tmp_path)
    assert {x["id"]: x["level"] for x in r["rows"]}["gpu"] == "yellow"
    # Ctrl-C at the question is a no
    def ctrl_c(q):
        raise KeyboardInterrupt
    assert S.run_check(None, "C:/x", facts=_facts(disk_free_gb=1.0), cfg_dir=tmp_path,
                       say=lambda x: None, interactive=True, ask=ctrl_c) == 3


def test_two_saves_at_once_both_land(tmp_path):
    import threading
    errs = []

    def one(i):
        try:
            for _ in range(20):
                S.save({"level": "ok", "i": i}, tmp_path)
        except Exception as e:                         # noqa: BLE001
            errs.append(e)
    ts = [threading.Thread(target=one, args=(i,)) for i in range(3)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errs and S.load(tmp_path)["level"] == "ok" and not list(tmp_path.glob("*.tmp"))


def test_cores_gpus_and_the_round_trip(monkeypatch):
    if S._plat.is_windows():
        assert S.cores({"cores": 8}) == 8 and S.cores({}) == (S.os.cpu_count() or 0)
        assert S.in_container() is False
    win = {"gpus": [{"name": "NVIDIA GeForce RTX 4070", "ram": 12 * S.GB},
                    {"name": "Microsoft Hyper-V Video", "ram": 0},
                    {"name": "AMD Radeon(TM) Graphics", "ram": 512 * 1024 ** 2}]}
    monkeypatch.setattr(S._plat, "is_windows", lambda *a: True)
    g = S.gpus(run=lambda argv, timeout=10: "", win=win)
    assert [x["name"] for x in g] == ["NVIDIA GeForce RTX 4070", "AMD Radeon(TM) Graphics"]
    assert g[0]["vram_gb"] == 12.0                   # the driver's size, not AdapterRAM's 4 GB cap
    assert S.link_mbps({"links": [10_000_000_000, 0]}) == 10000
    monkeypatch.setattr(S._plat, "is_windows", lambda *a: False)

    def fake(argv, timeout=10):
        if argv[0] == "nvidia-smi":
            return "NVIDIA GeForce RTX 3050, 6144\n"
        return "01:00.0 VGA compatible controller: NVIDIA Corporation GA107 [GeForce RTX 3050]\n"
    assert S.gpus(run=fake) == [{"name": "NVIDIA GeForce RTX 3050", "vram_gb": 6.0}]  # once
    tries = []

    def refused(url):
        tries.append(url)
        raise OSError("refused")
    assert S.router_rtt("https://r:1", opener=refused) is None and len(tries) == 1


def test_run_check_asks_on_red_and_saves_the_answer(tmp_path):
    low = _facts(disk_free_gb=10.0)
    said = []
    assert S.run_check(None, "C:/x", facts=low, cfg_dir=tmp_path, say=said.append) == 3
    assert S.load(tmp_path)["accepted"] is False and any("--install-anyway" in s for s in said)
    assert S.run_check(None, "C:/x", facts=low, cfg_dir=tmp_path, say=said.append,
                       interactive=True, ask=lambda q: "yes") == 0
    assert S.load(tmp_path)["accepted"] is True
    assert S.run_check(None, "C:/x", facts=low, cfg_dir=tmp_path, say=said.append,
                       interactive=True, ask=lambda q: "no") == 3
    assert S.run_check(None, "C:/x", facts=low, cfg_dir=tmp_path, say=said.append, accept=True) == 0
    assert S.run_check(None, "C:/x", facts=_facts(), cfg_dir=tmp_path, say=said.append) == 0
    assert S.load(tmp_path)["accepted"] is False                      # nothing to accept
    assert any("New code" in x for x in said)        # the code is spent: the stop says so
    # a machine in service: never stops, and nobody accepted anything
    said.clear()
    assert S.run_check(None, "C:/x", facts=low, cfg_dir=tmp_path, say=said.append,
                       warn_only=True, interactive=True, ask=lambda q: 1 / 0) == 0
    assert S.load(tmp_path)["accepted"] is False and any("warning only" in x for x in said)


def test_status_rechecks_and_keeps_the_acceptance(tmp_path, monkeypatch):
    monkeypatch.setattr(S._plat, "is_windows", lambda *a: True)   # windows_workstation's limits
    low = _facts(disk_free_gb=10.0)
    S.run_check(None, "C:/x", facts=low, cfg_dir=tmp_path, say=lambda s: None, accept=True)
    r = S.recheck({"windows_workstation": {"min_disk_gb": 5}}, "", cfg_dir=tmp_path, facts=low)
    assert r["level"] != "red" and r["accepted"] is False
    S.run_check(None, "C:/x", facts=low, cfg_dir=tmp_path, say=lambda s: None, accept=True)
    r = S.recheck({}, "", cfg_dir=tmp_path, facts=low)
    assert r["level"] == "red" and r["accepted"] is True and r["root"] == "C:/Foundry"
    assert set(S.report(r)) == {"level", "kind", "ts", "accepted", "rows"}


def test_the_workstation_spec_check_command(tmp_path, monkeypatch, capsys):
    from foundry_client import workstation as W
    enr = tmp_path / "enr.json"
    enr.write_text(json.dumps({"specs": {"windows_workstation": {"min_disk_gb": 500},
                                         "linux_workstation": {"min_disk_gb": 500}},
                               "router_http": ""}), encoding="utf-8")
    monkeypatch.setattr(S, "measure", lambda root, router: _facts(disk_free_gb=100.0))
    monkeypatch.setattr(S, "result_path", lambda cfg_dir=None: tmp_path / "specs.json")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    assert W.main(["spec-check", "--enrollment", str(enr), "--root", "C:/x", "--no-ask"]) == 3
    assert W.main(["spec-check", "--enrollment", str(enr), "--root", "C:/x", "--warn-only",
                   "--no-ask"]) == 0
    assert "warning only" in capsys.readouterr().out
    assert S.load()["accepted"] is False
    assert W.main(["spec-check", "--enrollment", str(enr), "--root", "C:/x",
                   "--install-anyway", "--no-ask"]) == 0
    assert S.load()["accepted"] is True
    capsys.readouterr()
    assert W.main(["spec-check", "--enrollment", str(enr), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["level"] == "red"


def test_the_heartbeat_payload_has_the_saved_result(monkeypatch):
    from foundry_client import relay
    monkeypatch.setattr(S, "load", lambda cfg_dir=None: {"level": "yellow", "kind": "k", "ts": 1,
                                                         "accepted": False, "rows": [],
                                                         "thresholds": {}, "root": "C:/x"})
    assert relay._saved_specs() == {"level": "yellow", "kind": "k", "ts": 1, "accepted": False,
                                    "rows": []}


def test_the_status_command_and_the_api_route_are_wired():
    main = (ROOT / "foundry_client" / "__main__.py").read_text(encoding="utf-8")
    assert 'sp = _api(cfg, "/api/specs?fresh=true", timeout=60)' in main
    api = (ROOT / "foundry_client" / "api.py").read_text(encoding="utf-8")
    assert '@app.get("/api/specs")' in api and "specs.recheck(th," in api
    rl = (ROOT / "foundry_client" / "relay.py").read_text(encoding="utf-8")
    assert '"/v1/foundry/telemetry/machine-specs"' in rl and '"specs": _saved_specs(),' in rl


# ------------------------------------------------------------------------- the wizard

def test_the_wizard_asks_for_install_anyway_on_a_new_install(tmp_path):
    from foundry_client import setup_api as SA
    cfg = tmp_path / "cfg" / "client.toml"
    cfg.parent.mkdir(parents=True)
    svc = SA.SetupService(SimpleNamespace(cfg={}), cfg_path=cfg,
                          runner_factory=lambda: SimpleNamespace(os="windows"), background=False)
    (svc.dir()).mkdir(parents=True)
    (svc.dir() / SA.ENROLMENT_FILE).write_text(json.dumps(
        {"project": "p", "root": "C:/F", "fresh": True,
         "specs": {"windows_workstation": {"min_disk_gb": 999}}}), encoding="utf-8")
    d = svc.specs(facts=_facts())
    assert d["level"] == "red" and d["must_accept"] is True
    with pytest.raises(SA.SetupError) as ei:
        svc.start_setup([], True)
    assert ei.value.status == 409 and ei.value.extra.get("specs_needed")
    # an enrolment that is not fresh (a machine already set up): a warning only
    (svc.dir() / SA.ENROLMENT_FILE).write_text(json.dumps(
        {"project": "p", "root": "C:/F", "fresh": False,
         "specs": {"windows_workstation": {"min_disk_gb": 999}}}), encoding="utf-8")
    assert svc.specs(facts=_facts())["must_accept"] is False


def test_install_pressed_before_the_check_came_back_checks_first(tmp_path, monkeypatch):
    from foundry_client import setup_api as SA
    cfg = tmp_path / "cfg" / "client.toml"
    cfg.parent.mkdir(parents=True)
    svc = SA.SetupService(SimpleNamespace(cfg={}), cfg_path=cfg,
                          runner_factory=lambda: SimpleNamespace(os="windows"), background=False)
    svc.dir().mkdir(parents=True)
    (svc.dir() / SA.ENROLMENT_FILE).write_text(json.dumps(
        {"project": "p", "root": "C:/F", "fresh": True,
         "specs": {"windows_workstation": {"min_disk_gb": 999}}}), encoding="utf-8")
    measured = []
    monkeypatch.setattr(S, "measure", lambda root, router: measured.append(root) or _facts())
    assert not S.load(cfg.parent)
    with pytest.raises(SA.SetupError) as ei:
        svc.start_setup([], True)
    assert ei.value.extra.get("specs_needed") and measured == ["C:/F"]


# ------------------------------------------------------------------------- installers

def test_the_installers_check_before_the_tools_and_only_warn_on_a_repair():
    ps1 = (ROOT / "install" / "workstation.ps1").read_text(encoding="utf-8")
    assert "[switch]$InstallAnyway," in ps1
    start = ps1.index('Say "recommended specs"')
    block = ps1[start:ps1.index("Push-Location $app", start)]
    assert 'if ($inService) { $sargs += "--warn-only" }' in block
    # in service is read from the machine itself, so a re-enrolment (-Reenrol) only warns too
    assert "$inService = $true\n        if (-not $Reenrol) { $enrolled = $chk | ConvertFrom-Json }" in ps1
    assert 'if ($InstallAnyway) { $sargs += "--install-anyway" }' in block
    assert ps1.index('Say "recommended specs"') < ps1.index('Say "4/5 the tools')
    sh = (ROOT / "install" / "workstation.sh").read_text(encoding="utf-8")
    start = sh.index('bold "recommended specs"')
    block = sh[start:sh.index("# keys -> the secret store", start)]
    assert '[ "$IN_SERVICE" = 1 ] && SPEC_ARGS+=(--warn-only)' in block
    assert '[ "$HAVE_TTY" = 1 ] || SPEC_ARGS+=(--no-ask)' in block
    assert "IN_SERVICE=1" in sh and 'if [ "$MODE" = enrol ]; then\n            ENROLLED_TXT=""' in sh
    assert '[ "$INSTALL_ANYWAY" = 1 ] && SPEC_ARGS+=(--install-anyway)' in block
    assert "--install-anyway) INSTALL_ANYWAY=1; shift ;;" in sh


def test_the_slot_installers_check_the_host():
    fs = (ROOT / "contrib" / "studio-slot" / "proxmox" / "foundry-slot.sh").read_text(encoding="utf-8")
    assert fs.index('if [ "$CMD" = spec-check ]; then') < fs.index("exec runuser -u")
    sh = (ROOT / "contrib" / "studio-slot" / "proxmox" / "setup-host.sh").read_text(encoding="utf-8")
    block = sh[sh.index("py specs-file"):sh.index('bold "4/6 ssh access')]
    assert 'if [ "$SPEC_IN_SERVICE" = 1 ] || [ "$INSTALL_ANYWAY" = 1 ]; then' in block  # in service
    assert 'if [ -f "$ROOT/slot.env" ]; then SPEC_IN_SERVICE=1; else' in block
    assert "spec-check --slots \"$SPEC_N\"" in block and '"${SPEC_NEW[@]}"' in block
    assert "O_NOFOLLOW" in sh[sh.index('elif cmd == "specs-file"'):]
    lxc = (ROOT / "contrib" / "studio-slot" / "proxmox" / "create-slot-lxc.sh").read_text(encoding="utf-8")
    assert 'args=(--router "$ROUTER" --code-stdin "${ANYWAY[@]}")' in lxc   # only when answered yes
    assert 'ANYWAY=(--install-anyway)' in lxc
    assert 'SPEC_YES || SPEC_YES=""' in sh                           # EOF at the question
    assert 'rm -f "$BASE/specs.json" "$BASE/specs-result.json"' in sh
    assert lxc.index('LOW=""') < lxc.index('bold "checking the router"')
    assert '-ge $((CORES + H_CORES))' in lxc          # the node's own share (v0.181.337: the
    assert 'H_CORES=2' in lxc                         # router's value when the command passes it)


@pytest.mark.parametrize("new", ["0", "1"])
def test_the_slot_host_check_runs(tmp_path, new):
    fs = (ROOT / "contrib" / "studio-slot" / "proxmox" / "foundry-slot.sh").read_text(encoding="utf-8")
    body = re.search(r"python3 - <<'PY'\n(.*?)\nPY\n", fs, re.S).group(1)
    script = tmp_path / "spec.py"
    script.write_text(body, encoding="utf-8")
    (tmp_path / "specs.json").write_text(json.dumps({"slot": {"min_cores": 1, "rec_cores": 1,
                                                              "min_ram_gb": 0, "rec_ram_gb": 0,
                                                              "min_disk_gb": 0, "rec_disk_gb": 0},
                                                     "slot_host_extra": {}}), encoding="utf-8")
    env = {"SPEC_N": "2", "SPEC_FILE": str(tmp_path / "specs.json"), "SPEC_DISK": str(tmp_path),
           "SPEC_OUT": str(tmp_path / "out.json"), "SPEC_AS_JSON": "1", "SPEC_NEW": new,
           "SYSTEMROOT": __import__("os").environ.get("SYSTEMROOT", ""),
           "PATH": __import__("os").environ.get("PATH", "")}
    r = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, env=env,
                       timeout=60)
    assert r.returncode in (0, 4), r.stderr
    out = json.loads(r.stdout)
    assert out["kind"] == "slot_host" and out["slots"] == 2
    by = {x["id"]: x for x in out["rows"]}
    if not out["container"]:
        assert by["cores"]["min"] == 2 * 1 + 2           # two slots plus the host's share
    assert by["disk"]["label"] == "Disk size"            # the disk's size, not what is free
    assert by["free"]["min"] == (40 if new == "1" else None)
    assert json.loads((tmp_path / "out.json").read_text(encoding="utf-8")) == out
    assert not list(tmp_path.glob("*.tmp"))
    assert time.time() - out["ts"] < 120
