"""Back to the release before the installed one, the button on the Updates card (goback.py).

A real git repository with release tags, a real coordinator store and the real trial of the older
release's code in a process of its own; only the stack (heartbeat, restarts, the client's restart)
and the release key's signature are stand-ins. Nothing of an installed Foundry is touched."""
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from foundry_client import api, config, goback as GB, selfupdate as U
from foundry_client.manager import Manager
from foundry_coordinator.store import Store
from tests.client import test_selfupdate_v257 as SU
from tests.client.test_selfupdate_v257 import env, g, release, repos  # noqa: F401  (fixtures)

ROOT = Path(__file__).resolve().parents[2]
BAD = {"why": ""}                             # what the stand-in for the release key's signature says
OLD, NEW, NEXT = "0.181.427", "0.181.428", "0.181.429"

# what the trial asks of a release's code, in small
CONFIG = '''import tomllib
DEFAULTS = {"client": {"state_dir": "", "api_port": 1%s}, "components": {%s}}
def load(path=None):
    with open(path, "rb") as f:
        return tomllib.load(f)
def validate(cfg):
    return ["unknown component %%r" %% n for n in cfg.get("components", {}) if n not in DEFAULTS["components"]]
'''
# the coordinator's own way of starting a project, in small: one setting it does not know refuses all
PULL = '''import json, os
from foundry_automation import document as D
def startup_overlay(state_dir, raw):
    try:
        with open(os.path.join(state_dir, "config", raw["id"] + ".json"), encoding="utf-8") as f:
            body = json.load(f)
    except FileNotFoundError:
        return raw, None
    bad = D.validate(body["doc"], raw["id"])["errors"]
    if bad:
        raise ValueError("not valid: " + bad[0]["message"])
    return raw, body
'''
DOCUMENT = '''def flatten(d, at=""):
    out = {}
    for k, v in d.items():
        out.update(flatten(v, at + k + ".") if isinstance(v, dict) and v else {at + k: v})
    return out
def validate(doc, project=""):
    bad = sorted(set(doc["settings"].get("automation", {})) - {"max_agents"})
    return {"ok": not bad, "errors": [{"path": "automation", "message": "unknown %s" % bad}] if bad else []}
'''
OLD_CODE = {
    "foundry_automation/__init__.py": "", "foundry_automation/document.py": DOCUMENT,
    "foundry_coordinator/config_pull.py": PULL,
    "foundry_client/__init__.py": "", "foundry_client/config.py": CONFIG % ("", '"kilo": {}'),
    "foundry_coordinator/__init__.py": "", "foundry_coordinator/store.py": "SCHEMA_VERSION = 1\n",
    "foundry_coordinator/obligations.py": 'SCHEMA_NAME = "schema:obligations"\n_STEPS = [(2, ()), (4, ())]\n',
    "foundry_coordinator/evidence.py": "STEPS: list = [1]\n",
    "foundry_coordinator/profile.py": "def from_raw(d, path):\n    if 'new_table' in d:\n"
                                      "        raise ValueError('unknown table new_table')\n    return d\n",
    "foundry_coordinator/projects/own/project.toml": "id = 'own'\n"}


PROFILE = """schema_version = 1
id = "game"
name = "Game"
[workspace]
path = "%s"
allowed_dirs = ["src"]
[tasks]
source = "json"
path = "q.json"
[client]
kind = "kilo"
[roles]
implementer = "a"
reviewer = "b"
"""


class Ops(SU.FakeOps):
    """The stand-in stack, with the real trial."""
    toml = ""

    def settings_file(self):
        return self.toml

    def trial(self, deploy, sha):
        self.calls.append(("trial", sha))
        return GB.trial(U.git, sys.executable, deploy, sha, self.toml, self.cfg["workspace"]["profiles"],
                        self.cfg["client"]["state_dir"])


@pytest.fixture()
def key(monkeypatch):
    """A release key is pinned, and what it signed is what the test says (None = fine)."""
    asked = []

    def signed(sources, answered, tag, commit):
        asked.append((tag, commit))
        if BAD["why"]:
            raise U.RG.ReleaseError(BAD["why"])
    BAD["why"] = ""
    monkeypatch.setattr(U.RG, "key_pinned", lambda: True)
    monkeypatch.setattr(U.RG, "_must_be_signed", lambda r: GB.version(r) >= (0, 181, 365))
    monkeypatch.setattr(U.RG, "signed", signed)
    return asked


