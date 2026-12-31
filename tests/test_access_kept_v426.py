"""v0.181.426, access_kept.py: what a user was given, over a restore, a way back and an older version.
Made-up users: ada (admin), robin, kim."""
import json
import os
import shutil
import sqlite3
import time
from pathlib import Path

import pytest
import yaml

from foundry_router import access_kept as K
from foundry_router import user_access as UA
from foundry_router import user_limits as UL
from foundry_router.config import AppConfig, ConfigStore
from tests.test_user_access_v426 import ask, env, give, on, personas, raw_save, signed_in  # noqa: F401


def file_of(env):                                                           # noqa: F811
    return yaml.safe_load(Path(env["svc"].config_store.path).read_text(encoding="utf-8"))


def as_425(env):                                                            # noqa: F811
    """What a version that knows none of this takes from the file: {name: enabled}."""
    cfg = AppConfig.model_validate(file_of(env))
    return {**{c.name: c.enabled for c in cfg.clients}, **{b.name: b.enabled for b in cfg.backend_pool.internal.backends}}


def snap(env):                                                              # noqa: F811
    return K.read(env["svc"].db.path, env["svc"].config_store.path)


def back(env, was):                                                         # noqa: F811
    data = Path(env["svc"].db.path).parent
    K.note(data, was)
    said = K.apply(env["svc"], data)
    env["c"].portal.call(env["svc"].rebuild_pool)
    env["models"]()
    assert not (data / "update" / K.NOTE).exists()
    return said


def used(env, user, conn, tokens, ago=10.0, rid="r1"):                      # noqa: F811
    b = next(b for b in env["svc"].config_store.config.backend_pool.internal.backends if b.name == conn)
    env["svc"].db.execute(
        "INSERT INTO usage_events (ts, request_id, status, user, conn, backend, input_tokens, output_tokens, settled_ts) "
        "VALUES (?,?,?,?,?,?,?,?,?)", (time.time() - ago, rid, "settled", user, UA.key_of(b), conn, tokens, 0, time.time()))
    return UA.key_of(b)


def test_the_file_has_what_an_older_version_must_not_use_as_off(env):       # noqa: F811
    svc = env["svc"]
    seen = as_425(env)
    assert seen["robins"] is False and seen["kim.tool"] is True             # users off: the keys as ever
    on(env)
    seen = as_425(env)
    assert {n: seen[n] for n in ("robins", "robin.tool", "kim.tool")} == dict.fromkeys(("robins", "robin.tool", "kim.tool"), False)
    assert seen["plan"] and seen["box"] and seen["ops"] and seen["old.tool"]
    # this version has them on, now and after a start
    fresh = ConfigStore(svc.config_store.path)
    for cfg in (svc.config_store.config, fresh.load()):
        assert all(c.enabled for c in cfg.clients) and all(b.enabled for b in cfg.backend_pool.internal.backends)
    assert K.MARK not in json.dumps(svc.config_store.raw) and K.MARK not in json.dumps(fresh.raw)
    # a store that knows no users yet writes them down as it found them
    fresh.save(lambda raw: raw.setdefault("logging", {}).update(level="info"))
    assert as_425(env)["kim.tool"] is False
    # what the admin switched off stays off in both
    raw_save(env, lambda raw: next(c for c in raw["clients"] if c["name"] == "kim.tool").update(enabled=False))
    again = ConfigStore(svc.config_store.path).load()
    assert not next(c for c in again.clients if c.name == "kim.tool").enabled
    assert next(c for c in again.clients if c.name == "robin.tool").enabled


def test_the_file_follows_a_user_made_admin_and_a_connection_given_away(env):   # noqa: F811
    on(env)
    c, head = signed_in(env)
    for role, want in (("admin", True), ("user", False)):
        assert c.post("/admin/api/users", headers=head, json={"name": "kim", "role": role}).status_code == 200
        assert as_425(env)["kim.tool"] is want
    for who, want in (("kim", False), ("", True)):
        assert c.post("/admin/api/config/user_access", headers=head, json={
            "connection": "plan", "belongs_to": who}).status_code == 200
        assert as_425(env)["plan"] is want


