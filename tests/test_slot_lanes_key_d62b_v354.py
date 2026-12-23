"""v0.181.354 (D62 part 2, Contract 1): a Windows slot's lanes key made again with its slot key.

`python -P -m foundry_client.slot_lanes_key` (account-setup.ps1 runs it as the slot's admin after
a change of user) runs here as a real process against the real router app, served by uvicorn on
this PC's loopback: over http, and over https with the router's own self-signed certificate
pinned by its fingerprint (slot.env's FOUNDRY_TLS_FINGERPRINT, or slot.json's when slot.env names
no router). It writes the lanes key to a new file and never prints a key; a wrong or missing
fingerprint, a refused slot key, an answer that is not a client key and a router that does not
answer write nothing. A small stand-in server gives the answers the router never gives."""
import http.server
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from foundry_router import tls
from foundry_router.client_keys import hash_key
from tests.test_machines_install import _add_slot, _deployed

ROOT = Path(__file__).resolve().parents[1]
READY = "/v1/foundry/secrets/ready"
BUNDLE = "/v1/foundry/secrets/bundle?project=animaluprising&slot=slot-2"
KEY_RX = re.compile(r"^[A-Za-z0-9_-]{20,200}$")


def _port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture()
def served(app, client, tmp_path):
    """The router app (already started by the test client) on loopback: http and https."""
    import uvicorn
    cert, key, fp = tls.ensure_cert(tmp_path / "tls")
    servers = []
    ports = {}
    for name, extra in (("http", {}), ("https", {"ssl_certfile": str(cert), "ssl_keyfile": str(key)})):
        port = _port()
        srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                            lifespan="off", **extra))
        th = threading.Thread(target=srv.run, daemon=True)
        th.start()
        t0 = time.time()
        while not srv.started and time.time() - t0 < 20:
            time.sleep(0.05)
        assert srv.started
        servers.append((srv, th))
        ports[name] = port
    yield {"http": f"http://127.0.0.1:{ports['http']}", "https": f"https://127.0.0.1:{ports['https']}",
           "fp": fp}
    for srv, th in servers:
        srv.should_exit = True
    for srv, th in servers:
        th.join(timeout=10)


def _windows_slot(app, client):
    """An enrolled Windows slot-2 with lanes account slotlanes -> its slot key (test value)."""
    _deployed(app)
    code = _add_slot(client, os="windows", ssh_user="slotadmin").json()["code"]
    key = client.post("/v1/foundry/enroll", json={"code": code}).json()["key"]
    r = client.post(READY, headers={"Authorization": "Bearer " + key},
                    json={"studio_gate": False, "lanes_user": "slotlanes"})
    assert r.status_code == 200, r.text
    return key


def _slot_root(tmp_path, key, url="", fp="", slot_json=None, name="studio-slot"):
    root = tmp_path / name
    root.mkdir()
    env = "FOUNDRY_SLOT=slot-2\nFOUNDRY_PROJECT=animaluprising\nLANES_USER=slotlanes\n"
    if url:
        # the installer's form: one KEY=value a line, CRLF possible; the last line of a key wins
        env += f"FOUNDRY_URL=http://127.0.0.1:1\r\nFOUNDRY_URL={url}\r\n"
    if fp:
        env += f'FOUNDRY_TLS_FINGERPRINT="{fp}"\n'
    (root / "slot.env").write_text(env, encoding="utf-8")
    if slot_json is not None:
        (root / "slot.json").write_text("﻿" + json.dumps(slot_json), encoding="utf-8")
    if key is not None:
        (root / "slot-key.txt").write_text(key + "\r\n", encoding="utf-8")
    return root


def _run(root, out, *extra):
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8"}
    return subprocess.run([sys.executable, "-P", "-m", "foundry_client.slot_lanes_key", "--out",
                           str(out), "--slot-root", str(root), *extra], capture_output=True,
                          text=True, encoding="utf-8", timeout=120, env=env, cwd=str(out.parent))


def _lanes_client(app):
    return {c.name: c for c in app.state.services.config_store.config.clients}.get("slot-2-lanes")