@pytest.fixture()
def pc(env, key, tmp_path):  # noqa: F811
    """A PC that was updated from OLD to NEW by this client: (cfg, origin, deploy, ops, updater)."""
    cfg, origin, deploy = env
    release(origin, OLD, {**OLD_CODE, "only_old.py": "x\n"})
    g(deploy, "fetch", "-q", "--tags", "origin")
    g(deploy, "checkout", "-q", "--detach", f"v{OLD}")
    g(origin, "rm", "-q", "only_old.py")
    release(origin, NEW, {"app.py": "new\n", "only_new.py": "x\n",
                          "foundry_client/config.py": CONFIG % (', "fresh": False', '"kilo": {}, "extra": {}')})
    toml = tmp_path / "client.toml"
    toml.write_text("[client]\napi_port = 1\nkeep_update_backups = 9\n[components.kilo]\n", encoding="utf-8")
    prof = tmp_path / "profiles" / "game"
    prof.mkdir(parents=True)
    (tmp_path / "ws").mkdir()
    (prof / "project.toml").write_text(PROFILE % (tmp_path / "ws").as_posix(), encoding="utf-8")
    cfg["workspace"]["profiles"] = str(tmp_path / "profiles")
    ops = Ops(cfg, deploy)
    ops.toml = str(toml)
    up, m = SU.updater(cfg, ops, current=OLD)
    m.update.latest = NEW
    assert SU.run(up, f"v{NEW}")["phase"] == "verifying_client"
    up, m = SU.updater(cfg, ops, current=NEW)
    m.update.latest = NEW
    assert up.run_job()["status"] == "done"
    ops.calls.clear()
    up._spawn = lambda: None
    return cfg, origin, deploy, ops, up


def at(deploy):
    return g(deploy, "describe", "--tags", "--exact-match")


def db(cfg):
    return Store(os.path.join(cfg["client"]["state_dir"], "coordinator.sqlite"))


def put(cfg, **meta):
    s = db(cfg)
    for k, v in meta.items():
        s.set_meta(k.replace("__", ":"), v)
    s.conn.close()


def refused(pc, text):
    """The job ends in its checks with this reason, and nothing was changed."""
    cfg, _o, deploy, ops, up = pc
    started = up.back(f"v{OLD}")
    assert started.get("ok"), started
    job = up.run_job()
    assert job["status"] == "failed" and text in job["error"], job
    assert "nothing was changed" in job["log"][-1]["text"]
    assert at(deploy) == f"v{NEW}" and [c for c in ops.calls if c[0] != "trial"] == []
    assert not any(SU.paused(cfg).values()) and up.load()["auto_failed"] == []
    return job


# ------------------------------------------------------------------ the way back

def test_the_button_goes_back_by_an_updates_own_steps_and_keeps_settings_and_database(pc, key):
    cfg, origin, deploy, ops, up = pc
    put(cfg, work="done since the update")
    toml = Path(ops.toml).read_bytes()
    back = up.status()["back"]
    assert back["tag"] == f"v{OLD}" and f"Go back from v{NEW} to v{OLD}" in back["says"][0]
    assert any("settings" in x and "database" in x for x in back["says"])
    key.clear()
    ops.busy_left = ["1 session(s) working"]
    assert up.back(f"v{OLD}")["ok"]
    assert up.status()["back"] == {} and up.status()["cancellable"]
    job = up.run_job()
    assert job["phase"] == "verifying_client" and at(deploy) == f"v{OLD}", job
    assert key == [(f"v{OLD}", g(origin, "rev-parse", f"v{OLD}"))]       # the same check of the signature
    assert ops.calls == [("trial", g(origin, "rev-parse", f"v{OLD}"))] * 2 + [("smoke", str(deploy)), ("restart", "coordinator"),
                         ("restart", "supervisor"), ("restart_client", str(deploy))]
    assert all(SU.paused(cfg).values())                                   # the same quiet moment
    assert not (deploy / "only_new.py").exists() and os.path.isfile(job["backup"])
    text = " | ".join(x["text"] for x in job["log"])
    assert "waiting: 1 session(s) working" in text and "can read this machine's settings and database" in text
    # the older client finishes it
    up2, m2 = SU.updater(cfg, ops, current=OLD)
    done = up2.run_job()
    assert done["status"] == "done" and done["log"][-1]["text"] == f"went back to v{OLD}" and not done["error"]
    assert not any(SU.paused(cfg).values())
    s = db(cfg)
    assert s.meta("work") == "done since the update"
    s.conn.close()
    assert Path(ops.toml).read_bytes() == toml
    assert up2.status()["history"][0]["back"] is True and up2.status()["installed"] == OLD
    # automatic updates do not undo it, and do take a later release; Update now takes the one that was left
    up2._spawn = lambda: None
    cfg["client"]["auto_update"] = True
    m2.update.latest = NEW
    assert up2.maybe_auto() is None
    m2.update.latest = NEXT
    assert up2.maybe_auto()["job"]["tag"] == f"v{NEXT}" and up2.cancel()["ok"]
    assert up2.start(f"v{NEW}")["ok"] and up2.run_job()["phase"] == "verifying_client" and at(deploy) == f"v{NEW}"