def test_the_stricter_of_both_holds(env):                                   # noqa: F811
    svc = env["svc"]
    personas(env)
    on(env)
    give(env, "kim", "box", 2, models=["little"], max_tokens_day=1000, max_calls_day=0)
    key = used(env, "kim", "box", 700)
    was = snap(env)
    assert not was["unread"] and len(was["used"]) == 1
    # the backup: more agents, every model, another connection too, nobody's own connection, nothing used
    give(env, "kim", "box", 5, max_tokens_day=5000)
    give(env, "kim", "attic", 1)
    raw_save(env, lambda raw: [b.pop("belongs_to", None) for b in raw["backend_pool"]["internal"]["backends"]])
    svc.db.execute("DELETE FROM account_owners")
    svc.db.execute("DELETE FROM usage_events")
    UA.clear_cache()
    said = back(env, was)
    rows = [a for a in svc.config_store.config.agent_leases.assignments if a.user == "kim"]
    assert [(a.connection, a.count, a.models, a.max_tokens_day, a.max_calls_day) for a in rows] == [
        ("box", 2, ["little"], 1000, 0)]
    robins = next(b for b in svc.config_store.config.backend_pool.internal.backends if b.name == "robins")
    assert UA.belongs(svc, robins) == "robin" and as_425(env)["robins"] is False
    assert UL.used(svc.db, "kim", {key}, "max_tokens_day", UL.DAY) == 700
    assert any("attic is no longer given" in x for x in said) and any("lower numbers" in x for x in said)
    assert "after the restore" in json.dumps(svc.db.query("SELECT * FROM cc_alerts"), default=str)
    assert back(env, was) == [] and len(svc.db.query("SELECT 1 FROM usage_events WHERE user='kim'")) == 1


def test_a_group_with_more_in_it_than_before_is_not_given(env):             # noqa: F811
    on(env)
    group = lambda *names: lambda raw: raw.update(agent_leases={                                   # noqa: E731
        "groups": [{"name": "local", "backends": list(names)}],
        "assignments": [{"user": "kim", "group": "local", "count": 1}, {"project": "castle", "group": "local", "count": 2}]})
    raw_save(env, group("box"))
    was = snap(env)
    assert back(env, was) == []
    raw_save(env, group("box", "attic"))
    assert any("kim: local is no longer given" in x for x in back(env, was))
    left = env["svc"].config_store.config.agent_leases.assignments
    assert [a.project for a in left] == ["castle"]                          # an admin's project keeps its row


def test_a_users_key_is_never_nobodys_or_an_admins_after_it(env):           # noqa: F811
    svc = env["svc"]
    on(env)
    was = snap(env)
    raw_save(env, lambda raw: next(c for c in raw["clients"] if c["name"] == "kim.tool").pop("owner"))
    assert any("kim.tool is kim's" in x for x in back(env, was))
    assert next(c for c in svc.config_store.config.clients if c.name == "kim.tool").owner == "kim"
    # a backup from before users were on: the key is off
    raw_save(env, lambda raw: raw.update(users_auth={"enabled": False}))
    assert any("kim.tool is off" in x for x in back(env, was))
    assert not next(c for c in svc.config_store.config.clients if c.name == "kim.tool").enabled


@pytest.mark.parametrize("part", ["settings", "database", "note"])
def test_what_cannot_be_read_is_closed(env, tmp_path, part):                # noqa: F811
    svc = env["svc"]
    on(env)
    give(env, "kim", "box")
    db, cfg = tmp_path / "old.sqlite", tmp_path / "old.yaml"
    shutil.copy(svc.config_store.path, cfg)
    con = sqlite3.connect(db)
    con.close()
    if part == "note":
        folder = Path(svc.db.path).parent / "update"
        folder.mkdir(exist_ok=True)
        (folder / K.NOTE).write_text("{half", encoding="utf-8")
        said = K.apply(svc, folder.parent)
    else:
        (cfg if part == "settings" else db).write_bytes(b"\x00not: [readable" * 200)
        was = K.read(db, cfg)
        assert was["unread"] == [part]
        said = back(env, was)
    assert any("could not be read" in x for x in said)
    left = [a.connection for a in svc.config_store.config.agent_leases.assignments]
    assert left == (["box"] if part == "database" else [])


def test_a_comparison_that_fails_closes_users_and_is_tried_again(env):      # noqa: F811
    personas(env)
    on(env)
    give(env, "kim", "box")
    assert ask(env, "kim.tool", "Only-Box")[2] == ["box"]
    env["svc"].access_unsure = True
    assert ask(env, "kim.tool", "Only-Box")[2] == [] and ask(env, "coord", "Only-Box")[2] == ["box"]


def admin_then(env, *names, pw=True):                                       # noqa: F811
    """The backup's users: these were admins."""
    for n in names:
        env["svc"].db.execute("UPDATE users SET role='admin', enabled=1 WHERE name=?", (n,))
        if not pw:
            env["svc"].db.execute("UPDATE users SET pw_hash=NULL WHERE name=?", (n,))
    from foundry_router.owners import clear_cache
    clear_cache()