def test_the_lanes_key_is_made_again_over_http(app, client, served, tmp_path):
    key = _windows_slot(app, client)
    root = _slot_root(tmp_path, key, url=served["http"])
    out = tmp_path / "stage" / "lanes-key.txt"
    out.parent.mkdir()
    r = _run(root, out)
    assert r.returncode == 0, r.stdout + r.stderr
    lk = out.read_text(encoding="utf-8")
    assert KEY_RX.match(lk) and "\n" not in lk
    assert r.stdout.strip() == "slot_lanes_key: a new lanes key written (slot-2-lanes for slotlanes)"
    # neither key is printed
    assert lk not in r.stdout + r.stderr and key not in r.stdout + r.stderr
    # the router keeps its hash; the key pulls the slot's bundle, and only that
    c = _lanes_client(app)
    assert c is not None and c.enabled and c.key_hash == hash_key(lk)
    assert client.get(BUNDLE, headers={"Authorization": "Bearer " + lk}).status_code == 200
    assert client.post(READY, headers={"Authorization": "Bearer " + lk},
                       json={"lanes_user": "slotlanes"}).status_code == 403
    # a second run never writes over the file that is there (nothing asked of the router)
    r = _run(root, out)
    assert r.returncode == 2 and "is there already: nothing written" in r.stderr, r.stderr
    assert out.read_text(encoding="utf-8") == lk and _lanes_client(app).key_hash == hash_key(lk)


def test_https_pins_the_routers_certificate(app, client, served, tmp_path):
    key = _windows_slot(app, client)
    # the fingerprint as the router shows it (AB:CD:...), pinned: a new key, the old one ends
    root = _slot_root(tmp_path, key, url=served["https"], fp=served["fp"])
    first = tmp_path / "a.txt"
    r = _run(root, first)
    assert r.returncode == 0, r.stdout + r.stderr
    k1 = first.read_text(encoding="utf-8")
    second = tmp_path / "b.txt"
    r = _run(root, second)
    assert r.returncode == 0, r.stdout + r.stderr
    k2 = second.read_text(encoding="utf-8")
    assert k1 != k2 and _lanes_client(app).key_hash == hash_key(k2)
    assert client.get(BUNDLE, headers={"Authorization": "Bearer " + k1}).status_code in (401, 403)
    # another certificate's fingerprint: refused before any request, nothing written
    bad = served["fp"][:-2] + ("00" if not served["fp"].endswith("00") else "11")
    root2 = _slot_root(tmp_path, key, url=served["https"], fp=bad, name="other")
    out = tmp_path / "c.txt"
    r = _run(root2, out)
    assert r.returncode == 1 and "does not match FOUNDRY_TLS_FINGERPRINT" in r.stderr, r.stderr
    assert not out.exists() and _lanes_client(app).key_hash == hash_key(k2)
    # https without a fingerprint: this machine's normal check, which a self-signed one fails
    # (never a key over an unchecked certificate)
    root3 = _slot_root(tmp_path, key, url=served["https"], name="nofp")
    r = _run(root3, out)
    assert r.returncode == 1 and "CERTIFICATE_VERIFY_FAILED" in r.stderr, r.stderr
    assert not out.exists() and _lanes_client(app).key_hash == hash_key(k2)


def test_slot_json_names_the_router_when_slot_env_does_not(app, client, served, tmp_path):
    key = _windows_slot(app, client)
    root = _slot_root(tmp_path, key, slot_json={"router": served["https"],
                                                "fingerprint": served["fp"], "slot": "slot-2"})
    out = tmp_path / "k.txt"
    r = _run(root, out)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _lanes_client(app).key_hash == hash_key(out.read_text(encoding="utf-8"))
    # slot.env's router wins, with slot.env's fingerprint (never one from each file)
    root2 = _slot_root(tmp_path, key, url=served["https"], name="mixed",
                       slot_json={"router": served["https"], "fingerprint": served["fp"]})
    r = _run(root2, tmp_path / "k2.txt")
    assert r.returncode == 1 and "CERTIFICATE_VERIFY_FAILED" in r.stderr, r.stderr