def test_it_is_never_taken_back_to_what_it_left_when_a_newer_one_is_out_already(pc):
    cfg, _o, _d, ops, up = pc
    u = up.mgr.update                                 # the last check is old: it is asked again
    u.poll = lambda: u.__dict__.update(latest=NEXT) or u.snapshot()
    assert up.back(f"v{OLD}")["ok"] and up.run_job()["phase"] == "verifying_client"
    assert up.load()["auto_failed"] == [f"v{NEW}", f"v{NEXT}"]
    # the same step again after a stop keeps what it noted, so an undone way back can take it out
    d = up.load()
    up._leave_out(d)
    assert d["job"]["left_out"] == [f"v{NEW}", f"v{NEXT}"] == d["auto_failed"]


def test_no_answer_about_the_newest_release_is_said_when_automatic_updates_are_on(pc):
    cfg, _o, _d, ops, up = pc
    cfg["client"]["auto_update"] = True
    up.mgr.update.poll = lambda: {"latest": NEW, "error": "no connection"}
    assert up.back(f"v{OLD}")["ok"]
    assert "could not be asked for just now" in " | ".join(x["text"] for x in up.run_job()["log"])


def test_no_older_file_is_missing_while_a_newer_one_is_written(pc, monkeypatch):
    """The older files are written first, and only then are the newer release's own deleted."""
    cfg, _o, deploy, ops, up = pc
    real, seen = U.git, []

    def git(repo, *args, **kw):
        if "--detach" in args and "checkout" in args:
            seen.append(((deploy / "only_new.py").exists(), (deploy / "app.py").read_text(encoding="utf-8")))
        return real(repo, *args, **kw)
    monkeypatch.setattr(U, "git", git)
    assert up.back(f"v{OLD}")["ok"] and up.run_job()["phase"] == "verifying_client"
    assert seen == [(True, "one\n")] and not (deploy / "only_new.py").exists()
    assert g(deploy, "status", "--porcelain") == ""


@pytest.mark.parametrize("step", ["files", "checkout"])
def test_a_stop_during_the_checkout_goes_on_or_back(pc, monkeypatch, step):
    cfg, _o, deploy, ops, up = pc
    real = U.git

    def cut(repo, *args, **kw):
        if "checkout" in args and ("--detach" in args) == (step == "checkout"):
            if step == "files":                       # half of them
                (deploy / "app.py").write_text("one\n", encoding="utf-8")
            raise KeyboardInterrupt
        return real(repo, *args, **kw)
    with monkeypatch.context() as m:
        m.setattr(U, "git", cut)
        assert up.back(f"v{OLD}")["ok"]
        with pytest.raises(KeyboardInterrupt):
            up.run_job()
    job = up.load()["job"]
    assert job["phase"] == "installing" and at(deploy) == f"v{NEW}"
    # put back from there, and then gone on with
    U.put_back(str(deploy), job["prior_sha"], job["sha"])
    assert g(deploy, "status", "--porcelain") == "" and (deploy / "only_new.py").exists()
    up2, _m = SU.updater(cfg, ops, current=NEW)
    assert up2.run_job()["phase"] == "verifying_client" and at(deploy) == f"v{OLD}"
    assert g(deploy, "status", "--porcelain") == ""


def test_the_page_may_ask_often_without_starting_git_each_time(pc, monkeypatch):
    cfg, _o, deploy, ops, up = pc
    asked = []
    real = up.previous
    monkeypatch.setattr(up, "previous", lambda d=None: asked.append(1) or real(d))
    assert [up.status()["back"]["tag"] for _ in range(5)] == [f"v{OLD}"] * 5 and len(asked) == 1
    d = up.load()
    d["installs"], d["history"] = [], []
    up.save(d)                                        # the notes changed: read again
    assert "why" in up.status()["back"] and len(asked) == 2


def test_settings_the_older_release_does_not_know_stay_and_are_named(pc, monkeypatch):
    cfg, _o, _d, ops, up = pc
    assert up.back(f"v{OLD}")["ok"]
    job = up.run_job()
    text = " | ".join(x["text"] for x in job["log"])
    assert "1 setting(s) it does not know stay in the file" in text and "client.keep_update_backups" in text
    assert "keep_update_backups = 9" in Path(ops.toml).read_text(encoding="utf-8")


