"""The router's control side: secrets stay out of saved versions and exports, wrong tries are counted
by the socket's address, a slot move the router stopped in the middle of loses nothing, and a source
that is gone holds nothing up."""

import asyncio
import contextlib
import datetime as dt
import json
import threading
import time
from types import SimpleNamespace

import pytest

from foundry_automation import role_rules as RR
from foundry_router import configops
from foundry_router import slot_pool as SP
from foundry_router.alerts import AlertService
from foundry_router.config import AlertsConfig, ClientConfig
from foundry_router.control_center import CONTRACT, ControlCenter, ControlError
from foundry_router.db import Database
from foundry_router.secret_store import SecretStore, SecretStoreError
from tests.test_isolation_v317 import env  # noqa: F401
from tests.test_my_machines_v323 import _son, menv  # noqa: F401
from tests.test_slot_pool_v307 import _beat, _deploy, _inline, _slot, _slots, _svc  # noqa: F401
from tests.test_users_security_v338 import senv  # noqa: F401

SECRET = "sk-test-0123456789abcdef"
TOPIC = "https://ntfy.example.com/a-private-topic-9f31"
MCP = "https://bob:hunter2secret@mcp.example.com/x?api_key=querysecret77&lang=en"


# ------------------------------------------------------------------------------ secrets in the config

def _with_secrets(raw):
    raw["agent_brain"]["api_key"] = SECRET
    raw["alerts"] = {"webhook_url": TOPIC}
    raw["mcp_servers"] = [{"name": "web", "url": MCP, "headers": {"Authorization": "Bearer hdr-secret-1234"}}]


def _db_text(svc):
    svc.db.query("PRAGMA wal_checkpoint(TRUNCATE)")
    path = svc.config_store.path.parent
    files = [p for p in path.rglob("*") if p.is_file() and ".sqlite" in p.name]
    db = getattr(svc.db, "path", None)
    if db:
        import pathlib
        files += [p for p in pathlib.Path(db).parent.glob(pathlib.Path(db).name + "*")]
    assert files
    return b"".join(p.read_bytes() for p in set(files))


def test_a_saved_version_holds_no_secret_and_can_still_be_restored(app, client):
    svc = app.state.services
    svc.config_store.save(_with_secrets)
    svc.config_store.save(lambda raw: raw["media"].update(jobs_per_day=7) if raw.get("media")
                          else raw.update(media={"jobs_per_day": 7}))
    stored = _db_text(svc)
    assert b"<redacted>" in stored
    for s in (SECRET, TOPIC, "hunter2secret", "querysecret77", "hdr-secret-1234"):
        assert s.encode() not in stored, s
    vid = svc.config_history.versions()[1]["id"]                 # before the media change
    svc.config_store.save(lambda raw: raw["agent_brain"].update(api_key="sk-rotated-000000000001"))
    out = asyncio.run(svc.config_history.restore(vid))
    raw = svc.config_store.raw
    assert (raw.get("media") or {}).get("jobs_per_day") != 7
    assert raw["agent_brain"]["api_key"] == "sk-rotated-000000000001"      # the current one
    assert raw["mcp_servers"][0]["url"] == MCP and raw["alerts"]["webhook_url"] == TOPIC
    assert raw["mcp_servers"][0]["headers"]["Authorization"] == "Bearer hdr-secret-1234"
    assert "secrets_missing" not in out
    assert "<redacted>" not in svc.config_store.path.read_text(encoding="utf-8")


def test_a_restored_secret_that_is_gone_is_named_never_written_as_the_mask(app):
    svc = app.state.services
    svc.config_store.save(_with_secrets)
    vid = svc.config_history.versions()[0]["id"]
    svc.config_store.save(lambda raw: raw["agent_brain"].pop("api_key"))
    out = asyncio.run(svc.config_history.restore(vid))
    assert out["secrets_missing"] == ["agent_brain.api_key"]
    assert "api_key" not in svc.config_store.raw["agent_brain"]


