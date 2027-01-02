"""v0.181.434, what the coordinator reads for a big job of the watching Owner (owner_job_read.py).

A real repository with ten sprints, asked as the router asks: through the answer to a heartbeat and the two
calls of the Foundry client. What leaves the coordinator is what the stand-in router got."""
import time
from types import SimpleNamespace

import pytest

from foundry_coordinator import owner_job_read as R
from foundry_coordinator import states as S
from foundry_coordinator.control import ControlChannel
from tests.coordinator.helpers import coordinator, git, make_repo, write_ok, write_profile

KEY = "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----\n"


class Router:
    """Stands in for the router: what it wants, and what it got."""
    def __init__(self, *wants, project="game"):
        self.wants, self.project, self.got, self.asked = list(wants), project, [], 0

    def owner_jobs_wants(self, pid):
        self.asked += 1
        out, self.wants = (self.wants, []) if pid == self.project else ([], self.wants)
        return {"open": bool(out), "wants": out}

    def owner_jobs_report(self, pid, got):
        self.got.append(got)
        return {"taken": True}


@pytest.fixture()
def world(tmp_path, monkeypatch):
    tasks = [{"id": f"S-{i}", "title": f"Sprint {i}", "scope": [f"src/s{i}.lua"], "plan": f"docs/S-{i}.md",
              "deps": ["S-9"] if i == 10 else []} for i in range(1, 11)]
    tasks[4]["scope"] = ["src/s5.lua", "src/.hidden.lua", "src/api_key.lua", "src/pem.txt", "src/pic.png",
                         "src/big.json", "src/many/**"]
    files = {f"docs/S-{i}.md": f"# S-{i}\n\nWrite `src/s{i}.lua`.\n" for i in range(1, 11)}
    files.update({f"src/s{i}.lua": f"-- part {i}\nreturn {i}\n" for i in range(1, 9)})
    files.update({"src/.hidden.lua": "x", "src/api_key.lua": "x", "src/pem.txt": KEY, "src/pic.png": "x",
                  "src/big.json": "1" * 500_000, "src/many/a.lua": "return 'a'\n", "src/many/b.lua": "return 'b'\n"})
    root, _ = make_repo(tmp_path, "game", tasks, extra_files=files)
    (root / "src/s2.lua").write_text("return 22\n")
    git(root, "commit", "-qam", "s2 is written anew")
    git(root, "rm", "-q", "src/s3.lua")
    git(root, "commit", "-qm", "s3 is gone")
    c = coordinator(tmp_path, [write_profile(tmp_path, "game", root)], {"game": write_ok("src/s1.lua")})
    P = c.projects["game"]
    for i in range(1, 11):
        c.store.approve("game", f"S-{i}", ["S-9"] if i == 10 else [], "me")
    return SimpleNamespace(c=c, P=P, root=root, head=git(root, "rev-parse", "HEAD"))


def rows(w):
    return [{"id": f"S-{i}", "state": "QUEUED", "rests": "", "held": "",
             "deps": {"S-9": "CANCELLED"} if i == 10 else {}} for i in range(1, 11)]


def test_ten_sprints_are_read_at_one_commit_with_the_signs_code_can_see(world):
    got = R.serve(world.P, {"job": "j", "kind": "sheet"}, rows(world))
    assert "error" not in got and got["commit"] == world.head and len(got["rows"]) == 10
    signs = {r["id"]: [s["k"] for s in r["signs"]] for r in got["rows"]}
    assert signs["S-1"] == [] and signs["S-2"] == ["changed"] and "gone" in signs["S-3"] and signs["S-10"] == ["dep"]
    assert all(len(f"# {r['id']}\n\nWrite `src/") < r["chars"] < 5000 for r in got["rows"] if r["id"] != "S-5")
    assert not any("text" in r or "parts" in r for r in got["rows"])            # the sheet carries no texts
    assert R.serve(world.P, {"job": "j", "kind": "sheet"}, rows(world)) == got  # read again, the same