def test_a_second_press_goes_one_further_only_if_this_client_put_that_one_here(pc):
    cfg, _o, deploy, ops, up = pc
    up.back(f"v{OLD}"), up.run_job()
    up2, _m = SU.updater(cfg, ops, current=OLD)
    up2.run_job()
    back = up2.status()["back"]
    assert "tag" not in back and "not put here by an update" in back["why"]
    assert "not put here" in up2.back(f"v{NEW}")["error"] and at(deploy) == f"v{OLD}"


def test_ten_failed_tries_do_not_make_it_forget(pc):
    cfg, _o, _d, ops, up = pc
    for _ in range(U.HISTORY + 1):
        assert up.start("v9.9.9")["ok"] and up.run_job()["status"] == "failed"
    assert all(h["status"] == "failed" for h in up.load()["history"])
    assert up.status()["back"]["tag"] == f"v{OLD}"
    d = up.load()                                     # and notes from before this release are enough
    d.pop("installs")
    d["history"] = [{"id": "x", "status": "done", "tag": f"v{NEW}", "release": NEW, "sha": g(pc[2], "rev-parse", "HEAD"),
                     "prior_sha": "1" * 40, "prior_release": OLD, "ended_ts": 5}]
    up.save(d)
    assert up.status()["back"]["sha"] == "1" * 40


# ------------------------------------------------------------------ what is refused

def test_only_the_release_the_notes_name_can_be_asked_for(pc):
    cfg, origin, deploy, ops, up = pc
    for tag in ("v0.1.1", f"v{NEW}", f"v{NEXT}", "", "main"):
        got = up.back(tag)
        assert got.get("error") and "job" not in got, (tag, got)
    assert up.load()["job"] is None and ops.calls == []
    assert up.back(f"v{OLD}")["ok"] and "already running" in up.back(f"v{OLD}")["error"]


@pytest.mark.parametrize("change,why", [
    ({"prior_release": "0.181.371"}, "cannot finish going back"), ({"prior_release": "0.181.364"}, "by hand"),
    ({"prior_release": ""}, "not an older release"), ({"prior_release": NEXT}, "not an older release"),
    ({"sha": "2" * 40}, "not put here by an update")])
def test_what_is_not_known_to_be_an_older_signed_release_is_not_offered(pc, change, why):
    cfg, _o, _d, ops, up = pc
    d = up.load()
    d["history"] = []
    d["installs"][0].update(change)
    up.save(d)
    back = up.status()["back"]
    assert why in back["why"] and "tag" not in back and why in up.back(f"v{OLD}")["error"]


def test_without_a_pinned_release_key_it_is_not_offered(pc, monkeypatch):
    monkeypatch.setattr(U.RG, "key_pinned", lambda: False)
    assert "nothing says it is signed" in pc[4].status()["back"]["why"]


def test_a_bad_signature_stops_it(pc):
    BAD["why"] = "the signature is wrong"
    refused(pc, "the signature is wrong")


def test_a_tag_that_is_not_the_commit_that_was_here_stops_it(pc):
    d = pc[4].load()
    d["installs"][0]["prior_sha"] = d["history"][0]["prior_sha"] = g(pc[2], "rev-parse", "v0.1.1")
    pc[4].save(d)
    refused(pc, "is not the published")


def test_modified_files_stop_it(pc):
    (pc[2] / "app.py").write_text("mine\n", encoding="utf-8")
    refused(pc, "modified files")


@pytest.mark.parametrize("meta,why", [({"schema__obligations": "5"}, "at version 5, and the older release knows it up to 4"),
                                      ({"schema__brand_new": "1"}, "schema:brand_new is at version 1, and the older release "
                                                                   "does not know it")])
def test_a_database_the_older_release_cannot_read_stops_it_and_stays(pc, meta, why):
    put(pc[0], work="kept", **meta)
    job = refused(pc, why)
    assert "holds nothing done since" in job["error"] and "by hand" in job["error"]
    s = db(pc[0])
    assert s.meta("work") == "kept"
    s.conn.close()


def test_tables_the_older_release_knows_are_no_reason_even_when_they_came_later(pc):
    put(pc[0], schema__obligations="4", schema__evidence="1")
    assert pc[4].back(f"v{OLD}")["ok"] and pc[4].run_job()["phase"] == "verifying_client"


