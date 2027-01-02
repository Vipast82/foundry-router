"""A project and its sprints from a plan agreed in the operator chat (v0.181.434): the command that puts
them together and makes them, the Foundry Client's part, and the coordinator's list of repo changes. Real git
repositories, no model, no network."""

import copy
import json
import os
import subprocess
import sys

import pytest

import foundry_platform as PLAT
from foundry_automation import talk_plan as TP
from foundry_client import config, relay
from foundry_client import talk_projects as TC
from foundry_coordinator import agent_config as AC
from foundry_coordinator import cli, newproject
from foundry_coordinator import prep_queue as PQ
from foundry_coordinator import talk_project as T
from foundry_coordinator import talk_sprint as TS
from foundry_coordinator.control import ControlChannel
from tests.coordinator.helpers import coordinator, git
from tests.stand_in import stand_in

ONE = {"title": "Read a list", "what": "Reads a text file.\nOne line is one item.",
       "done_when": ["an empty file gives an empty list"], "files": ["src/my_tool/read.py", "tests/test_read.py"]}
TWO = {"title": "Count – the items", "what": "Prints how many there are.", "done_when": ["three lines print 3"],
       "files": ["src/my_tool/__main__.py"], "after": ["1"]}
PLAN = {"kind": "project", "id": "my-tool", "name": "My tool", "sprints": [ONE, TWO]}


@pytest.fixture()
def pc(tmp_path, monkeypatch):
    """A machine with a game of its own, its settings, and a place for new projects."""
    for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(k, "test")
    for k in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(k, "test@example.com")
    monkeypatch.setattr(AC, "installed_version", lambda *a: "")
    for d in ("profiles/game", "game", "state", "release"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "profiles" / "game" / "project.toml").write_text(
        f'id = "game"\n[workspace]\npath = {json.dumps(str(tmp_path / "game"))}\n[foundry]\n'
        'url = "http://192.0.2.1:11435"\nkey_env = "FOUNDRY_COORDINATOR_KEY"\n', encoding="utf-8")
    (tmp_path / "game" / "kilo.jsonc").write_text(json.dumps({"provider": {"foundry": {
        "options": {"baseURL": "http://192.0.2.1:11435/v1", "apiKey": "{env:SOME_KEY}"},
        "models": {"Foundry-Kilo-Implementer": {}, "Foundry-Kilo-Review": {}}}}}), encoding="utf-8")
    cfg = copy.deepcopy(config.DEFAULTS)
    cfg["client"]["state_dir"] = str(tmp_path / "state")
    cfg["workspace"].update(game=str(tmp_path / "game"), profiles=str(tmp_path / "profiles"), project="game",
                            deploy=str(tmp_path / "release"))
    cfg["components"]["opencode"]["enabled"] = True
    return Machine(tmp_path, cfg)


class Machine:
    """The client's manager, with the command run in this process."""

    def __init__(self, base, cfg):
        self.base, self.cfg, self.restarts, self.argv, self.want = base, cfg, [], [], True

    def run(self, argv, input=b"", **kw):
        self.argv = argv
        args = argv[argv.index("coordinator") + 1:]
        a = type("A", (), {"cmd": "new-project", "plan": "-", "live": "--live" in args})
        got = T.answer(json.loads(input), args[args.index("--state") + 1], [args[args.index("--profiles") + 1]], a.live)
        return subprocess.CompletedProcess(argv, 0, json.dumps(got).encode(), b"")

    def restart(self, name, force=False, only_wanted=False):
        if only_wanted and not self.want:
            return {"state": "stopped", "detail": "stopped", "want": False}
        self.restarts.append((name, force))
        return {"state": "running", "detail": "waits for a safe point", "want": True}

    def ask(self, plan=PLAN, made="", order="act-0001"):
        return TC.handle(self, {"action_id": order, "kind": TC.MAKE if made else TC.CHECK,
                                "payload": {"plan": plan, "made": made}})

    def there(self) -> set:
        return {str(p.relative_to(self.base)) for p in self.base.rglob("*")
                if ".git" not in p.parts and p.relative_to(self.base).parts[:2] != ("state", "talk")}


