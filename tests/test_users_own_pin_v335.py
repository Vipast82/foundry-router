"""v0.181.335: an admin cannot remove the kept address they reach the router from when the
allow-list would not let them in without it (it locked them out)."""
from tests.test_users_v315 import H, _admin, _on, env  # noqa: F401  (fixture)


def test_the_kept_address_you_reach_the_router_from_stays(env):  # noqa: F811
    c, peer = env["c"], env["peer"]
    _admin(env)
    _on(env, allow_http_login=True, allowlist=["10.0.0.0/8"])   # the saver 192.168.0.20 is kept
    from foundry_router import users as U
    assert "192.168.0.20" in U.store(env["app"]).pinned()
    r = c.post("/admin/api/users/pins/remove", json={"addr": "192.168.0.20"}, headers=H)
    assert r.status_code == 409 and r.json()["error"]["code"] == "own_address"
    assert "192.168.0.20" in U.store(env["app"]).pinned()
    # from an address the allow-list lets in, it can go
    peer.addr = "10.1.2.3"
    r = c.post("/admin/api/users/pins/remove", json={"addr": "192.168.0.20"}, headers=H)
    assert r.status_code == 200 and "192.168.0.20" not in r.json()["pinned"]


def test_your_own_kept_address_can_go_when_the_allow_list_covers_you(env):  # noqa: F811
    c = env["c"]
    _admin(env)
    _on(env, allow_http_login=True)                 # the private ranges cover 192.168.0.20
    r = c.post("/admin/api/users/pins/remove", json={"addr": "192.168.0.20"}, headers=H)
    assert r.status_code == 200