def test_settings_or_a_profile_the_older_release_does_not_accept_stop_it(pc, monkeypatch, tmp_path):
    toml = Path(pc[3].toml)
    text = toml.read_text(encoding="utf-8")
    toml.write_text(text + "[components.extra]\n", encoding="utf-8")
    monkeypatch.setattr(config, "validate", lambda cfg: [])               # the installed release takes it
    refused(pc, "unknown component 'extra'")
    monkeypatch.setattr(config, "validate", lambda cfg: ["unknown component 'extra'"])
    toml.write_text(text, encoding="utf-8")
    prof = tmp_path / "profiles" / "game" / "project.toml"
    prof.write_text(prof.read_text(encoding="utf-8") + "[new_table]\n", encoding="utf-8")
    refused(pc, "unknown table new_table")


def deployed(cfg, **automation):
    """What the router's pages deployed, as the coordinator keeps it."""
    d = Path(cfg["client"]["state_dir"]) / "config"
    d.mkdir(exist_ok=True)
    doc = {"format": "foundry.automation/1", "project": "game", "role_rules": {},
           "settings": {"automation": automation, "roles": {"implementer": "a", "reviewer": "b"}}}
    (d / "game.json").write_text(json.dumps({"project": "game", "rev": 7, "doc": doc}), encoding="utf-8")


@pytest.mark.parametrize("value", [True, False])
def test_a_router_setting_the_older_release_does_not_know_stops_it_also_when_it_is_off(pc, value):
    cfg, _o, deploy, ops, up = pc
    deployed(cfg, max_agents=2, session_search=value)
    kept = Path(cfg["client"]["state_dir"], "config", "game.json")
    before = kept.read_bytes()
    job = refused(pc, "It does not take: automation.session_search.")
    # steps that work on this release's page, and on that of a router that is older than the client
    assert "press the round arrow beside it" in job["error"] and \
        "If there is no arrow: change the value, press the arrow that appears, and deploy." in job["error"]
    assert "'game'" in job["error"] and "max_agents" not in job["error"]
    assert kept.read_bytes() == before
    deployed(cfg, max_agents=2)                       # back to its default: it is out of the store
    assert up.back(f"v{OLD}")["ok"] and up.run_job()["phase"] == "verifying_client"


def test_it_is_asked_for_a_profile_that_is_part_of_the_release_too(pc):
    cfg, _o, deploy, ops, up = pc
    cfg["workspace"]["profiles"] = str(deploy / "foundry_coordinator" / "projects")
    d = Path(cfg["client"]["state_dir"]) / "config"
    deployed(cfg, session_search=True)
    (d / "own.json").write_text((d / "game.json").read_text(encoding="utf-8").replace('"game"', '"own"'), encoding="utf-8")
    got = ops.trial(str(deploy), g(deploy, "rev-parse", f"v{OLD}"))
    assert [(x["project"], x["keys"]) for x in got["stored"].values()] == [("own", ["automation.session_search"])]


def test_a_setting_that_came_while_it_waited_is_seen_before_anything_changes(pc):
    cfg, _o, deploy, ops, up = pc
    ops.busy_left = ["1 session(s) working"]
    up.sleep = lambda s: deployed(cfg, session_search=True)
    assert up.back(f"v{OLD}")["ok"]
    job = up.run_job()
    assert job["status"] == "failed" and "automation.session_search" in job["error"], job
    assert at(deploy) == f"v{NEW}" and not [c for c in ops.calls if c[0] != "trial"] and not any(SU.paused(cfg).values())


def test_an_agent_config_that_starts_what_the_older_release_lacks_stops_it(pc, tmp_path):
    cfg, _o, deploy, ops, up = pc
    kilo = tmp_path / "ws" / "kilo.jsonc"
    kilo.write_text('{"mcp": {"foundry-past": {"command": ["py", "-P", "-m",\n "foundry_coordinator.session_search"]}}}',
                    encoding="utf-8")
    assert "kilo.jsonc" in refused(pc, "still starts foundry_coordinator.session_search")["error"]
    kilo.write_text('{"mcp": {"foundry-past": {"command": ["foundry-client", "find"]}}}', encoding="utf-8")
    refused(pc, "still starts foundry_coordinator.session_search")        # as an installed client writes it
    kilo.write_text('{"mcp": {"x": {"command": ["py", "-m", "foundry_coordinator.store"]}}}', encoding="utf-8")
    assert up.back(f"v{OLD}")["ok"] and up.run_job()["phase"] == "verifying_client"


def test_a_live_tracks_config_counts_too(pc, tmp_path):
    f = tmp_path / "track.jsonc"
    f.write_text('{"mcp": {"foundry-past": {"command": ["py", "-m", "foundry_coordinator.session_search"]}}}', encoding="utf-8")
    s = db(pc[0])
    s.x("INSERT INTO tracks (project_id, name, state, data) VALUES ('game','t1','running',?)",
        (json.dumps({"kilo_config": str(f)}),))
    s.conn.close()
    refused(pc, "track.jsonc still starts")