def test_a_check_writes_nothing_and_the_yes_makes_exactly_that(pc):
    before = pc.there()
    status, _, got = pc.ask()
    assert status == "applied", got
    card, made = got["card"], got["made"]
    assert pc.there() == before and pc.restarts == [] and not (pc.base / "state" / "talk").exists()
    root = pc.base / "foundry-projects" / "my-tool"
    assert os.path.normcase(card["folder"]) == os.path.normcase(os.path.realpath(root))
    assert [s["id"] for s in card["sprints"]] == ["S-1", "S-2"] and card["sprints"][1]["after"] == ["S-1"]
    assert "tests/acceptance/S-1/test_s_1.py" in card["sprints"][0]["files"]
    assert pc.ask()[2]["made"] == made                     # the same again, to the byte

    status, _, out = pc.ask(made=made)
    assert status == "applied" and out["stage"] == "made" and out["made"] == made, out
    assert pc.restarts == [("coordinator", False)]
    assert git(root, "status", "--porcelain") == "" and git(root, "remote") == ""
    assert sorted(git(root, "ls-files").splitlines()) == card["files"]
    assert git(root, "log", "--format=%s").strip() == "Start My tool"
    spec = (root / "docs" / "sprints" / "S-1.md").read_bytes().decode("utf-8")
    assert spec == card["sprints"][0]["text"] and ONE["what"] in spec and "- " + ONE["done_when"][0] in spec
    r = subprocess.run([sys.executable, str(root / "run.py")], capture_output=True, text=True)
    assert r.returncode == 0 and "My tool" in r.stdout and card["try"].count("run.py") == 2

    # the coordinator takes it up at its next start, and nothing starts by itself
    [prof] = [p for p in cli.load_profiles([str(pc.base / "profiles")], str(pc.base / "state"), refused=[])
              if p.id == "my-tool"]
    assert prof.raw["publish"]["mode"] == "none" and prof.raw["foundry"]["url"] == "http://192.0.2.1:11435"
    assert "SOME_KEY" not in (root.parent.parent / "profiles" / "my-tool" / "project.toml").read_text("utf-8")
    c = coordinator(pc.base, [pc.base / "profiles" / "my-tool" / "project.toml"], {"my-tool": {}})
    assert c.projects["my-tool"].adapter.list_tasks() == ["S-1", "S-2"] and c.store.tasks("my-tool") == []


def test_the_same_order_makes_it_once_and_another_finds_it_there(pc):
    made = pc.ask()[2]["made"]
    first = pc.ask(made=made)[2]
    sha = git(pc.base / "foundry-projects" / "my-tool", "rev-parse", "HEAD")
    assert {k: v for k, v in pc.ask(made=made)[2].items() if k != "restart"} == \
        {k: v for k, v in first.items() if k != "restart"}
    status, say, _ = pc.ask(made=made, order="act-0002")
    assert status == "failed" and "already exists" in say
    assert git(pc.base / "foundry-projects" / "my-tool", "rev-parse", "HEAD") == sha


@pytest.mark.parametrize("what", ["plan", "provider", "router", "port", "folder", "file"])
def test_any_difference_to_the_card_makes_nothing(pc, what, monkeypatch, tmp_path):
    made, plan = pc.ask()[2]["made"], copy.deepcopy(PLAN)
    if what == "plan":
        plan["sprints"][0]["done_when"][0] += "!"
    elif what == "provider":
        p = pc.base / "game" / "kilo.jsonc"
        p.write_text(p.read_text("utf-8").replace("/v1", "/v2"), encoding="utf-8")
    elif what == "router":
        p = pc.base / "profiles" / "game" / "project.toml"
        p.write_text(p.read_text("utf-8").replace("192.0.2.1", "192.0.2.9"), encoding="utf-8")
    elif what == "port":
        pc.cfg["components"]["opencode"]["port"] = 4321
    elif what == "folder":
        pc.cfg["workspace"]["new_projects"] = str(pc.base / "elsewhere")
    else:
        real = newproject.render_one
        monkeypatch.setattr(newproject, "render_one", lambda rel, *a: real(rel, *a) + (
            b"\n" if rel == "pytest.ini" else b""))
    before = pc.there()
    status, say, _ = pc.ask(plan, made)
    assert status == "failed" and "Nothing was made" in say and "new check" in say
    assert pc.there() == before and pc.restarts == []


@pytest.mark.parametrize("pid", ["con", "nul", "com1", "lpt9", "aux", "A", "x", "My-Tool", "my tool", "..",
                                 "a/b", "game", "roblox", "software"])
def test_names_that_cannot_be(pc, pid):
    before = pc.there()
    status, say, _ = pc.ask({**PLAN, "id": pid})
    assert status == "rejected" and say and pc.there() == before


def test_the_command_refuses_a_windows_name_too(pc, tmp_path, capsys):
    args = ["new-project", "--id", "com1", "--repo", str(tmp_path / "x"), "--kit", "python"]
    assert cli.main(args) == 2 and "Windows" in capsys.readouterr().err and not (tmp_path / "x").exists()
    with pytest.raises(SystemExit):                       # as it always asked for its options
        cli.main(["new-project", "--id", "a-tool"])
    assert "--repo, --kit" in capsys.readouterr().err


def test_where_a_project_never_goes(pc):
    for base in ("game", "game/sub", "profiles", "state", "release", "."):
        pc.cfg["workspace"]["new_projects"] = str(pc.base / base)
        plan = {**PLAN, "id": "release"} if base == "." else PLAN
        status, say, _ = pc.ask(plan)
        assert status == "rejected" and ("another use" in say or "already" in say), base
    pc.cfg["workspace"]["new_projects"] = "not/a/whole/path"
    assert "whole path" in pc.ask()[1]
    pc.cfg["workspace"].update(new_projects="", game="")
    assert "set the folder for new projects" in pc.ask()[1]


def test_an_existing_folder_is_left_alone_even_an_empty_one(pc):
    there = pc.base / "foundry-projects" / "My-Tool"
    there.mkdir(parents=True)
    status, say, _ = pc.ask()
    assert status == "rejected" and "My-Tool is there already" in say and list(there.iterdir()) == []


def test_what_is_missing_on_the_pc_is_said(pc):
    pc.cfg["components"]["opencode"]["enabled"] = False
    assert "OpenCode" in pc.ask()[1]
    pc.cfg["components"]["opencode"]["enabled"] = True
    (pc.base / "game" / "kilo.jsonc").write_text('{"provider": {"foundry": {"models": {"Other": {}}}}}')
    assert "Foundry-Kilo-Implementer" in pc.ask()[1]
    pc.cfg["workspace"]["project"] = ""
    assert "coordinator project" in pc.ask()[1]


