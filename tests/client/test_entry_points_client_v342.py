"""v0.181.342 (gap audit item 35): the client's specs route and `status` command through their
entry points: `foundry-client status` (main(["status"])) talks to the client's real API app
(api.create_app) in process, and GET /api/specs runs the check again with the router's
thresholds read through the relay."""
from fastapi.testclient import TestClient

from foundry_client import __main__ as cli
from foundry_client import api, config, relay, specs
from tests.client.test_client_w5 import cfg  # noqa: F401
from tests.client.test_client_w5 import mk

TOK = "t" * 40
ROWS = {"level": "yellow", "accepted": False, "rows": [
    {"id": "ram", "label": "RAM", "have": "16 GB", "min": "16 GB", "rec": "32 GB", "level": "yellow"}]}


class Relay:
    """The router's answer is made up; the check itself is the real relay's (v0.181.424)."""
    measure_specs = relay.Relay.measure_specs

    def __init__(self, mgr):
        self.asked, self.mgr = 0, mgr

    def machine_specs(self):
        self.asked += 1
        return {"windows_workstation": {"ram_gb": [16, 32]}}


def _app(m):
    return TestClient(api.create_app(m, TOK), base_url="http://127.0.0.1")


def test_the_specs_route_reads_the_saved_check_or_runs_it_again(cfg, monkeypatch):  # noqa: F811
    m = mk(cfg)
    m.relay = Relay(m)
    seen = {}
    monkeypatch.setattr(specs, "load", lambda cfg_dir=None: {"level": "ok", "saved": True})

    def recheck(th, router, cfg_dir=None, facts=None, root=""):
        seen.update(th=th, router=router, root=root)
        return ROWS
    monkeypatch.setattr(specs, "recheck", recheck)
    c = _app(m)
    h = {"X-Client-Token": TOK}
    assert c.get("/api/specs", headers=h).json() == {"level": "ok", "saved": True}
    assert m.relay.asked == 0                                # the saved result, nothing asked
    assert c.get("/api/specs?fresh=true", headers=h).json() == ROWS
    assert m.relay.asked == 1 and seen["th"] == {"windows_workstation": {"ram_gb": [16, 32]}}
    assert seen["router"] == str(cfg["client"].get("backend_url") or "")
    assert c.get("/api/specs").status_code in (401, 403)      # the client token is needed


def test_status_prints_components_router_and_specs(cfg, monkeypatch, capsys):  # noqa: F811
    m = mk(cfg)
    m.relay = Relay(m)
    config.save(cfg)
    monkeypatch.setattr(specs, "recheck", lambda *a, **k: ROWS)
    monkeypatch.setattr(cli, "_slot_ssh_line", lambda cfg: "not set up")
    c = _app(m)
    calls = []

    def via_app(cfg_, path, method="GET", body=None, timeout=10):
        calls.append(path)
        r = c.request(method, path, headers={"X-Client-Token": TOK}, json=body)
        assert r.status_code == 200, (path, r.text)
        return r.json()
    monkeypatch.setattr(cli, "_api", via_app)
    code = cli.main(["status"])
    out = capsys.readouterr().out
    assert calls == ["/api/status", "/api/specs?fresh=true"]
    assert "Autostart" in out and "Foundry router" in out and "Slot ssh" in out
    assert "Recommended specs    yellow" in out and "RAM" in out
    st = c.get("/api/status", headers={"X-Client-Token": TOK}).json()
    for comp in st["components"]:
        assert comp["label"] in out
    assert code == (0 if st["overall"] == "ok" else 1)


def test_status_says_when_the_specs_cannot_be_checked(cfg, monkeypatch, capsys):  # noqa: F811
    m = mk(cfg)
    config.save(cfg)
    monkeypatch.setattr(cli, "_slot_ssh_line", lambda cfg: "not set up")
    c = _app(m)

    def via_app(cfg_, path, method="GET", body=None, timeout=10):
        if path.startswith("/api/specs"):
            raise OSError("timed out")
        return c.get(path, headers={"X-Client-Token": TOK}).json()
    monkeypatch.setattr(cli, "_api", via_app)
    cli.main(["status"])
    assert "Recommended specs    not checked" in capsys.readouterr().out