def test_the_real_way_of_starting_a_project_refuses_it_too(tmp_path):
    """The same with this release's own code as the older one, without the setting."""
    repo = tmp_path / "r"
    shutil.copytree(ROOT / "foundry_coordinator", repo / "foundry_coordinator", ignore=shutil.ignore_patterns("__pycache__"))
    for d in ("foundry_automation", "foundry_client", "foundry_platform"):
        shutil.copytree(ROOT / d, repo / d, ignore=shutil.ignore_patterns("__pycache__"))
    (repo / "foundry_router").mkdir()
    (repo / "foundry_router" / "__init__.py").write_text('__version__ = "0.0.1"\n', encoding="utf-8")
    f = repo / "foundry_automation" / "schema.py"
    text = f.read_text(encoding="utf-8")
    assert text.count('    "session_search": False,\n') == 1
    f.write_text(text.replace('    "session_search": False,\n', ""), encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    SU.commit(repo, {}, "older")
    (tmp_path / "ws").mkdir()
    prof = tmp_path / "p" / "game"
    prof.mkdir(parents=True)
    (prof / "project.toml").write_text(PROFILE % (tmp_path / "ws").as_posix(), encoding="utf-8")
    cfg = {"client": {"state_dir": str(tmp_path / "state")}}
    (tmp_path / "state").mkdir()
    deployed(cfg, session_search=False, max_agents=2)
    got = GB.trial(U.git, sys.executable, str(repo), g(repo, "rev-parse", "HEAD"), "", str(tmp_path / "p"), str(tmp_path / "state"))
    assert "error" not in got, got
    assert [x["keys"] for x in got["stored"].values()] == [["automation.session_search"]], got
    why, _ = GB.look(got, "", {}, str(tmp_path / "p"), str(tmp_path / "state"))
    assert "would run it without any of them" in why


def test_a_file_put_into_the_checkout_by_hand_is_not_replaced(pc):
    cfg, origin, deploy, ops, up = pc
    (deploy / "only_old.py").write_text("mine\n", encoding="utf-8")
    refused(pc, "only_old.py")
    assert (deploy / "only_old.py").read_text(encoding="utf-8") == "mine\n"


def changed_shape(tmp_path, old, new, more={}):
    """A checkout at a release whose files have another shape than the one before."""
    repo = tmp_path / "r"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for k, v in (("core.autocrlf", "false"), ("user.name", "t"), ("user.email", "t@example.com"), *more.items()):
        g(repo, "config", k, v)
    shas = []
    for files in (old, new):
        for f in g(repo, "ls-files").splitlines():
            g(repo, "rm", "-q", f)
        for rel, text in files.items():
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        g(repo, "add", "-A")
        g(repo, "commit", "-q", "-m", "x")
        shas.append(g(repo, "rev-parse", "HEAD"))
    return repo, shas


def test_a_folder_the_newer_release_made_of_a_file_is_not_called_put_in_by_hand(tmp_path):
    repo, (old, new) = changed_shape(tmp_path, {"a": "1\n", "keep": "k\n"}, {"a/x.py": "2\n", "keep": "k\n"},
                                     {"core.ignorecase": "false"})     # as on Linux: git is stricter there
    assert U.in_the_way(str(repo), "HEAD", old) == []
    (repo / "a" / "mine.txt").write_text("mine\n", encoding="utf-8")      # git would delete it with the folder
    assert U.in_the_way(str(repo), "HEAD", old) == ["a"]
    (repo / "a" / "mine.txt").unlink()
    U.move_to(str(repo), old)
    assert g(repo, "rev-parse", "HEAD") == old and (repo / "a").read_text(encoding="utf-8") == "1\n" and g(repo, "status", "--porcelain") == ""


def test_an_undo_keeps_a_file_whose_name_changed_only_its_case(tmp_path):
    """Where capitals make no difference (Windows), taking away the new name took the file put back."""
    repo, (old, new) = changed_shape(tmp_path, {"Read.md": "same\n", "b": "1\n"}, {"read.md": "same\n", "b": "2\n"})
    U.move_to(str(repo), old)
    U.write_over(str(repo), new)                                       # cut off in the middle of the change to `new`
    U.put_back(str(repo), old, new)
    assert g(repo, "status", "--porcelain") == "" and (repo / "Read.md").read_text(encoding="utf-8") == "same\n"


def test_a_file_modified_while_it_waited_stops_it(pc):
    """The last step is forced, so nobody's change may be there when it begins."""
    cfg, _o, deploy, ops, up = pc
    ops.busy_left = ["1 session(s) working"]
    up.sleep = lambda s: (deploy / "only_new.py").write_text("mine\n", encoding="utf-8")
    assert up.back(f"v{OLD}")["ok"]
    job = up.run_job()
    assert job["phase"] != "verifying_client" and "modified meanwhile: only_new.py" in str(job), job
    assert at(deploy) == f"v{NEW}" and (deploy / "only_new.py").read_text(encoding="utf-8") == "mine\n"


def test_a_project_the_older_release_has_no_adapter_for_stops_it(pc, tmp_path):
    cfg, _o, deploy, ops, up = pc
    prof = tmp_path / "profiles" / "game" / "project.toml"
    text = prof.read_text(encoding="utf-8")
    prof.write_text(text + '[adapter]\nmodule = "foundry_coordinator.projects.newkind.adapter:NewKind"\n', encoding="utf-8")
    job = refused(pc, "cannot run project 'game': it has no foundry_coordinator.projects.newkind.adapter.")
    assert "remove-project game" in job["error"] and "round arrow" not in job["error"]
    for mod in ("foundry_coordinator.store:Store", "foundry_coordinator.store", "foundry_coordinator", "my_own.adapter:Mine"):      # there, a package, not Foundry's
        prof.write_text(text + f'[adapter]\nmodule = "{mod}"\n', encoding="utf-8")
        got = ops.trial(str(deploy), g(deploy, "rev-parse", f"v{OLD}"))
        assert GB.look(got, "", {}, cfg["workspace"]["profiles"], cfg["client"]["state_dir"])[0] == "", mod


def test_a_release_that_cannot_be_tried_is_refused(pc, monkeypatch):
    monkeypatch.setattr(pc[3], "trial", lambda deploy, sha: {"error": "ImportError: no"}, raising=False)
    refused(pc, "ImportError: no")


def test_no_quiet_moment_gives_up_as_an_update_does(pc):
    cfg, _o, deploy, ops, up = pc
    t = [0.0]
    up.clock, up.sleep = (lambda: t[0]), (lambda s: t.__setitem__(0, t[0] + 60))
    ops.busy_left = ["2 session(s) working"] * 1000
    assert up.back(f"v{OLD}")["ok"]
    job = up.run_job()
    assert job["status"] == "failed" and "no gap within" in job["error"] and at(deploy) == f"v{NEW}"
    assert not any(SU.paused(cfg).values())


# ------------------------------------------------------------------ it fails half way

@pytest.mark.parametrize("how", ["coordinator", "smoke", "client"])
def test_a_half_made_way_back_is_undone(pc, how):
    cfg, _o, deploy, ops, up = pc
    put(cfg, work="kept")
    if how == "coordinator":
        ops.new_release = NEW                         # the older one never beats
    elif how == "smoke":
        ops.smoke_err = "ImportError: no"
    assert up.back(f"v{OLD}")["ok"]
    job = up.run_job()
    if how == "client":                               # the helper wrote this and put the checkout back
        d = up.load()
        assert d["auto_failed"] == [f"v{NEW}"]
        d["job"]["client_failed"] = "the new client did not answer"
        up.save(d)
        job = SU.updater(cfg, ops, current=NEW)[0].run_job()
    assert job["status"] == "rolled_back" and job["log"][-1]["text"].startswith("going back failed"), job
    assert at(deploy) == f"v{NEW}" and not any(SU.paused(cfg).values())
    assert up.load()["auto_failed"] == [] and up.status()["back"]["tag"] == f"v{OLD}"
    s = db(cfg)
    assert s.meta("work") == "kept"
    s.conn.close()


# ------------------------------------------------------------------ the trial, the page, the route

def test_the_trial_leaves_nothing_behind_and_changes_nothing(pc, tmp_path, monkeypatch):
    cfg, _o, deploy, ops, up = pc
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp))
    before = (at(deploy), g(deploy, "status", "--porcelain"), Path(ops.toml).read_bytes())
    got = ops.trial(str(deploy), g(deploy, "rev-parse", f"v{OLD}"))
    assert got["tables"] == {"schema_version": 1, "schema:obligations": 4, "schema:evidence": 1}, got
    assert got["profiles"] == {} and got["unknown"] == ["client.keep_update_backups"]
    assert list(tmp.iterdir()) == []
    assert before == (at(deploy), g(deploy, "status", "--porcelain"), Path(ops.toml).read_bytes())
    # the newer release's own profiles go back with it: they are not asked about
    cfg["workspace"]["profiles"] = str(deploy / "foundry_coordinator" / "projects")
    assert ops.trial(str(deploy), g(deploy, "rev-parse", f"v{OLD}"))["profiles"] == {}