def test_a_start_after_an_unchanged_config_adds_no_version_and_old_ones_go(app, monkeypatch):
    svc = app.state.services
    svc.config_store.save(_with_secrets)
    # a row of an older release: its secrets are in it
    svc.db.execute("UPDATE config_versions SET yaml=? WHERE id=(SELECT MAX(id) FROM config_versions)",
                   (configops._dump(svc.config_store.raw),))
    n = len(svc.config_history.versions(500))
    configops.ConfigHistory(svc)
    assert len(svc.config_history.versions(500)) == n
    svc.config_store.on_saved.pop()                              # the second history's hook
    monkeypatch.setattr(configops, "KEEP_VERSIONS", 3)
    for i in range(6):
        svc.config_store.save(lambda raw: raw.update(media={"jobs_per_day": 10 + i}))
    kept = svc.config_history.versions(500)
    assert len(kept) == 3 and "jobs_per_day: 15" in svc.config_history.redacted_yaml(kept[0]["id"])


def test_an_old_version_is_cleaned_and_never_brings_an_old_secret_back(app):
    svc = app.state.services
    svc.config_store.save(_with_secrets)
    old = svc.config_history.versions()[0]["id"]
    clear = configops._dump(svc.config_store.raw)
    svc.config_store.save(lambda raw: raw["agent_brain"].update(api_key="sk-rotated-000000000001"))

    def as_before():
        svc.db.execute("UPDATE config_versions SET yaml=? WHERE id=?", (clear, old))
    as_before()
    asyncio.run(svc.config_history.restore(old))
    assert svc.config_store.raw["agent_brain"]["api_key"] == "sk-rotated-000000000001"
    as_before()
    svc.db.kv_del("config_versions_clean")                       # the first start of this release
    configops.ConfigHistory(svc)
    svc.config_store.on_saved.pop()
    assert SECRET not in svc.db.query_one("SELECT yaml FROM config_versions WHERE id=?", (old,))["yaml"]


def test_a_secret_never_goes_to_another_address_than_the_one_it_is_for():
    now = {"backends": [{"name": "or", "url": "https://right/v1", "api_key": "sk-now", "headers": {"X": "h-now"}}],
           "embeddings": {"endpoint": "http://a", "api_key": "sk-e"}}
    lost: list = []
    got = configops.merge_redacted(
        {"backends": [{"name": "or", "url": "https://other/v1", "api_key": "<redacted>", "headers": {"X": "<redacted>"}}],
         "embeddings": {"endpoint": "http://b", "api_key": "<redacted>"}}, now, lost)
    assert got == {"backends": [{"name": "or", "url": "https://other/v1", "headers": {}}],
                   "embeddings": {"endpoint": "http://b"}}
    assert len(lost) == 3
    lost = []
    same = {"name": "or", "url": "https://right/v1/", "api_key": "<redacted>"}
    assert configops.merge_redacted({"backends": [same]}, now, lost)["backends"][0]["api_key"] == "sk-now"
    assert lost == []


@pytest.mark.parametrize("section, address, key", [
    ("semantic_cache", "embed_url", "embed_api_key"), ("alerts", "webhook_url", "webhook_token"),
    ("training_capture", "archive_smb_server", "archive_smb_password"), ("agent_brain", "endpoint", "api_key")])
def test_every_address_that_gets_a_secret_counts_also_when_only_one_side_names_it(section, address, key):
    def back(new, now):
        lost: list = []
        got = configops.merge_redacted({section: {**new, key: "<redacted>"}}, {section: {**now, key: "s-now"}}, lost)
        return got[section].get(key), lost
    gone = (None, [f"{section}.{key}"])
    assert back({address: "http://b"}, {address: "http://a"}) == gone
    assert back({address: "http://b"}, {}) == gone and back({}, {address: "http://a"}) == gone
    assert back({address: "http://a/"}, {address: "http://a"}) == ("s-now", [])
    assert back({}, {}) == ("s-now", [])
    if section == "agent_brain":                   # written out or left to the router's own: the same
        assert back({address: "http://localhost:11434"}, {}) == ("s-now", [])