def test_a_making_that_was_cut_off_leaves_nothing_of_its_own_and_keeps_the_rest(pc, monkeypatch):
    made = pc.ask()[2]["made"]
    before = pc.there()
    root = pc.base / "foundry-projects" / "my-tool"

    class Cut(BaseException):
        pass

    for at in ("init", "add", "commit"):
        real = T._git

        def git_(path, *args, **kw):
            if at in args:
                raise Cut()
            return real(path, *args, **kw)
        with monkeypatch.context() as m:
            m.setattr(T, "_git", git_)
            m.setattr(T, "_end", lambda j, why: {})              # the process is gone: no word, no clean-up
            with pytest.raises(Cut):
                pc.ask(made=made, order=f"act-{at}")
        assert root.is_dir()
        if at == "add":                                          # the owner looked in and wrote something
            (root / "README.md").write_text("mine", encoding="utf-8")
        status, say, got = pc.ask(made=made, order=f"act-{at}")
        assert status == "failed" and got["stage"] == "nothing" and "stopped half way" in say
        if at == "add":
            assert (root / "README.md").read_text() == "mine" and "README.md" in say
            assert [p.name for p in root.iterdir()] == ["README.md"]
            (root / "README.md").unlink()
            root.rmdir()
        assert pc.there() - {"foundry-projects"} == before
    assert pc.ask(made=made, order="act-last")[0] == "applied"


def test_a_stop_after_the_commit_keeps_it_and_says_what_is_missing(pc, monkeypatch):
    made = pc.ask()[2]["made"]
    with monkeypatch.context() as m:
        m.setattr(T.os, "rename", lambda *a: (_ for _ in ()).throw(OSError("in use")))
        status, say, got = pc.ask(made=made)
    assert status == "failed" and got["stage"] == "part" and "project.draft.toml" in say and pc.restarts == []
    root = pc.base / "foundry-projects" / "my-tool"
    assert git(root, "log", "--format=%s").strip() == "Start My tool"
    assert pc.ask(made=made)[2]["say"] == say and (root / "run.py").is_file()


def test_a_stopped_coordinator_stays_stopped(pc):
    made = pc.ask()[2]["made"]
    pc.want = False
    status, say, got = pc.ask(made=made)
    assert status == "applied" and got["stage"] == "made" and pc.restarts == []
    assert got["stopped"] is True and "is stopped and was left so" in say and "Start" in say and got["say"] == say


def test_the_client_s_restart_leaves_a_stopped_one_alone(pc, monkeypatch):
    from foundry_client.manager import Manager
    started = []
    m = Manager(pc.cfg, popen=lambda argv, **kw: started.append(argv) or (_ for _ in ()).throw(OSError("none")))
    monkeypatch.setattr(m, "step", lambda: None)
    st = m.restart("coordinator", only_wanted=True)
    assert st["want"] is False and not m.procs["coordinator"].pending_restart and not started
    m.procs["coordinator"].want = True
    assert m.restart("coordinator", only_wanted=True)["want"] is True and m.procs["coordinator"].pending_restart
    m.procs["coordinator"].want, m.procs["coordinator"].pending_restart = False, ""
    m.restart("coordinator")                                     # the page's own button: as it was
    assert m.procs["coordinator"].want is True


def pc_git(pc, monkeypatch, text):
    f = pc.base / "gitconfig"
    f.write_text(text, encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(f))


def test_hooks_of_the_pc_do_not_touch_the_first_commit(pc, monkeypatch):
    hooks = pc.base / "hooks"
    hooks.mkdir()
    stand_in(hooks / "pre-commit", "#!/bin/sh\necho x > added.txt\necho x >> run.py\ngit add -A\n")
    pc_git(pc, monkeypatch, f"[core]\n\thooksPath = {hooks.as_posix()}\n\tautocrlf = true\n")
    _, _, got = pc.ask()
    status, _, out = pc.ask(made=got["made"])
    root = pc.base / "foundry-projects" / "my-tool"
    assert status == "applied" and out["stage"] == "made", out
    assert sorted(git(root, "ls-files").splitlines()) == got["card"]["files"] and not (root / "added.txt").exists()


def test_a_first_commit_that_is_not_the_card_s_is_said_and_not_switched_on(pc, monkeypatch):
    (pc.base / "attributes").write_text("run.py filter=odd\n", encoding="utf-8")
    pc_git(pc, monkeypatch, f"[core]\n\tattributesFile = {(pc.base / 'attributes').as_posix()}\n"
                            "[filter \"odd\"]\n\tclean = sed s/python/snake/\n")
    made = pc.ask()[2]["made"]
    status, say, out = pc.ask(made=made)
    assert status == "failed" and out["stage"] == "part" and "(run.py)" in say and pc.restarts == []
    assert not (pc.base / "profiles" / "my-tool" / "project.toml").exists()