def roles(env):                                                             # noqa: F811
    return {r["name"]: r["role"] for r in env["svc"].db.query("SELECT name, role FROM users")}


def test_a_former_admin_comes_back_as_an_ordinary_user(env):                # noqa: F811
    on(env)
    was = snap(env)
    del was["users"]["robin"]                                               # deleted since the backup
    was["enabled"].remove("robin")
    admin_then(env, "kim", "robin")
    a = K.staged_admins(env["svc"].db.path, was)
    assert a == {"names": ["kim", "robin"], "kept": [], "needed": False, "shut": ["robin"]}
    assert "ordinary user. robin can sign in" in K.admins_text(a) and "switched off" in K.admins_text({**a, "names": []})
    said = back(env, was)
    assert roles(env) == {"ada": "admin", "kim": "user", "robin": "user"} and any("kim was an admin" in x for x in said)
    assert as_425(env)["kim.tool"] is False                                 # and their keys are a user's again
    # the signed-in admin's word
    admin_then(env, "kim", "robin")
    back(env, {**was, "keep_admins": ["kim"]})
    assert roles(env) == {"ada": "admin", "kim": "admin", "robin": "user"}
    # users are off now: compared all the same, for the backup can have them on
    admin_then(env, "robin")
    assert any("robin is switched off" in x for x in back(env, {**was, "on": False})) and roles(env)["robin"] == "user"
    # a router that never had a user has nothing to compare with
    admin_then(env, "robin")
    assert K.staged_admins(env["svc"].db.path, {**was, "on": False, "users": {}, "enabled": []})["names"] == []


def test_who_is_switched_off_or_gone_stays_out(env):                        # noqa: F811
    on(env)
    db = env["svc"].db
    db.execute("UPDATE users SET enabled=0 WHERE name='kim'")
    was = snap(env)
    del was["users"]["robin"]
    was["enabled"].remove("robin")
    was["keys"] = [k for k in was["keys"] if k[1] != "robin"]
    db.execute("UPDATE users SET enabled=1")
    said = back(env, was)
    assert {r["name"]: r["enabled"] for r in db.query("SELECT name, enabled FROM users")} == {"ada": 1, "kim": 0, "robin": 0}
    assert any(x.startswith("kim is switched off") for x in said) and "the key robin.tool is off: it was a user's" in said
    assert roles(env)["ada"] == "admin"


def test_the_only_one_who_can_sign_in_stays_an_admin(env):                  # noqa: F811
    on(env)
    was = snap(env)
    env["svc"].db.execute("UPDATE users SET role='user' WHERE name='ada'")
    admin_then(env, "kim")
    a = K.staged_admins(env["svc"].db.path, was)
    assert a["needed"] and "nobody could sign in" in K.admins_text(a).replace("\n", " ")
    assert any("nobody else could" in x for x in back(env, was)) and roles(env)["kim"] == "admin"
    assert K.users_back(env["svc"].db.path, was) == {"users": [], "admins": ["kim"], "shut": []}