def test_a_backends_management_key_stays_with_its_address():
    now = {"backends": [{"name": "a", "url": "http://a", "management_url": "http://m", "management_key": "k-now"}]}
    new = {"backends": [{"name": "a", "url": "http://a", "management_url": "http://x", "management_key": "<redacted>"}]}
    lost: list = []
    assert "management_key" not in configops.merge_redacted(new, now, lost)["backends"][0]
    assert lost == ["backends[a].management_key"]
    whole = configops.merge_redacted(configops.redact(now), now, lost)
    assert whole == now and len(lost) == 1


def test_an_entry_whose_address_cannot_come_back_does_not_stop_the_restore():
    masked = configops.redact({"mcp_servers": [{"name": "a", "url": MCP, "enabled": True}, {"name": "gone", "url": MCP}]})
    lost: list = []
    now = {"mcp_servers": [{"name": "a", "url": "http://new", "enabled": False}]}
    got = configops.merge_redacted(masked, now, lost)
    assert got == now and lost == ["mcp_servers[a].url", "mcp_servers[gone].url"]
    got["mcp_servers"][0]["url"] = "x"
    assert now["mcp_servers"][0]["url"] == "http://new"          # a copy


def test_addresses_with_secrets_are_masked_and_come_back_only_for_the_same_address():
    m = configops.redact({"url": MCP, "webhook_url": TOPIC, "repo": "ssh://studio@host/x.git",
                          "gh": "https://ghp_tokentoken@github.com/a", "ref": "https://u:${PW}@h/x",
                          "note": "monkey=1&key=2"})
    assert m["url"] == "https://bob:<redacted>@mcp.example.com/x?api_key=<redacted>&lang=en"
    assert m["webhook_url"] == "<redacted>" and m["gh"] == "https://<redacted>@github.com/a"
    assert m["repo"] == "ssh://studio@host/x.git" and m["ref"] == "https://u:${PW}@h/x"
    assert m["note"] == "monkey=1&key=2"
    assert configops.merge_redacted({"url": m["url"]}, {"url": MCP}) == {"url": MCP}
    lost = []
    moved = {"url": m["url"].replace("mcp.example", "other.example")}
    assert configops.merge_redacted(moved, {"url": MCP}, lost) == {} and lost == ["url"]


def test_known_secret_values_include_the_ones_in_addresses(app):
    svc = app.state.services
    svc.config_store.save(_with_secrets)
    vals = configops.secret_values(svc)
    assert {TOPIC, "hunter2secret", "querysecret77"} <= vals
    assert "hunter2secret" not in json.dumps(configops.export_bundle(svc))


# ------------------------------------------------------------------------------ keys and codes

def test_a_games_key_is_not_sent_over_http_when_that_is_off(app, client):
    _deploy(app, "animaluprising")
    code = client.post("/admin/api/machines", json={
        "kind": "workstation", "project": "animaluprising", "name": "ws1", "studio": False}).json()["code"]
    key = client.post("/v1/foundry/enroll", json={"code": code, "hostname": "PC"}).json()
    key = key.get("keys", {}).get("orchestration") or next(
        v for v in key["keys"].values() if isinstance(v, str) and v.startswith("fnd_"))
    url = "/v1/foundry/control/workstation-enrollment?project=animaluprising"
    h = {"Authorization": "Bearer " + key}
    assert client.get(url + "&repo_key=true", headers=h).status_code == 200
    _svc(app).config_store.save(lambda raw: raw.update(secrets={"allow_http": False,
                                                                "https_enabled": True}))
    r = client.get(url + "&repo_key=true", headers=h)
    assert r.status_code == 403 and r.json()["error"]["code"] == "https_only"
    assert client.get(url, headers=h).status_code == 200         # without the key: as before


def test_a_new_forwarding_header_does_not_restart_the_count_of_wrong_codes(app, client):
    seen = [client.post("/v1/foundry/enroll", json={"code": "FNDR-AAAA-BBBB-CCCC"},
                        headers={"X-Forwarded-For": f"10.0.0.{i}"}).status_code for i in range(12)]
    assert seen[0] == 403 and seen[-1] == 429
    ms = _svc(app).machines
    assert all(not e["addr"].startswith("10.0.0.") for e in ms.events())
    ms.clock = lambda: time.time() + 3600                       # old counts are not kept
    ms.failed("192.168.0.9")
    assert list(ms._fails) == ["192.168.0.9"]