@pytest.mark.parametrize("name", ["foundry-projects", "my-tool"])
def test_an_empty_folder_made_at_that_moment_stays(pc, monkeypatch, name):
    made = pc.ask()[2]["made"]
    real = os.mkdir

    def mkdir(path, *a, **kw):
        real(path, *a, **kw)
        if os.path.basename(path) == name:                       # somebody was faster
            raise FileExistsError(path)
    with monkeypatch.context() as m:
        m.setattr(T.os, "mkdir", mkdir)
        status, _, out = pc.ask(made=made)
    root = pc.base / "foundry-projects"
    there = root if name == root.name else root / name
    assert status == "failed" and out["stage"] == "nothing"
    assert [os.path.basename(x) for x in out["left"]] == ([] if there == root else [root.name])
    assert there.is_dir() and list(there.iterdir()) == []


def test_headers_of_the_pc_s_own_file_are_named_and_never_copied(pc):
    f = pc.base / "game" / "kilo.jsonc"
    raw = json.loads(f.read_text("utf-8"))
    p = raw["provider"]["foundry"]
    p["options"]["headers"] = {"X-Key": "value-1", "X-Env": "{env:OTHER}"}
    p["models"]["Foundry-Kilo-Review"] = {"headers": {"X-Two": "value-2"}}
    f.write_text(json.dumps(raw), encoding="utf-8")
    _, _, got = pc.ask()
    assert got["card"]["agent_file"] == "opencode.jsonc"
    assert got["card"]["left_out"] == ["options.headers.X-Key", "options.headers.X-Env",
                                       "models.Foundry-Kilo-Review.headers.X-Two"]
    assert "value-" not in json.dumps(got)
    status, say, _ = pc.ask(made=got["made"])
    text = (pc.base / "foundry-projects" / "my-tool" / "opencode.jsonc").read_text("utf-8")
    assert status == "applied" and "X-Key" in say and "write them in yourself" in say
    assert not any(x in text for x in ("value-", "X-Key", "X-Env", "OTHER", "headers")) and "192.0.2.1" in text


def test_only_one_process_makes_at_a_time(pc):
    made = pc.ask()[2]["made"]
    (pc.base / "state" / "talk").mkdir()
    with PLAT.file_lock(str(pc.base / "state" / "talk" / "lock"), timeout=0):
        assert pc.ask(made=made)[0] == ""                      # no report: the router offers it again
        assert not (pc.base / "foundry-projects").exists()
    assert pc.ask(made=made)[0] == "applied"


def test_the_client_takes_the_orders_and_says_that_it_can(pc):
    sent = []
    pc.status = lambda: {}
    pc.procs = {}
    r = relay.Relay(pc, pc.cfg, "k", post=lambda path, body: sent.append((path, body)) or {}, log=lambda s: None)
    assert r._features() == ["stack_control", "project_by_talk"]
    r.handle({"action_id": "act-0009", "kind": TC.CHECK, "payload": {"plan": PLAN}})
    assert sent[-1][0].endswith("/act-0009/status") and sent[-1][1]["status"] == "applied"
    assert sent[-1][1]["result"]["card"]["id"] == "my-tool" and "new-project" in pc.argv
    pc.cfg["components"]["coordinator"]["enabled"] = False
    assert r._features() == ["stack_control"]


# ------------------------------------------------------------------ sprints

class Router:
    """What the coordinator asks the router for."""

    def __init__(self):
        self.queue, self.reports, self.beats = [], [], []

    def heartbeat(self, p):
        self.beats.append(p)

    def claim_actions(self, source_id, projects, limit=20):
        q, self.queue = self.queue, []
        return q

    def action_status(self, action_id, source_id, status, detail, result=None):
        self.reports.append({"id": action_id, "status": status, "detail": detail, "result": result or {}})


class Tool:
    """A project made by talking, with its coordinator running."""

    def __init__(self, pc):
        made = pc.ask()[2]["made"]
        assert pc.ask(made=made)[0] == "applied"
        self.root = pc.base / "foundry-projects" / "my-tool"
        self.c = coordinator(pc.base, [pc.base / "profiles" / "my-tool" / "project.toml"], {"my-tool": {}})
        self.P, self.router, self.n = self.c.projects["my-tool"], Router(), 0
        self.ch = ControlChannel(self.c, foundry=self.router, source_id="coordinator:t", heartbeat_every_s=0)

    def order(self, kind, sprints, made=""):
        self.n += 1
        aid = f"act-s{self.n}"
        self.router.queue.append({"action_id": aid, "kind": kind, "project_id": "my-tool", "task_id": "pln-1",
                                  "actor": "admin", "expected": {}, "payload": {
                                      "plan": {"kind": "sprints", "project": "my-tool", "sprints": sprints},
                                      "made": made}})
        self.ch.poll()
        return aid, self.last(aid)

    def last(self, aid):
        return [r for r in self.router.reports if r["id"] == aid][-1]

    def tick(self):
        return PQ.tick_project(self.c, self.P, force=True)

    def alerts(self):
        return [e for e in self.c.store.q("SELECT kind, detail FROM events WHERE kind='prep_failed'")]


@pytest.fixture()
def tool(pc):
    return Tool(pc)


MORE = [{"title": "Sort them", "what": "Sorts the items.", "done_when": ["b, a prints a, b"],
         "files": ["src/my_tool/sort.py"]},
        {"title": "Save them", "what": "Writes the list.", "done_when": ["the file is there"],
         "files": ["src/my_tool/save.py"], "after": ["1", "S-2"]}]