def test_the_restore_names_them_before_it_is_put_in_place(env, monkeypatch, capsys):       # noqa: F811
    import io

    from foundry_router import backup as B
    svc, word = env["svc"], "correct horse battery staple"
    data, conf = Path(svc.db.path).parent, Path(svc.config_store.path)
    admin_then(env, "kim")
    owner(env, "garden", "robin")
    on(env)
    out = io.BytesIO()
    B.create(out, word, data, conf.parent, main_db=Path(svc.db.path).name)
    svc.db.execute("UPDATE users SET role='user' WHERE name='kim'")
    owner(env, "garden", "kim")
    c, head = signed_in(env)
    url = "/admin/api/backup/restore"
    assert c.post(f"{url}/admins", headers=head, json={"keep": []}).status_code == 409
    assert c.post(f"{url}/upload", headers={**head, "content-type": "application/octet-stream"}, content=out.getvalue()).status_code == 200
    r = c.post(url, headers=head, json={"passphrase": word})
    assert r.status_code == 200 and r.json()["admins"]["names"] == ["kim"] and "ordinary user" in r.json()["admins"]["text"]
    assert c.get("/admin/api/backup").json()["admins"]["names"] == ["kim"]
    # only an admin who signed in chooses, and only of those named
    key = {"Authorization": "Bearer fnd_ops_key_1234567890"}
    assert env["c"].post(f"{url}/admins", headers=key, json={"keep": ["kim"]}).status_code == 403
    for bad in (["robin"], "kim", [1]):
        assert c.post(f"{url}/admins", headers=head, json={"keep": bad}).status_code == 400
    r = c.post(f"{url}/admins", headers=head, json={"keep": ["kim"]})
    a = r.json()["admins"]
    assert (a["names"], a["kept"], a["needed"], a["text"]) == ([], ["kim"], False, "")
    assert [(x["project"], x["to"]) for x in a["projects"]] == [("garden", "kim")]
    assert c.post(f"{url}/admins", headers=head, json={"keep": ["kim"], "projects": ["castle"]}).status_code == 400
    r = c.post(f"{url}/admins", headers=head, json={"keep": ["kim"], "projects": ["garden"]})
    assert r.json()["admins"]["projects"][0]["to"] == "robin"
    assert B.before_restore(data, Path(svc.db.path), conf)[0]["keep_projects"] == ["garden"]
    B.before_restore_done(data)
    assert B.before_restore(data, Path(svc.db.path), conf)[0]["keep_admins"] == ["kim"]
    B.before_restore_done(data)
    # another backup staged: the choice is asked for again. The command names them too
    f = data / "one.fbak"
    f.write_bytes(out.getvalue())
    monkeypatch.setattr("foundry_router.config.data_dir", lambda: data)
    monkeypatch.setattr("foundry_router.config.config_path", lambda: conf)
    monkeypatch.setattr(B, "_read_passphrase", lambda *_: word)
    assert Path(svc.db.path).name != "foundry.sqlite"
    con = sqlite3.connect(data / "foundry.sqlite")
    svc.db._conn.backup(con)
    con.close()
    assert B.main(["restore", str(f)]) == 0
    said = capsys.readouterr().out
    assert "Before it is put in place:" in said and "In this backup kim is an admin" in said and "it stays kim's" in said
    assert B.keep_admins(data) == B.keep_admins(data, "PROJECTS") == []


def owner(env, project, who):                                               # noqa: F811
    from foundry_router import owners as O
    O._ensure(env["svc"].db)
    env["svc"].db.execute("DELETE FROM project_owners WHERE project=?", (project,))
    if who:
        env["svc"].db.execute("INSERT INTO project_owners (project, owner, set_ts, set_by) VALUES (?,?,1,'t')", (project, who))
    O.clear_cache()


def owners(env, *names):                                                    # noqa: F811
    from foundry_router import owners as O
    return [O.project_owner(env["svc"], n) for n in names]


def test_a_project_stays_with_its_owner_of_now(env):                        # noqa: F811
    on(env)
    for p, who in (("garden", "kim"), ("castle", ""), ("harbor", "robin"), ("new", "kim")):
        owner(env, p, who)
    env["svc"].db.execute("INSERT INTO automation_revisions (project, rev, doc) VALUES ('castle', 1, '{}')")
    was = snap(env)

    def then():                                                              # the backup's owners
        for p, who in (("garden", "robin"), ("castle", "kim"), ("harbor", "robin"), ("new", ""),
                       ("old", "kim"), ("older", "zoe")):
            owner(env, p, who)
        env["svc"].db.execute("INSERT OR IGNORE INTO users (name, role, enabled, created_ts) VALUES ('zoe', 'user', 1, 9)")
    then()
    seen = {x["project"]: x for x in K.staged_projects(env["svc"].db.path, was)}
    assert set(seen) == {"garden", "castle", "new", "older"}
    assert seen["garden"]["text"] == "garden is robin's in this backup and kim's now: it stays kim's."
    assert seen["older"]["only"] and "first admin's" in seen["older"]["text"]
    said = back(env, was)
    assert owners(env, "garden", "castle", "harbor", "new", "old", "older") == ["kim", "ada", "robin", "kim", "kim", "ada"]
    assert any("garden" in x for x in said) and not any("harbor" in x for x in said)
    # the signed-in admin's word: back to the owner of then
    then()
    back(env, {**was, "keep_projects": ["garden", "castle"]})
    assert owners(env, "garden", "castle", "new") == ["robin", "kim", "kim"]
    # users are off now: today's owner all the same. The way back after an update: as the files have it
    for other, want in (({"on": False}, ["kim", "ada", "kim"]), ({"went_back": True}, ["robin", "kim", "ada"])):
        then()
        back(env, {**was, **other})
        assert owners(env, "garden", "castle", "new") == want