def test_wrong_keys_at_the_control_center_are_limited(app, client):
    _svc(app).config_store.config.clients.append(
        ClientConfig(name="op", key="operator-key-0001", scopes=["operator"]))
    for _ in range(3):                                           # a good key counts nothing
        assert client.post("/control/api/login", json={"key": "operator-key-0001"}).status_code == 200
    seen = [client.post("/control/api/login", json={"key": f"wrong-{i}"}) for i in range(6)]
    assert [r.status_code for r in seen] == [401] * 5 + [429], [r.text for r in seen]
    assert client.post("/control/api/login", json={"key": "operator-key-0001"}).status_code == 429


def test_a_secret_cannot_take_another_ones_file(tmp_path):
    st = SecretStore(tmp_path / "secrets.sqlite")
    st.define("shared", "ONE", "one.txt")
    st.define("shared", "TWO", "two.txt")
    with pytest.raises(SecretStoreError) as e:
        st.define("shared", "TWO", "one.txt")
    assert e.value.code == "file_taken" and st.meta("shared", "TWO")["file"] == "two.txt"
    assert st.define("shared", "TWO", "two.txt", "said again")["description"] == "said again"
    assert st.define("shared", "TWO", "three.txt")["file"] == "three.txt"


def test_a_user_is_not_told_which_names_are_shared_ones(senv):   # noqa: F811
    st = senv["svc"].secret_store
    if st.state() == "uninitialized":
        st.initialize("a long test passphrase 1", "test")
    st.set_value("shared", "SHARED_ONE", "x", "test")
    c, h = _son(senv)
    for name, body in (("SHARED_ONE", {"value": "v"}),
                       ("MINE", {"value": "v", "file": st.meta("shared", "SHARED_ONE")["file"]})):
        r = c.put(f"/auth/me/secrets/sonsgame/{name}", json=body, headers=h)
        assert r.status_code == 409
        said = r.text.replace(name if name == "SHARED_ONE" else "", "").replace(
            st.meta("shared", "SHARED_ONE")["file"], "")
        assert "shared" not in said.lower(), r.text


def test_my_machines_shows_the_system(menv):                     # noqa: F811
    c, h = _son(menv)
    r = c.post("/auth/me/machines", headers=h, json={"name": "son-pc", "project": "sonsgame",
                                                     "os": "windows", "ssh_user": "son"})
    assert r.status_code == 200, r.text
    assert c.get("/auth/me/machines").json()["machines"][0]["os"] == "windows"


def test_a_text_is_not_taken_for_a_switch_that_is_on(app, client):
    svc = _svc(app)
    for body in ({"allow_http": "false"}, {"alert_on_new_access": 1}):
        assert client.post("/admin/api/secrets/settings", json=body).status_code == 400
    r = client.post("/admin/api/secrets/settings", content='{"pull_log_days": Infinity}',
                    headers={"content-type": "application/json"})
    assert r.status_code == 400
    for patch in ({"collect_reasoning": "false"}, {"retention_days": float("inf")}):
        with pytest.raises(ControlError):
            svc.control.update_settings(patch, "t")
    assert svc.control.update_settings({"collect_reasoning": False}, "t")["collect_reasoning"] is False


# ------------------------------------------------------------------------------ slot moves

class Stop(BaseException):
    """The router stops here."""


SETTINGS = {"enabled": True, "cpu_limit": 6}


@contextlib.contextmanager
def _release_and_stop(svc, monkeypatch, at):
    """A move whose `at`-th write (settings revisions, then the machine row) is the last one."""
    svc.automation.put_slot("animaluprising", "slot-2", SETTINGS, "t")
    svc.automation.put_slot("crashmageddon", "slot-2", {"enabled": False}, "t")      # a stale copy
    n = [0]
    real, meta = svc.automation.put_slot, svc.machines.set_meta

    def count(fn):
        def run(*a, **k):
            out = fn(*a, **k)
            n[0] += 1
            if n[0] == at:
                raise Stop()
            return out
        return run
    with monkeypatch.context() as mp:
        mp.setattr(svc.automation, "put_slot", count(real))
        mp.setattr(svc.machines, "set_meta", count(meta))
        with pytest.raises(Stop):
            yield
    assert n[0] == at