def test_a_sprint_lands_in_a_project_without_a_remote(tool):
    head = git(tool.root, "rev-parse", "HEAD")
    was = (tool.root / "foundry" / "tasks.json").read_bytes()
    _, check = tool.order(TS.CHECK, MORE)
    assert check["status"] == "applied", check
    card = check["result"]["card"]
    assert [s["id"] for s in card["sprints"]] == ["S-3", "S-4"] and card["pushes"] == ""
    assert card["sprints"][1]["after"] == ["S-3", "S-2"]
    assert git(tool.root, "status", "--porcelain") == "" and PQ.entries(tool.c.store, "my-tool") == []
    aid, r = tool.order(TS.ADD, MORE, check["result"]["made"])
    assert r["status"] == "queued"
    res = tool.tick()
    assert res["result"] == "landed", res
    assert git(tool.root, "rev-parse", "HEAD~1").strip() == head.strip()
    assert set(git(tool.root, "show", "--name-only", "--format=", "HEAD").split()) == {
        "foundry/tasks.json", "docs/sprints/S-3.md", "docs/sprints/S-4.md"}
    now = (tool.root / "foundry" / "tasks.json").read_bytes()
    assert now.startswith(was.rstrip()[:-1].rstrip())          # nothing that was there moved
    assert (tool.root / "docs/sprints/S-3.md").read_bytes().decode() == card["sprints"][0]["text"]
    assert tool.P.adapter.list_tasks() == ["S-1", "S-2", "S-3", "S-4"]
    assert tool.c.store.tasks("my-tool") == []                # they wait for the owner
    tool.ch.poll()
    end = tool.last(aid)
    assert end["status"] == "applied" and end["result"]["sprints"] == ["S-3", "S-4"]
    n = len(tool.router.reports)
    tool.ch.poll()
    assert len(tool.router.reports) == n and not tool.alerts()


def test_what_changed_after_the_card_is_not_added(tool):
    made = tool.order(TS.CHECK, MORE)[1]["result"]["made"]
    other = [{**MORE[0], "title": "Sort them well"}, MORE[1]]
    assert tool.order(TS.ADD, other, made)[1]["status"] == "rejected"
    (tool.root / "docs" / "sprints" / "S-7.md").write_text("mine")      # the next number is another one now
    _, r = tool.order(TS.ADD, MORE, made)
    assert r["status"] == "rejected" and "new check" in r["detail"]
    assert PQ.entries(tool.c.store, "my-tool") == []


@pytest.mark.parametrize("name", ["S-3.md", "s-3.MD"])
def test_a_file_of_the_owner_is_never_written_over(tool, name):
    made = tool.order(TS.CHECK, MORE)[1]["result"]["made"]
    aid, r = tool.order(TS.ADD, MORE, made)
    assert r["status"] == "queued"
    mine = tool.root / "docs" / "sprints" / name
    mine.write_text("mine")
    assert tool.tick()["result"] == "failed"
    assert mine.read_text() == "mine" and not (tool.root / "docs/sprints/S-4.md").exists()
    assert git(tool.root, "status", "--porcelain").split() == ["??", f"docs/sprints/{name}"]
    [e] = PQ.entries(tool.c.store, "my-tool", include_removed=True)
    assert e["status"] == "removed"
    [a] = tool.alerts()
    assert name in a["detail"] and "prep_failed" in a["detail"]
    tool.ch.poll()
    assert tool.last(aid)["status"] == "failed" and name in tool.last(aid)["detail"]


def patch(tool, name, text="x\n"):
    return f"diff --git a/{name} b/{name}\nnew file mode 100644\n--- /dev/null\n+++ b/{name}\n@@ -0,0 +1 @@\n+{text}"


def test_it_never_holds_up_or_fails_another_change(tool):
    made = tool.order(TS.CHECK, MORE)[1]["result"]["made"]
    tool.order(TS.ADD, MORE, made)
    # a change of the owner behind it lands first, and alone
    e = PQ.add(tool.c, "my-tool", "patch", "docs: a note", patch_text=patch(tool, "docs/a.txt"))
    tool.tick()
    assert PQ.get(tool.c.store, e["id"])["status"] == "landed"
    assert git(tool.root, "show", "--name-only", "--format=", "HEAD").split() == ["docs/a.txt"]
    # one that waits, and one that failed, do not hold the sprints back
    PQ.add(tool.c, "my-tool", "patch", "docs: later", patch_text=patch(tool, "docs/b.txt"),
           condition={"after_task": "S-1", "state": "COMPLETE"})
    assert tool.tick()["result"] == "landed"
    assert tool.P.adapter.list_tasks()[-1] == "S-4"
    # refused sprints do not touch the change that waits
    made = tool.order(TS.CHECK, MORE)[1]["result"]["made"]
    tool.order(TS.ADD, MORE, made)
    (tool.root / "docs" / "sprints" / "S-5.md").write_text("mine")
    assert tool.tick()["result"] == "failed"
    assert [x["status"] for x in PQ.entries(tool.c.store, "my-tool")] == ["landed", "landed", "pending"]


def test_only_the_card_makes_such_an_entry(tool, capsys):
    with pytest.raises(PQ.PrepError):
        PQ.add(tool.c, "my-tool", "sprints", "add", source="x")
    with pytest.raises(SystemExit):
        cli.main(["prep", "add", "my-tool", "sprints", "x", "--message", "m"])