def test_the_route_takes_only_the_release_that_was_shown(pc):
    cfg, _o, deploy, ops, up = pc
    for n in cfg["components"]:
        cfg["components"][n]["enabled"] = False
    m = Manager(cfg, popen=lambda argv, **kw: None)
    m.updater._spawn = lambda: None
    c = TestClient(api.create_app(m, "t" * 40), base_url="http://127.0.0.1")
    h = {"X-Client-Token": "t" * 40}
    shown = c.get("/api/status", headers=h).json()["self_update"]["back"]
    assert shown["tag"] == f"v{OLD}" == c.get("/api/update", headers=h).json()["back"]["tag"]
    assert c.post("/api/update/back", json={"tag": shown["tag"]}).status_code in (401, 403)
    for body in ({}, [], {"tag": ""}, {"tag": 5}):
        assert c.post("/api/update/back", json=body, headers=h).status_code == 400
    assert c.post("/api/update/back", json={"tag": "v0.1.1"}, headers=h).status_code == 409
    # Update now with the older tag still does not go back
    assert c.post("/api/update/apply", json={"tag": f"v{OLD}"}, headers=h).status_code == 200
    m.updater.ops = ops
    assert "not newer" in m.updater.run_job()["error"]
    r = c.post("/api/update/back", json={"tag": shown["tag"]}, headers=h)
    assert r.status_code == 200 and r.json()["job"]["back"] is True
    assert c.post("/api/update/cancel", headers=h).json()["ok"] and at(deploy) == f"v{NEW}"


