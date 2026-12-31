"""v0.181.371: a call without a key, once users are on, has only the rights set on Access → Users
(none by default). Before, it had more than a user's key: no agent assignment and no persona
list held for it."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from foundry_router import agent_guard as AG
from foundry_router import client_auth
from tests.test_agent_users_v320 import GROUPS, H, SONKEY, env  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
ASK = {"model": "Foundry-Chat", "messages": [{"role": "user", "content": "hi"}]}


def _probe(env):                                                         # noqa: F811
    """What the rest of the router sees of the caller, read inside a real request."""
    app = env["app"]

    async def seen():
        from foundry_router.request_context import data_scope
        c = client_auth.current()
        return {"id": c["client_id"], "personas": c.get("personas"), "scope": data_scope(),
                "session": c.get("session_id") or "", "closed": sorted(AG.closed_now() or [])}
    app.add_api_route("/v1/models/zz-probe", seen)
    app.router.routes.insert(0, app.router.routes.pop())

    def get(**headers):
        r = env["c"].get("/v1/models/zz-probe", headers=headers)
        return r.status_code, r.json()
    return get


def _save(env, **kw):                                                    # noqa: F811
    return env["c"].post("/admin/api/config/users_auth", headers=H, json=kw)


def test_no_key_is_refused_once_users_are_on(env):                       # noqa: F811
    c, svc = env["c"], env["svc"]
    get = _probe(env)
    # users off: as before, in the optional mode
    assert get()[0] == 200 and get()[1]["scope"] is None
    svc.config_store.save(lambda raw: raw.setdefault("users_auth", {}).update(enabled=True))
    assert svc.config_store.config.client_auth.mode == "optional"
    for path, body in (("/v1/chat/completions", ASK), ("/api/chat", ASK),
                       ("/v1/messages", {**ASK, "max_tokens": 5}),
                       ("/v1/images/generations", {"prompt": "x"})):
        r = c.post(path, json=body)
        assert r.status_code == 401, (path, r.status_code)
        assert r.json()["error"]["code"] == "missing_api_key" and "Users" in r.text
    assert get()[0] == 401
    assert get(authorization="Bearer " + SONKEY)[0] == 200


def test_the_personas_and_media_it_may_use_are_settings(env):            # noqa: F811
    c, svc = env["c"], env["svc"]
    svc.config_store.save(lambda raw: raw.setdefault("users_auth", {}).update(enabled=True))
    r = _save(env, keyless_personas=["foundry-chat", "Foundry-Chat"])
    assert r.status_code == 200, r.text
    assert r.json()["settings"]["keyless_personas"] == ["Foundry-Chat"]
    assert svc.config_store.config.users_auth.keyless_personas == ["Foundry-Chat"]
    get = _probe(env)
    code, seen = get(**{"x-session-id": "someone-elses", "x-foundry-session": "someone-elses"})
    assert code == 200 and seen["id"] == "anonymous" and seen["session"] == ""
    assert seen["personas"] == ["Foundry-Chat"] and seen["scope"] == "?nokey"
    other = next(p["virtual_name"] for p in svc.personas.list()
                 if p["virtual_name"] != "Foundry-Chat")
    r = c.post("/v1/chat/completions", json={**ASK, "model": other})
    assert r.status_code in (403, 404), r.text
    # pictures are a switch of their own, and the switch alone opens no persona
    assert c.post("/v1/images/generations", json={"prompt": "x"}).status_code == 401
    assert _save(env, keyless_media=True, keyless_personas=[]).status_code == 200
    assert c.post("/v1/images/generations", json={"prompt": "x"}).status_code != 401
    assert c.post("/v1/chat/completions", json=ASK).status_code == 401
    # a persona that does not exist, or a wrong type, changes nothing
    r = _save(env, keyless_personas=["No-Such"])
    assert r.status_code == 400 and r.json()["error"]["code"] == "unknown_persona"
    assert _save(env, keyless_personas="Foundry-Chat").status_code == 400
    assert _save(env, keyless_media="yes").status_code == 400
    assert svc.config_store.config.users_auth.keyless_personas == []


def test_it_never_reaches_an_assigned_backend(env):                      # noqa: F811
    from tests.test_agent_users_v320 import _conns
    svc = env["svc"]
    _conns(env)
    svc.config_store.save(lambda raw: raw.update(agent_leases={
        "enforce": True, "groups": GROUPS, "assignments": [
            {"group": "local", "user": "son", "count": 1}]}))
    svc.config_store.save(lambda raw: raw.setdefault("users_auth", {}).update(
        enabled=True, keyless_personas=["Foundry-Chat"]))
    get = _probe(env)
    code, seen = get()
    assert code == 200 and seen["closed"] == ["meridian", "strata"]
    assert get(authorization="Bearer " + SONKEY)[1]["closed"] == ["meridian"]
    t = client_auth._client.set({"client_id": "anonymous", "users_on": True})
    try:
        assert "without a key" in AG.refusal("Foundry-Chat")
    finally:
        client_auth._client.reset(t)


def _log(svc, addr, agent, persona, client):
    from foundry_router.db import utcnow
    svc.db.execute("INSERT INTO request_log (ts, persona, status, summary, client_id, "
                   "client_addr, user_agent) VALUES (?,?,?,?,?,?,?)",
                   (utcnow(), persona, "ok", "q", client, addr, agent))


def test_the_programs_without_a_key_are_named_before_users_go_on(env, tmp_path, monkeypatch):  # noqa: F811
    svc = env["svc"]
    from foundry_router.client_keys import activity
    monkeypatch.setattr(activity, "_keyless", {})     # process-wide: other tests' media calls
    _log(svc, "192.168.0.30", "open-webui/1", "Foundry-Chat", "anonymous")
    _log(svc, "192.168.0.30", "open-webui/1", "Foundry-Max", None)
    _log(svc, "192.168.0.31", "kilo", "Foundry-Chat", "coord")          # it has one
    _log(svc, "", "", "Foundry-Chat", None)                             # the router itself
    st = env["c"].get("/admin/api/users", headers=H).json()["settings"]
    assert len(st["keyless_seen"]) == 1
    x = st["keyless_seen"][0]
    assert (x["addr"], x["program"], x["calls"]) == ("192.168.0.30", "open-webui/1", 2)
    assert sorted(x["personas"]) == ["Foundry-Chat", "Foundry-Max"]
    if not shutil.which("node"):
        pytest.skip("node not installed")
    page = (ROOT / "foundry_router/ui/static/index.html").read_text(encoding="utf-8")
    a = page.index('${(st.keyless_seen || []).length ?')
    line = page[a:page.index("\n", a)]
    js = ('const esc = s => String(s ?? "").replace(/[&<>"\']/g, c => "&#" + c.charCodeAt(0) + ";");\n'
          "const show = st => `" + line + "`;\n"
          "const st = " + json.dumps({**st, "enabled": False}) + ";\n"
          'st.keyless_seen[0].program = "<img src=x>";\n'
          "console.log(JSON.stringify([show(st), show({...st, enabled: true}), show({})]));")
    f = tmp_path / "p.js"
    f.write_text(js, encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:800]
    off, on, none = json.loads(r.stdout)
    assert "refused once users are on" in off and "192.168.0.30" in off and "2 calls" in off
    assert "<img" not in off and "Called without a key" in on and none == ""