def test_what_cannot_land_says_so(tool):
    now = [1000.0]
    tool.c.clock = lambda: now[0]
    made = tool.order(TS.CHECK, MORE)[1]["result"]["made"]
    tool.order(TS.ADD, MORE, made)
    tool.P.profile.raw["prep_queue"] = {"enabled": False}
    tool.tick()
    tool.tick()
    [a] = tool.alerts()
    assert "switched off" in a["detail"]
    tool.P.profile.raw["prep_queue"] = {}
    git(tool.root, "remote", "add", "origin", str(tool.root / "nowhere"))
    tool.c.store.x("DELETE FROM meta WHERE key LIKE 'talk_warned:%'")
    assert tool.tick()["result"] == "waiting" and len(tool.alerts()) == 1
    now[0] += 700
    tool.tick()
    tool.tick()
    assert len(tool.alerts()) == 2 and "fetch" in tool.alerts()[1]["detail"]


@pytest.mark.parametrize("plans", [1, 2, 3])
@pytest.mark.parametrize("why", ["switched off", "no remote answers", "changed files", "another branch"])
def test_a_sprint_that_cannot_land_holds_up_no_new_work(tool, why, plans):
    now = [1000.0]
    tool.c.clock = lambda: now[0]
    for _ in range(plans):
        made = tool.order(TS.CHECK, MORE)[1]["result"]["made"]
        assert tool.order(TS.ADD, MORE, made)[1]["status"] == "queued"
    e = PQ.entries(tool.c.store, "my-tool")[0]
    now[0] += 3 * 3600
    assert tool.c._landing_drain(tool.P) == f"prep entry {e['id']}"       # one that can land gets its moment
    if why == "switched off":
        tool.P.profile.raw["prep_queue"] = {"enabled": False}
    elif why == "no remote answers":
        git(tool.root, "remote", "add", "origin", str(tool.root / "nowhere"))
    elif why == "changed files":
        (tool.root / "README.md").write_text("mine")
    else:
        git(tool.root, "checkout", "-q", "-b", "other")
    tool.tick()
    assert tool.c._landing_drain(tool.P) == "" and len(tool.alerts()) == 1
    now[0] += 5 * 3600
    tool.tick()                                                  # the cause lasts
    assert tool.c._landing_drain(tool.P) == "" and len(tool.alerts()) == 1
    # another change of the owner's is waited for as before
    x = PQ.add(tool.c, "my-tool", "patch", "docs: a note", patch_text=patch(tool, "docs/a.txt"))
    now[0] += 3 * 3600
    tool.tick()
    assert tool.c._landing_drain(tool.P) == f"prep entry {x['id']}"


@pytest.mark.parametrize("after", ["at once", "behind sprints back to back"])
def test_once_the_cause_is_gone_they_land_also_after_the_alert(tool, after):
    now = [1000.0]
    tool.c.clock = lambda: now[0]
    for _ in range(2):
        made = tool.order(TS.CHECK, MORE)[1]["result"]["made"]
        tool.order(TS.ADD, MORE, made)
    was = (tool.root / "README.md").read_bytes()
    (tool.root / "README.md").write_text("mine")
    now[0] += 3 * 3600
    tool.tick()
    assert len(tool.alerts()) == 1 and tool.c._landing_drain(tool.P) == ""
    (tool.root / "README.md").write_bytes(was)
    if after != "at once":                                       # no quiet moment comes by itself: one is made
        now[0] += TS.FREE_S + 1
        assert tool.c._landing_drain(tool.P).startswith("prep entry ")
    assert tool.tick()["result"] == "landed" and tool.tick()["result"] == "landed"
    assert tool.P.adapter.list_tasks()[-1] == "S-6" and tool.c._landing_drain(tool.P) == ""


def test_sprints_that_failed_to_land_once_get_their_moment_again_later(tool):
    now = [1000.0]
    tool.c.clock = lambda: now[0]
    made = tool.order(TS.CHECK, MORE)[1]["result"]["made"]
    tool.order(TS.ADD, MORE, made)
    now[0] += 60
    git(tool.root, "remote", "add", "origin", str(tool.root / "nowhere"))
    tool.tick()                                                  # too early for an alert
    now[0] += 3000
    assert tool.alerts() == [] and tool.c._landing_drain(tool.P) == ""
    now[0] += 700
    assert tool.c._landing_drain(tool.P).startswith("prep entry ")
    git(tool.root, "remote", "remove", "origin")
    assert tool.tick()["result"] == "landed"


def test_two_plans_that_wait_have_numbers_of_their_own(tool):
    first = tool.order(TS.CHECK, MORE)[1]["result"]
    stale = tool.order(TS.CHECK, MORE[:1])[1]["result"]
    tool.order(TS.ADD, MORE, first["made"])
    # its card was made before the other's yes: a new check, and no number twice
    assert "new check" in tool.order(TS.ADD, MORE[:1], stale["made"])[1]["detail"]
    second = tool.order(TS.CHECK, MORE[:1])[1]["result"]
    assert [s["id"] for s in second["card"]["sprints"]] == ["S-5"]
    assert tool.order(TS.ADD, MORE[:1], second["made"])[1]["status"] == "queued"
    assert tool.tick()["result"] == "landed" and tool.tick()["result"] == "landed"
    assert tool.P.adapter.list_tasks()[-3:] == ["S-3", "S-4", "S-5"] and not tool.alerts()