@pytest.mark.parametrize("at", [1, 2, 3, 4])
def test_a_move_the_router_stopped_in_is_finished_with_the_slots_settings(app, client, monkeypatch, at):
    svc = _slot(app, client)
    _beat(svc, "animaluprising")
    want = None
    with _release_and_stop(svc, monkeypatch, at):
        client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
        a = svc.control.claim("coordinator:ws", ["animaluprising"], [])[0]
        want = SP.settings_for(svc, svc.machines.get("slot-2"), _slots(svc, "animaluprising")["slot-2"],
                               "crashmageddon")
        svc.control.report(a["action_id"], "coordinator:ws", "applied", "released", {})
    mv = SP.open_move(svc.db, "slot-2")
    assert mv["state"] == "releasing" and "was" not in SP.moves(svc.db, "slot-2")[0]
    monkeypatch.setattr(SP, "STALE_APPLIED_S", -1)
    SP.settle(svc, mv)                                           # after the restart
    assert "slot-2" not in _slots(svc, "animaluprising")
    got = _slots(svc, "crashmageddon")["slot-2"]
    assert got == want and got["cpu_limit"] == 6 and got["enabled"] is True
    m = svc.machines.get("slot-2")
    assert m["project"] == "crashmageddon" and svc.machines.projects_of(m) == ["crashmageddon"]
    assert SP.moves(svc.db, "slot-2")[0]["state"] == "moved"
    key = next(c for c in svc.config_store.config.clients if c.name == "slot-2")
    assert key.projects == ["crashmageddon"]


@pytest.mark.parametrize("at", [1, 3, 4])
def test_a_forced_move_the_router_stopped_in_is_put_back(app, client, monkeypatch, at):
    svc = _slot(app, client)
    before = None
    with _release_and_stop(svc, monkeypatch, at):
        before = _slots(svc, "animaluprising")["slot-2"]
        SP.assign(svc, "slot-2", "crashmageddon", "t", force=True,
                  confirm="slot-2 animaluprising crashmageddon NOT CHECKED")
    row = next(x for x in client.get("/admin/api/slot-pool").json()["slots"] if x["name"] == "slot-2")
    assert row["last_move"]["state"] == "failed" and "was" not in row["last_move"]
    assert _slots(svc, "animaluprising")["slot-2"] == before
    assert "slot-2" not in _slots(svc, "crashmageddon")
    assert svc.machines.get("slot-2")["project"] == "animaluprising"


@pytest.mark.parametrize("where", ["narrowed", "told"])
def test_a_move_stopped_after_the_key_moved_gives_the_key_back(app, client, monkeypatch, where):
    """The slot's own key reads the secrets of the project the slot is in, never the other one's."""
    svc = _slot(app, client)
    svc.automation.put_slot("animaluprising", "slot-2", SETTINGS, "t")
    name, obj = ("event", svc.machines) if where == "narrowed" else ("slot_action", svc.control)
    real = getattr(obj, name)

    def stop(*a, **k):
        out = real(*a, **k)
        if "slot_moved" in a or "slot_assigned" in a:
            raise Stop()
        return out

    def key():
        return next(c.projects for c in svc.config_store.config.clients if c.name == "slot-2")
    was = key()
    with monkeypatch.context() as mp:
        mp.setattr(obj, name, stop)
        with pytest.raises(Stop):
            SP.assign(svc, "slot-2", "crashmageddon", "t", force=True,
                      confirm="slot-2 animaluprising crashmageddon NOT CHECKED")
    assert key() == ["crashmageddon"]
    client.get("/admin/api/slot-pool")
    assert SP.moves(svc.db, "slot-2")[0]["state"] == "failed" and key() == was == ["animaluprising"]
    left = svc.db.query("SELECT status FROM cc_actions WHERE kind='slot_assigned' AND project_id='crashmageddon'")
    assert [r["status"] for r in left] == (["cancelled"] if where == "told" else [])