def test_the_page_asks_first_and_nothing_else_starts_it():
    page = (ROOT / "foundry_client/static/client.html").read_text(encoding="utf-8")
    assert 'data-do="update-back"' in page and '"update/back", "POST", {tag: bk.tag}' in page
    assert 'if (!bk.tag || !confirm(bk.says.join("\\n\\n"))) return;' in page
    callers = [p.name for p in sorted((ROOT / "foundry_client").glob("*.py"))
               if "updater.back(" in p.read_text(encoding="utf-8")]
    assert callers == ["api.py"]


# ------------------------------------------------------------------ an older release's real client

OLD_CLIENT = r'''
import json, os, sys
from pathlib import Path
from foundry_client import selfupdate as U
from tests.client import test_selfupdate_v257 as SU
tree, cfg, deploy, old = Path(sys.argv[1]), json.load(open(sys.argv[2], encoding="utf-8")), sys.argv[3], sys.argv[4]
assert Path(U.__file__).resolve().is_relative_to(tree.resolve())
up, m = SU.updater(cfg, SU.FakeOps(cfg, deploy), current=old)
done = up.run_job()
up._spawn = lambda: None
cfg["client"]["auto_update"] = True
m.update.latest = sys.argv[5]
print(json.dumps({"job": done, "auto": up.maybe_auto(), "paused": SU.paused(cfg)}))
'''


def test_the_oldest_client_it_goes_back_to_finishes_the_job(pc, tmp_path):
    cfg, _o, deploy, ops, up = pc
    r = subprocess.run(["git", "-C", str(ROOT), "archive", f"v{GB.FIRST}", "foundry_client", "foundry_coordinator",
                        "foundry_platform", "foundry_router", "foundry_automation", "foundry_training",
                        "tests/__init__.py", "tests/release_key.py", "tests/client"], capture_output=True)
    if r.returncode:
        pytest.skip(f"no v{GB.FIRST} in this clone")
    assert up.back(f"v{OLD}")["ok"] and up.run_job()["phase"] == "verifying_client"
    tree = tmp_path / "t"
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as t:
        t.extractall(tree, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))
    (tmp_path / "go.py").write_text(OLD_CLIENT, encoding="utf-8")
    (tmp_path / "cfg.json").write_text(json.dumps(cfg), encoding="utf-8")
    r = subprocess.run([sys.executable, str(tmp_path / "go.py"), str(tree), str(tmp_path / "cfg.json"), str(deploy),
                        OLD, NEW], cwd=tree, capture_output=True, text=True, encoding="utf-8", timeout=240,
                       env={**os.environ, "PYTHONPATH": str(tree), "PYTHONIOENCODING": "utf-8"})
    assert r.returncode == 0, r.stdout + r.stderr
    got = json.loads(r.stdout.strip().splitlines()[-1])
    assert got["job"]["status"] == "done" and got["job"]["log"][-1]["text"] == f"went back to v{OLD}"
    assert not any(got["paused"].values()) and got["auto"] is None        # and it does not take it again by itself