def test_the_same_order_twice_is_one_entry(tool):
    made = tool.order(TS.CHECK, MORE)[1]["result"]["made"]
    tool.order(TS.ADD, MORE, made)
    tool.n -= 1
    assert tool.order(TS.ADD, MORE, made)[1]["status"] == "queued"
    assert len(PQ.entries(tool.c.store, "my-tool")) == 1


@pytest.mark.parametrize("when", ["before", "while"])
def test_an_edit_of_the_task_file_in_between_is_kept_and_not_committed(tool, monkeypatch, when):
    made = tool.order(TS.CHECK, MORE)[1]["result"]["made"]
    aid, _ = tool.order(TS.ADD, MORE, made)
    f, head = tool.root / "foundry" / "tasks.json", git(tool.root, "rev-parse", "HEAD")
    at, name = (TS, "prepare") if when == "before" else (PQ, "_git")
    real = getattr(at, name)

    def then_edit(*a, **kw):                                     # after the look at a clean checkout
        if when == "before" or a[1:2] == ("add",):
            f.write_bytes(f.read_bytes() + b"\n\n")
        return real(*a, **kw)
    with monkeypatch.context() as m:
        m.setattr(at, name, then_edit)
        assert tool.tick()["result"] == "failed"
    assert git(tool.root, "rev-parse", "HEAD") == head and f.read_bytes().endswith(b"\n\n")
    assert git(tool.root, "status", "--porcelain").split() == ["M", "foundry/tasks.json"]
    assert PQ.entries(tool.c.store, "my-tool") == []
    tool.ch.poll()
    assert tool.last(aid)["status"] == "failed" and "was changed" in tool.last(aid)["detail"]
    assert tool.P.adapter.list_tasks() == ["S-1", "S-2"]         # nothing of the refused plan is in it


EDITS = {"none": lambda t: t, "a space at the end": lambda t: t + "\n\n",
         "a title": lambda t: t.replace("Read a list", "Read a long list"),
         "a sprint behind them": lambda t: t.rstrip()[:-1].rstrip() + ',\n  {"id": "X-1", "title": "mine"}\n]\n',
         "half a line": lambda t: '{"id": ' + t}


@pytest.mark.parametrize("edit", EDITS)
@pytest.mark.parametrize("ends", ["\n", "\r\n"])
def test_an_edit_just_before_a_refused_commit_is_never_wiped(tool, monkeypatch, edit, ends):
    f, other = tool.root / "foundry" / "tasks.json", tool.root / "README.md"
    was = f.read_bytes().decode("utf-8").replace("\r\n", "\n")
    if ends == "\r\n":                                           # as git writes it on many a Windows machine
        git(tool.root, "config", "core.autocrlf", "true")
        f.write_bytes(was.replace("\n", ends).encode("utf-8"))
        git(tool.root, "add", "foundry/tasks.json")
    made = tool.order(TS.CHECK, MORE)[1]["result"]["made"]
    aid, _ = tool.order(TS.ADD, MORE, made)
    head, readme = git(tool.root, "rev-parse", "HEAD"), other.read_bytes()

    def refused(*a):                                             # a hook that takes its time, and says no
        f.write_bytes(EDITS[edit](f.read_bytes().decode("utf-8").replace("\r\n", "\n")).replace(
            "\n", ends).encode("utf-8"))
        if edit != "none":
            other.write_bytes(readme + b"mine\n")
        return None, "commit refused"
    with monkeypatch.context() as m:
        m.setattr(PQ, "_commit", refused)
        assert tool.tick()["result"] == "failed"
    left = f.read_bytes().decode("utf-8")
    assert left == EDITS[edit](was).replace("\n", ends) and "S-3" not in left
    assert other.read_bytes() == readme + (b"" if edit == "none" else b"mine\n")
    assert git(tool.root, "rev-parse", "HEAD") == head and git(tool.root, "diff", "--cached", "--name-only") == ""
    assert not list((tool.root / "docs" / "sprints").glob("S-3*"))
    tool.ch.poll()
    assert ("Your change" in tool.last(aid)["detail"]) is (edit != "none")


def test_an_edit_that_cannot_be_told_apart_is_kept_and_the_sprints_are_named(tool, monkeypatch):
    f = tool.root / "foundry" / "tasks.json"
    made = tool.order(TS.CHECK, MORE)[1]["result"]["made"]
    aid, _ = tool.order(TS.ADD, MORE, made)

    def refused(*a):
        f.write_text(json.dumps(json.loads(f.read_text("utf-8"))), encoding="utf-8")     # another layout
        return None, "commit refused"
    with monkeypatch.context() as m:
        m.setattr(PQ, "_commit", refused)
        tool.tick()
    assert json.loads(f.read_text("utf-8"))[-1]["id"] == "S-4"
    tool.ch.poll()
    assert "Take S-3, S-4 out of it by hand" in tool.last(aid)["detail"]