def test_a_released_slot_that_cannot_be_put_back_is_told_to_its_project(app, client, monkeypatch):
    svc = _slot(app, client)
    _beat(svc, "animaluprising")
    with _release_and_stop(svc, monkeypatch, 2):
        client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
        a = svc.control.claim("coordinator:ws", ["animaluprising"], [])[0]
        svc.control.report(a["action_id"], "coordinator:ws", "applied", "released", {})
    monkeypatch.setattr(SP, "STALE_APPLIED_S", -1)
    monkeypatch.setattr(SP, "_put_back", lambda *a: 1 / 0)
    SP.settle(svc, SP.open_move(svc.db, "slot-2"))
    assert SP.moves(svc.db, "slot-2")[0]["state"] == "failed"
    assert svc.db.query("SELECT 1 FROM cc_actions WHERE kind='slot_assigned' AND project_id='animaluprising'")


def test_two_moves_at_once_leave_the_slot_in_one_project(app, client, monkeypatch):
    svc = _slot(app, client)
    _deploy(app, "thirdgame")
    svc.automation.put_slot("animaluprising", "slot-2", None, "t")        # nobody has to release it
    real = SP.sync_refusal

    def slow(*a):
        time.sleep(0.3)
        return real(*a)
    monkeypatch.setattr(SP, "sync_refusal", slow)
    ts = [threading.Thread(target=lambda p=p: SP.assign(svc, "slot-2", p, "t"))
          for p in ("crashmageddon", "thirdgame")]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    has = [p for p in ("animaluprising", "crashmageddon", "thirdgame") if "slot-2" in _slots(svc, p)]
    assert has == [svc.machines.get("slot-2")["project"]]


def test_a_move_says_when_the_new_coordinator_was_not_told(app, client, monkeypatch):
    svc = _slot(app, client)
    svc.automation.put_slot("animaluprising", "slot-2", None, "t")

    def refuse(*a, **k):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(svc.control, "slot_action", refuse)
    out = SP.assign(svc, "slot-2", "crashmageddon", "t")
    assert out["state"] == "moved" and "NOT told" in out["move"]["detail"]


# ------------------------------------------------------------------------------ settings revisions

def test_a_rollback_to_what_is_live_adds_no_revision(app):
    st = _svc(app).automation
    _deploy(app, "animaluprising")
    rev = st.deployed("animaluprising")["rev"]
    out = st.rollback("animaluprising", rev, "", "t")
    assert out["unchanged"] is True and st.deployed("animaluprising")["rev"] == rev
    _deploy(app, "animaluprising", {"test_place_id": 5})
    out = st.rollback("animaluprising", rev, "", "t")
    assert out["rev"] == rev + 2 and not out.get("unchanged")


def test_a_rollback_past_a_slot_move_leaves_the_slot_where_it_is(app, client):
    svc = _slot(app, client)
    st = svc.automation
    st.put_slot("animaluprising", "slot-2", SETTINGS, "t")
    a, b = (st.deployed(p)["rev"] for p in ("animaluprising", "crashmageddon"))
    SP.assign(svc, "slot-2", "crashmageddon", "t", force=True,
              confirm="slot-2 animaluprising crashmageddon NOT CHECKED")
    moved = _slots(svc, "crashmageddon")["slot-2"]
    out = st.rollback("animaluprising", a, "", "t")
    assert out["slots_kept"] == ["slot-2"] and "slot-2" not in _slots(svc, "animaluprising")
    st.reset_draft("animaluprising", a, "t")
    assert "slot-2" not in (st.draft("animaluprising")["doc"]["settings"].get("slots") or {})
    # another change after the move, so the older revision differs from the live one
    d = st.draft("crashmageddon")
    d["doc"]["settings"].setdefault("limits", {})["max_attempts"] = 4
    st.deploy("crashmageddon", st.save_draft("crashmageddon", d["doc"], d["etag"], "t")["etag"], "", "t")
    st.rollback("crashmageddon", b, "", "t")
    assert _slots(svc, "crashmageddon")["slot-2"] == moved
    assert "limits" not in st.deployed("crashmageddon")["doc"]["settings"]