def test_a_refused_or_missing_slot_key_writes_nothing(app, client, served, tmp_path):
    key = _windows_slot(app, client)
    # a key the router does not know (the old value after a move): refused
    root = _slot_root(tmp_path, "fnd_" + "x" * 43, url=served["http"])
    out = tmp_path / "k.txt"
    r = _run(root, out)
    assert r.returncode == 1 and r.stderr.startswith("slot_lanes_key: the router gave no lanes key: "), r.stderr
    assert not out.exists() and _lanes_client(app) is None
    # no slot key file, or one that is not a key: not configured
    root2 = _slot_root(tmp_path, None, url=served["http"], name="nokey")
    r = _run(root2, out)
    assert r.returncode == 2 and "no slot key in" in r.stderr and not out.exists()
    (root2 / "slot-key.txt").write_text("not a key\n", encoding="utf-8")
    r = _run(root2, out)
    assert r.returncode == 2 and "does not hold a client key" in r.stderr and not out.exists()
    # --key-file in its place
    kf = tmp_path / "elsewhere.txt"
    kf.write_text(key, encoding="utf-8")
    r = _run(root2, out, "--key-file", str(kf))
    assert r.returncode == 0 and _lanes_client(app).key_hash == hash_key(out.read_text(encoding="utf-8"))
    # no router at all
    root3 = tmp_path / "bare"
    root3.mkdir()
    (root3 / "slot-key.txt").write_text(key, encoding="utf-8")
    r = _run(root3, tmp_path / "z.txt")
    assert r.returncode == 2 and "names no router (FOUNDRY_URL)" in r.stderr


class _Fake(http.server.BaseHTTPRequestHandler):
    answer = (200, {"key": "not a key!"})
    seen = []

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        _Fake.seen.append((self.path, self.headers.get("Authorization"), self.rfile.read(n)))
        st, body = _Fake.answer
        raw = json.dumps(body).encode()
        self.send_response(st)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass


def test_answers_that_are_not_a_client_key_write_nothing(tmp_path):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Fake)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/base/"
        slot_key = "fnd_testslot354_value_000000000"
        root = _slot_root(tmp_path, slot_key, url=url)
        out = tmp_path / "k.txt"
        for answer in ((200, {"key": "not a key!"}), (200, {"key": "short"}), (200, {}),
                       (200, {"key": "a" * 201}), (200, ["x"])):
            _Fake.answer = answer
            r = _run(root, out)
            assert r.returncode == 1 and "is not a client key: nothing written" in r.stderr, (answer, r.stderr)
            assert not out.exists()
        # the request: POST <path>/v1/foundry/secrets/lanes-key, the slot key as the bearer
        path, auth, body = _Fake.seen[-1]
        assert path == "/base/v1/foundry/secrets/lanes-key" and auth == "Bearer " + slot_key
        assert body == b"{}"
        # a refusal: the router's own message, one line
        _Fake.answer = (409, {"error": {"code": "no_lanes_user", "message": "slot-2 has no\nlanes account"}})
        r = _run(root, out)
        assert r.returncode == 1 and r.stderr.strip() == (
            "slot_lanes_key: the router gave no lanes key: slot-2 has no lanes account"), r.stderr
        _Fake.answer = (200, {"key": "fnd_" + "k" * 43, "name": "slot-2-lanes"})
        r = _run(root, out)
        assert r.returncode == 0 and out.read_text(encoding="utf-8") == "fnd_" + "k" * 43
        assert "fnd_" not in r.stdout + r.stderr
    finally:
        srv.shutdown()
        srv.server_close()
    # nothing answers: not reached, nothing written
    out2 = tmp_path / "k2.txt"
    r = _run(_slot_root(tmp_path, "fnd_testslot354_value_000000000", url=f"http://127.0.0.1:{_port()}",
                        name="down"), out2)
    assert r.returncode == 1 and "cannot reach the router" in r.stderr and not out2.exists()