def test_what_may_hold_keys_never_leaves_and_is_named(world):
    got = R.serve(world.P, {"job": "j", "kind": "parts", "sprint": "S-5", "round": 1, "commit": world.head}, rows(world))
    assert [f["path"] for f in got["parts"]] == ["src/s5.lua", "src/many/a.lua", "src/many/b.lua"]
    assert {r["path"] for r in got["refused"]} == {"src/.hidden.lua", "src/api_key.lua", "src/pem.txt", "src/pic.png",
                                                   "src/big.json"}
    assert "PRIVATE KEY" not in str(got)
    asked = ["src/api_key.lua", "../outside.txt", "src/pem.txt", ".git/config", "src/s1.lua"]
    more = R.serve(world.P, {"job": "j", "kind": "more", "sprint": "S-5", "round": 2, "commit": world.head,
                             "paths": asked}, rows(world))
    assert [f["path"] for f in more["parts"]] == ["src/s1.lua"] and len(more["refused"]) == 4


def test_the_commit_counts_and_not_the_files_on_the_disk(world):
    (world.root / "src/s1.lua").write_text("return 'not committed'\n")
    want = {"job": "j", "kind": "parts", "sprint": "S-1", "round": 1, "commit": world.head}
    assert "not committed" not in str(R.serve(world.P, want, rows(world)))
    git(world.root, "commit", "-qam", "later")
    got = R.serve(world.P, want, rows(world))
    assert got["parts"][0]["text"] == "-- part 1\nreturn 1\n" and got["text"].startswith("# S-1")
    assert "error" in R.serve(world.P, {**want, "commit": "--output=x"}, rows(world))


def test_a_sprint_that_works_or_goes_on_by_itself_is_left_alone():
    t = {"state": S.QUEUED, "data": {}}
    assert R.resting(t) == ""
    for more in ({"state": "IMPLEMENTING"}, {"state": S.PAUSED, "pause_until": 5.0},
                 {"state": S.PAUSED, "data": {"usage_hold": True}}, {"state": S.BLOCKED, "data": {"resume_session": "ses_1"}}):
        assert R.resting({**t, **more})


class Beat(Router):
    """... and answers a heartbeat."""
    reply = {"ok": True}

    def heartbeat(self, payload):
        self.beat = payload
        return self.reply

    def claim_actions(self, *a, **k):
        return []

    def action_status(self, *a, **k):
        return {}


def _until(pred):
    end = time.time() + 120
    while time.time() < end and not pred():
        time.sleep(0.05)
    assert pred()


def test_nothing_is_read_until_the_router_says_so(world, monkeypatch):
    monkeypatch.setattr(R, "IDLE_S", 0.2)
    monkeypatch.setattr(R, "POLL_S", 0.02)
    router = Beat({"job": "j", "kind": "sheet"})
    ch = ControlChannel(world.c, router, source_id="coordinator:test", heartbeat_every_s=0, log=lambda *_: None)
    before = git(world.root, "status", "--porcelain"), world.c.store.tasks("game")
    for reply in ({"ok": True}, {}, None, {"owner_jobs": []}, {"owner_jobs": ["other"]}, {"owner_jobs": "game"}):
        router.reply = reply
        ch.poll()
    assert R.FEATURE in router.beat["features"][:64]          # (the router keeps so many)
    assert router.asked == 0 and ch.__dict__["_owner_jobs"]["thread"] is None
    router.reply = {"ok": True, "owner_jobs": ["game"]}
    ch.poll()
    _until(lambda: router.got)
    assert router.got[0]["kind"] == "sheet" and {r["id"] for r in router.got[0]["rows"]} == {f"S-{i}" for i in range(1, 11)}
    assert all(not r["rests"] for r in router.got[0]["rows"]), router.got[0]["rows"]
    thread = ch.__dict__["_owner_jobs"]["thread"]
    thread.join(10)
    assert not thread.is_alive()                          # with no job it asks no more
    assert (git(world.root, "status", "--porcelain"), world.c.store.tasks("game")) == before