@pytest.mark.parametrize("glob,perm", [("bash*", "bash"), ("gr*", "grep"), ("*", "bash")])
def test_a_denied_glob_stays_denied_in_the_agent_block(glob, perm):
    for role in RR.RULE_ROLES:
        rules = {**RR.default_rules(role), "deny_tools": [glob]}
        block = RR.agent_block(role, rules, "C:/w")
        flat = [{"permission": p, "pattern": k, "action": v} for p, o in block.items()
                for k, v in (o.items() if isinstance(o, dict) else [("*", o)])]
        for value in ("ls", "git status", "src/a.luau"):
            assert RR.decide(flat, perm, value)[0] == "deny", (role, value)
            assert RR.decide(RR.agent_block_rules(role, rules, "C:/w"), perm, value)[0] == "deny"


# ------------------------------------------------------------------------------ control center

@pytest.fixture()
def cc(tmp_path):
    now = [1_800_000_000.0]
    db = Database(tmp_path / "cc.sqlite")
    return SimpleNamespace(cc=ControlCenter(db, clock=lambda: now[0]), db=db, now=now)


def _hb(cc, sid, **kw):
    cc.heartbeat({"source": {"id": sid, "kind": "coordinator"}, "contract": CONTRACT,
                  "features": ["slot_pool"], **kw}, {})


def test_an_action_of_a_source_that_is_gone_expires(cc):
    c = cc.cc
    _hb(c, "coordinator:old", projects=["p"])
    c.slot_action("t", "slot_release", "p", {"slot": "s"}, "x")
    a = c.claim("coordinator:old", ["p"], [])[0]["action_id"]
    ttl = c.settings()["action_ttl_s"]
    cc.now[0] += ttl + 60
    _hb(c, "coordinator:old", projects=["p"])
    c.watchdog()
    assert c.action_view(a)["status"] == "claimed"               # it still lives: it may be working
    cc.now[0] += ttl + 60
    c.watchdog()
    v = c.action_view(a)
    assert v["status"] == "expired" and "not known" in v["status_detail"]


def test_a_source_gone_for_the_retention_time_is_forgotten(cc):
    c = cc.cc
    _hb(c, "coordinator:old", projects=["p"])
    cc.now[0] += 3600
    c.watchdog()
    stale = "SELECT status FROM cc_alerts WHERE dedupe_key='stale:coordinator:old'"
    assert cc.db.query_one(stale)["status"] == "new"
    c.prune()
    assert [s["source_id"] for s in c.sources()] == ["coordinator:old"]
    cc.now[0] += c.settings()["action_retention_days"] * 86400
    _hb(c, "coordinator:new", projects=["p"])
    c.prune()
    assert [s["source_id"] for s in c.sources()] == ["coordinator:new"]
    assert cc.db.query_one(stale)["status"] == "resolved"


def _task(task, state, **kw):
    return {"type": "task", "project_id": "p", "task_id": task, "state": state, "attempt": 1, **kw}


def test_a_task_resolves_only_its_own_alerts(cc):
    def send(*obs):
        cc.cc.ingest({"contract": CONTRACT, "source": {"id": "bridge:t", "kind": "bridge"},
                      "observations": list(obs)}, {})
    send(_task("T_1", "BLOCKED", blocker="a"), _task("TX1", "BLOCKED", blocker="b"))
    send(_task("T_1", "IMPLEMENTING"))
    got = {r["dedupe_key"].split(":")[2]: r["status"] for r in cc.db.query(
        "SELECT dedupe_key, status FROM cc_alerts WHERE dedupe_key GLOB 'blocked:*'")}
    assert got == {"T_1": "resolved", "TX1": "new"}