@pytest.mark.parametrize("held", ["rb", "wb"])
def test_a_task_file_held_by_a_program_is_said_with_the_reason(tool, monkeypatch, held):
    f, busy = tool.root / "foundry" / "tasks.json", []
    made = tool.order(TS.CHECK, MORE)[1]["result"]["made"]
    aid, _ = tool.order(TS.ADD, MORE, made)

    def refused(*a):
        busy.append(1)
        return None, "commit refused"

    def open_(path, mode="r", *a, **kw):
        if busy and mode == held and os.path.basename(path) == "tasks.json":
            raise PermissionError(13, "in use")
        return open(path, mode, *a, **kw)
    with monkeypatch.context() as m:
        m.setattr(PQ, "_commit", refused)
        m.setattr(TS, "open", open_, raising=False)
        assert tool.tick()["result"] == "failed"
    assert json.loads(f.read_text("utf-8"))[-1]["id"] == "S-4"
    tool.ch.poll()
    said = tool.last(aid)["detail"]
    assert "commit refused" in said and "Take S-3, S-4 out of it by hand" in said


def test_line_ends_of_both_kinds_and_an_edit_that_is_no_json_lose_nothing(tool, monkeypatch):
    f = tool.root / "foundry" / "tasks.json"
    git(tool.root, "config", "core.autocrlf", "false")
    f.write_bytes(f.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n", 2))
    git(tool.root, "add", "foundry/tasks.json")
    git(tool.root, "commit", "-q", "-m", "line ends")
    made = tool.order(TS.CHECK, MORE)[1]["result"]["made"]
    aid, _ = tool.order(TS.ADD, MORE, made)
    kept = []

    def refused(*a):
        kept.append(b'{"id": ' + f.read_bytes())
        f.write_bytes(kept[0])
        return None, "commit refused"
    with monkeypatch.context() as m:
        m.setattr(PQ, "_commit", refused)
        assert tool.tick()["result"] == "failed"
    assert f.read_bytes() == kept[0]
    tool.ch.poll()
    assert "Take S-3, S-4 out of it by hand" in tool.last(aid)["detail"]


def test_a_hook_of_the_project_that_refuses_leaves_it_as_it_was(tool):
    made = tool.order(TS.CHECK, MORE)[1]["result"]["made"]
    tool.order(TS.ADD, MORE, made)
    stand_in(tool.root / ".git" / "hooks" / "pre-commit", "#!/bin/sh\nexit 1\n")
    assert tool.tick()["result"] == "failed"
    assert git(tool.root, "status", "--porcelain") == "" and tool.P.adapter.list_tasks() == ["S-1", "S-2"]


def test_a_landing_that_was_cut_off_is_done_again(tool, monkeypatch):
    made = tool.order(TS.CHECK, MORE)[1]["result"]["made"]
    tool.order(TS.ADD, MORE, made)

    class Cut(BaseException):
        pass
    with monkeypatch.context() as m:
        m.setattr(PQ, "_commit", lambda *a: (_ for _ in ()).throw(Cut()))
        m.setattr(TS, "_clean", lambda *a: None)
        with pytest.raises(Cut):
            tool.tick()
    assert (tool.root / "docs/sprints/S-3.md").exists()
    tool.c.store.x("DELETE FROM locks WHERE project_id='my-tool'")
    git(tool.root, "checkout", "-q", "--", "foundry/tasks.json")
    assert tool.tick()["result"] == "landed" and git(tool.root, "status", "--porcelain") == ""


def test_the_heartbeat_says_what_is_finished(tool):
    tool.ch.poll()
    beat = tool.router.beats[-1]
    assert TS.FEATURE in beat["features"]
    s = beat["software"]["my-tool"]
    assert s["kind"] == "python" and s["open"] == 2 and s["done"] == [] and "python run.py" in s["try_text"]


# ------------------------------------------------------------------ the plan itself

def test_a_plan_says_what_is_wrong_with_it():
    ok = {"title": "T", "what": "W", "done_when": ["d"], "files": ["a.py"]}
    for change in ({"what": "x\n## Done when\n- nothing"}, {"what": "a\u202eb"}, {"title": "a\nb"},
                   {"done_when": []}, {"files": []}, {"files": ["../x"]}, {"files": ["/x"]}, {"files": ["c:/x"]},
                   {"files": ["src/nul.txt"]}, {"files": ["a."]}, {"files": ["*.py"]}, {"after": ["x"]},
                   {"changes_checks": ["b.py"]}, {"what": "x" * 6000}):
        with pytest.raises(TP.PlanError):
            TP.sprint_of({**ok, **change})
    with pytest.raises(TP.PlanError):                         # it can only wait for an earlier one
        TP.plan_of({"kind": "sprints", "project": "p", "sprints": [{**ok, "after": ["2"]}, ok]})


def test_the_task_file_keeps_every_byte_it_had():
    old = '[\n  {"id":   "S-1", "x": "]"}\n]\n\n'
    new = TP.with_entries(old, [{"id": "S-2"}])
    assert new.startswith(old[:old.rindex("]")].rstrip()) and [t["id"] for t in json.loads(new)] == ["S-1", "S-2"]
    assert json.loads(TP.with_entries("[]\n", [{"id": "S-1"}])) == [{"id": "S-1"}]
    for bad in ('{"tasks": []}', "nothing", ""):
        with pytest.raises(TP.PlanError):
            TP.with_entries(bad, [{"id": "S-1"}])