def test_the_owner_of_now_is_not_in_the_backup(env):                        # noqa: F811
    on(env)
    owner(env, "garden", "kim")
    was = snap(env)
    owner(env, "garden", "robin")
    env["svc"].db.execute("DELETE FROM users WHERE name='kim'")
    x, = K.staged_projects(env["svc"].db.path, was)
    assert x["to"] == "" and "kim is not in the backup" in x["text"]
    back(env, was)
    assert owners(env, "garden") == ["ada"]


def test_a_router_with_nothing_before_notes_nothing(tmp_path):
    assert K.read(tmp_path / "no.sqlite", tmp_path / "no.yaml") is None
    K.note(tmp_path, None)
    assert K.noted(tmp_path) == []


def test_the_copy_from_before_an_update_has_the_personal_connection_off(env, tmp_path):     # noqa: F811
    from foundry_router import update_copy as C
    svc = env["svc"]
    data, config, keep = Path(svc.db.path).parent, tmp_path / "c", tmp_path / "keep"
    config.mkdir()
    keep.mkdir()
    db = tmp_path / "d"
    db.mkdir()
    svc.db.execute("DELETE FROM account_owners")
    svc.db.query("SELECT 1")
    old = file_of(env)
    for b in old["backend_pool"]["internal"]["backends"]:
        b.pop("belongs_to", None), b.pop(K.MARK, None), b.pop("enabled", None)
    (config / "config.yaml").write_text(yaml.safe_dump(old), encoding="utf-8")
    con = sqlite3.connect(db / C.MAIN)
    svc.db._conn.backup(con)
    con.close()
    C.save(db, config, keep, "0.181.425")
    # since then: robin's own, and something used. kim was an admin in the copy
    con = sqlite3.connect(keep / "data" / C.MAIN)
    con.execute("UPDATE users SET role='admin' WHERE name='kim'")
    con.commit()
    con.close()
    on(env)
    svc.db.execute("UPDATE users SET enabled=0 WHERE name='robin'")
    UA.note_owners(svc, svc.config_store.config)
    used(env, "kim", "box", 5)
    shutil.copy(svc.config_store.path, config / "config.yaml")
    con = sqlite3.connect(db / C.MAIN)
    svc.db._conn.backup(con)
    con.close()
    out = C.restore(db, config, keep, "0.181.425")
    assert out["off"] == ["robins"] and (out["users"], out["admins"], out["shut"]) == (["kim"], [], ["robin"])
    con = sqlite3.connect(db / C.MAIN)
    assert dict(con.execute("SELECT name, enabled FROM users")) == {"ada": 1, "kim": 1, "robin": 0}
    con.close()
    raw = yaml.safe_load((config / "config.yaml").read_text(encoding="utf-8"))
    assert {b["name"]: b.get("enabled", True) for b in raw["backend_pool"]["internal"]["backends"]} == {
        "box": True, "attic": True, "cloud": True, "plan": True, "robins": False}
    # run again after it was broken off: the same, and noted once
    assert C.restore(db, config, keep, "0.181.425")["off"] == ["robins"]
    assert len(K.noted(db)) == 1 and len(K.noted(db)[0]["used"]) == 1
    assert data.exists() and os.listdir(keep)


def test_a_backup_from_before_brings_no_more_back(env):                     # noqa: F811
    """The whole way: the backup, a grant taken away and an owner named, the restore, the next start."""
    import io

    from foundry_router import backup as B
    from foundry_router.main import create_app
    svc = env["svc"]
    word = "correct horse battery staple"
    raw_save(env, lambda raw: [b.pop("belongs_to", None) for b in raw["backend_pool"]["internal"]["backends"]])
    svc.db.execute("DELETE FROM account_owners")
    on(env)
    give(env, "kim", "box")
    give(env, "kim", "attic")
    out, data = io.BytesIO(), Path(svc.db.path).parent
    B.create(out, word, data, Path(svc.config_store.path).parent, main_db=Path(svc.db.path).name)
    give(env, "kim", "attic", 0)
    raw_save(env, lambda raw: next(b for b in raw["backend_pool"]["internal"]["backends"]
                                   if b["name"] == "robins").update(belongs_to="robin"))
    used(env, "kim", "box", 5)
    B.stage(io.BytesIO(out.getvalue()), word, data)
    svc.db.close()
    svc.secret_store.conn.close()
    new = create_app(config_path=svc.config_store.path, database_path=svc.db.path).state.services
    assert [a.connection for a in new.config_store.config.agent_leases.assignments] == ["box"]
    robins = next(b for b in new.config_store.config.backend_pool.internal.backends if b.name == "robins")
    assert UA.belongs(new, robins) == "robin"
    assert len(new.db.query("SELECT 1 FROM usage_events WHERE user='kim'")) == 1