def test_an_observation_the_code_cannot_take_stops_no_other(cc, monkeypatch):
    c, real = cc.cc, type(cc.cc)._in_task

    def broken(self, conn, o, *a):
        out = real(self, conn, o, *a)
        if o["task_id"] == "T_1":
            raise AttributeError("a new kind of report")         # after it wrote
        return out
    monkeypatch.setattr(type(c), "_in_task", broken)
    out = c.ingest({"contract": CONTRACT, "source": {"id": "bridge:t", "kind": "bridge"}, "observations": [
        _task("T_1", "BLOCKED", blocker="a"), _task("T_2", "BLOCKED", blocker="b")]}, {})
    assert out["skipped"] == {"invalid:task": 1}
    said = str([dict(r) for r in cc.db.query("SELECT * FROM cc_feed")] + [dict(r) for r in cc.db.query("SELECT * FROM cc_alerts")])
    assert "T_2" in said and "T_1" not in said


def test_the_same_report_twice_does_not_resolve_a_newer_alert(cc):
    c = cc.cc
    _hb(c, "coordinator:ws", projects=["p"])
    a = c.slot_action("t", "slot_release", "p", {"slot": "s"}, "x")["action_id"]
    cc.db.execute("UPDATE cc_actions SET kind='approve_review', task_id='T' WHERE action_id=?", (a,))
    c.claim("coordinator:ws", ["p"], [])
    status = "SELECT status FROM cc_alerts WHERE dedupe_key=?"
    c.raise_alert("approval:p:T:r1", "approval", "critical", "r1", "", {"project_id": "p", "task_id": "T"})
    c.report(a, "coordinator:ws", "applied", "done")
    assert cc.db.query_one(status, ("approval:p:T:r1",))["status"] == "answered"
    c.raise_alert("approval:p:T:r2", "approval", "critical", "r2", "", {"project_id": "p", "task_id": "T"})
    c.report(a, "coordinator:ws", "applied", "done")
    assert cc.db.query_one(status, ("approval:p:T:r2",))["status"] == "new"


def test_the_graph_shows_every_live_coordinators_checks(cc):
    c = cc.cc
    check = {"project": "p", "kind": "verify", "status": "running", "seconds": 5}
    _hb(c, "coordinator:a", projects=["p"], checks=[{**check, "task": "T-A"}])
    cc.now[0] += 5
    _hb(c, "coordinator:b", projects=["p"], checks=[{**check, "task": "T-B"}])
    ids = {n["id"] for n in c.route_graph([])["nodes"]}
    assert {"chk:p:T-A", "chk:p:T-B"} <= ids
    cc.now[0] += 100
    _hb(c, "coordinator:b", projects=["p"], checks=[{**check, "task": "T-B"}])
    cc.now[0] += 100                                              # a is silent for too long
    ids = {n["id"] for n in c.route_graph([])["nodes"]}
    assert "chk:p:T-B" in ids and "chk:p:T-A" not in ids


def test_media_without_a_session_is_shown_to_admins_only(cc):
    cc.db.execute("INSERT INTO media_jobs (id, op, status, backend, created_ts, session_id) VALUES "
                  "('job-1', 'image', 'done', 'b', ?, '')", (cc.now[0],))
    assert [m["id"] for m in cc.cc.route_graph([])["unassociated_media"]] == ["job-1"]
    assert cc.cc.route_graph(["p"])["unassociated_media"] == []


# ------------------------------------------------------------------------------ alerts

def test_a_digest_that_failed_is_tried_again_and_a_title_is_one_line(cc, monkeypatch):
    sent = []
    al = AlertService(cc.cc, lambda: AlertsConfig(webhook_url=TOPIC, digest_hour=0),
                      clock=lambda: cc.now[0], post=lambda u, b, h, t: sent.append(h) or 200,
                      localtime=lambda ts: dt.datetime(2026, 10, 28, 9))
    real = al.digest_data

    def broken(*a):
        raise RuntimeError("busy")
    monkeypatch.setattr(al, "digest_data", broken)
    al.tick()
    monkeypatch.setattr(al, "digest_data", real)
    al.tick()
    assert al.digests() == []                                    # not at every tick
    cc.now[0] += 601
    al.tick()
    al.tick()
    assert len(al.digests()) == 1
    al._send(al.cfg(), al.cfg().ways[0], "first\r\nX-Other: 1", "b", "watch", "high")
    assert sent[-1]["Title"] == "first X-Other: 1"