def test_git_is_asked_once_for_the_commit_and_not_for_every_sprint(tmp_path, monkeypatch):
    """A hundred sprints, each with files that were never there: the start sheet costs one walk, and one call for all plans."""
    n = 100
    tasks = [{"id": f"S-{i}", "title": f"Sprint {i}", "scope": [f"src/new{i}_{k}.lua" for k in range(12)],
              "plan": f"docs/S-{i}.md"} for i in range(1, n + 1)]
    root, _ = make_repo(tmp_path, "game", tasks, extra_files={"docs/x.md": "x\n"})
    for i in range(1, n + 1):           # (line ends of both kinds, letters outside ASCII)
        (root / f"docs/S-{i}.md").write_bytes(f"# S-{i}\n\n\u00c4nder es \u2014 {i}.\n".replace("\n", "\r\n" if i % 2 else "\n").encode("utf-8"))
    (root / "src").mkdir(exist_ok=True)
    (root / "src/new7_11.lua").write_text("return 1\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "it comes")
    git(root, "rm", "-q", "src/new7_11.lua")
    git(root, "commit", "-qm", "and goes")
    P = coordinator(tmp_path, [write_profile(tmp_path, "game", root)], {"game": write_ok("src/s1.lua")}).projects["game"]
    asked, real = [], P.ws._proc
    monkeypatch.setattr(P.ws, "_proc", lambda args, **kw: asked.append(args[0]) or real(args, **kw))
    monkeypatch.setattr(R, "SPRINTS", n)
    want, kept = {"job": "j", "kind": "sheet"}, {}
    got = R.serve(P, want, [{"id": t["id"], "state": "QUEUED", "rests": "", "held": "", "deps": {}} for t in tasks], kept=kept)
    assert "error" not in got and not any(r["rests"] for r in got["rows"]), got
    assert asked.count("log") == 1 and asked.count("ls-tree") == 1 and len(asked) <= 6, asked
    assert {r["id"]: [s["k"] for s in r["signs"]] for r in got["rows"] if r["signs"]} == {"S-7": ["gone"]}
    asked.clear()
    R.serve(P, {"job": "j", "kind": "parts", "sprint": "S-3", "round": 1, "commit": got["commit"]}, [], kept=kept)
    assert asked == []                                          # the next want reads what is known already


def test_the_commits_since_a_plan_are_those_git_itself_would_name(world):
    w = world
    git(w.root, "checkout", "-qb", "side", "HEAD~1")
    (w.root / "src/s4.lua").write_text("return 44\n")
    git(w.root, "commit", "-qam", "s4 beside\ttab")
    git(w.root, "checkout", "-q", "-")
    (w.root / "docs/S-4.md").write_text("# S-4\n\nWrite `src/s4.lua` anew.\n")
    git(w.root, "commit", "-qam", "the plan of s4")
    git(w.root, "merge", "-q", "--no-edit", "side")
    got = R.serve(w.P, {"job": "j", "kind": "parts", "sprint": "S-4", "round": 1}, rows(w))
    at = git(w.root, "log", "-1", "--format=%H", "--", "docs/S-4.md")
    assert got["log"] == git(w.root, "log", "--format=%h %cs %s", f"{at}..HEAD", "--", "src/s4.lua").splitlines() != []


@pytest.mark.parametrize("head", ["-----BEGIN PGP PRIVATE KEY BLOCK-----", "-----BEGIN PRIVATE KEY-----",
                                  "-----BEGIN ENCRYPTED PRIVATE KEY-----"])
def test_every_form_of_a_private_key_is_known(head):
    assert R.KEY_TEXT.search(f"x\n{head}\n")
