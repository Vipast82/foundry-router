"""v0.181.375: what the router remembers about one database or one set of services is never taken for
another's, and a refused lane call is read to its end before the answer."""
import asyncio
import json
import re
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _db(path):
    from foundry_router.db import Database
    return Database(str(path))


@pytest.mark.parametrize("mod,table", [("mg_hooks", "mg_job_watch"), ("media_job_tool", "mg_conv_jobs")])
def test_a_new_database_with_an_old_ones_id_gets_its_table(tmp_path, monkeypatch, mod, table):
    """The id of a collected database is given to the next one; here every id is the same."""
    import importlib
    M = importlib.import_module("foundry_router." + mod)
    monkeypatch.setattr(M, "id", lambda x: 7, raising=False)
    for n in ("a", "b"):
        db = _db(tmp_path / f"{n}.sqlite")
        try:
            M._ensure(db)
            M._ensure(db)
            assert db.query(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"] == 0
        finally:
            db.close()


def test_a_key_belongs_to_one_object():
    from foundry_router.objkey import key_of
    seen = set()
    for _ in range(50):                      # each is collected at once, so ids repeat
        o = SimpleNamespace()
        k = key_of(o)
        assert k == key_of(o) and k not in seen
        seen.add(k)
    o, got = SimpleNamespace(), []
    ts = [threading.Thread(target=lambda: got.append(key_of(o))) for _ in range(20)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(set(got)) == 1


def test_nothing_is_remembered_by_id():
    bad = [f"{p.name}:{i}" for p in (ROOT / "foundry_router").rglob("*.py")
           for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
           if re.search(r"(?<![\w.])id\((svc|db|self\.db|svc\.db)\)", line.split("#")[0]) and "``" not in line]
    assert bad == []


def test_one_routers_owners_are_not_anothers(monkeypatch):
    from foundry_router import owners as O
    monkeypatch.setattr(O, "id", lambda x: 7, raising=False)
    monkeypatch.setattr(O, "_explicit_projects", lambda s: s.mine)
    monkeypatch.setattr(O, "first_admin", lambda s: "admin")
    a, b = SimpleNamespace(mine={"game": "ann"}), SimpleNamespace(mine={"game": "bob"})
    assert (O.owner_of(a, "game"), O.owner_of(b, "game")) == ("ann", "bob")


@pytest.mark.parametrize("path,head", [("/api/lane/git", "X-Lane-Token: nope"), ("/api/config", "X-Client-Token: nope")])
def test_a_refused_call_is_read_out_before_the_answer(path, head):
    """The body comes later than the headers: the refusal waits for it, so the connection is not reset
    under the answer."""
    import uvicorn
    from foundry_client import api
    mgr = SimpleNamespace(cfg={"client": {}}, status=lambda: {"components": []})
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = uvicorn.Server(uvicorn.Config(api.create_app(mgr, "CT", lane=SimpleNamespace(), lane_token="LT"),
                                           host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    try:
        t0 = time.time()
        while not server.started and time.time() - t0 < 20:
            time.sleep(0.05)
        body = json.dumps({"x": "y" * 200000}).encode()
        with socket.create_connection(("127.0.0.1", port), timeout=20) as c:
            c.sendall(f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n{head}\r\nContent-Type: application/json\r\n"
                      f"Content-Length: {len(body)}\r\n\r\n".encode())
            c.settimeout(0.7)
            with pytest.raises(TimeoutError):
                c.recv(1)                                # no answer while the body is on its way
            c.settimeout(20)
            c.sendall(body)
            assert b" 401 " in c.recv(4096).split(b"\r\n")[0]
    finally:
        server.should_exit = True
        th.join(timeout=10)


def test_a_body_that_never_ends_is_not_waited_for(monkeypatch):
    from foundry_client import api
    monkeypatch.setattr(api, "READ_OUT_S", 0.2)

    async def forever():
        yield b"x"
        await asyncio.sleep(60)

    async def endless():
        while True:
            yield b"x" * (1 << 20)
    for s in (forever, endless):
        t0 = time.time()
        asyncio.run(api.read_out(SimpleNamespace(stream=s)))
        assert time.time() - t0 < 5
