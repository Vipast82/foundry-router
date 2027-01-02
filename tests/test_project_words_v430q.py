"""The words for a project that is not a game (v0.181.434): what Foundry says to and about it, in
prompts, alerts and on the pages. A game's own text goes through untouched."""
from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_control_center import cc  # noqa: F401 (fixture)

from foundry_automation import project_kind as PK
from foundry_automation import schema as S
from foundry_automation.project_words import PHRASES, say

ROOT = Path(__file__).resolve().parents[1]
GAME = {"adapter": {"module": "foundry_coordinator.adapters.project:GenericAdapter"}}
TOOL = {"adapter": {"module": "foundry_coordinator.projects.software.adapter:SoftwareAdapter"},
        "software": {"kind": "python"}}
# what such a project is never told about
ONLY_A_GAMES = re.compile(r"\b(games?|Studio|Rojo|Roblox|Luau|Lune|playtest|player|place id)\b", re.I)
SAYS = {"project_say", "say", "words"}
CARD = ROOT / "foundry_router" / "ui" / "static"


def parts(n) -> list:
    """A text in the source as its pieces; None stands for what is put in later."""
    if isinstance(n, ast.Constant) and isinstance(n.value, str):
        return [n.value]
    if isinstance(n, ast.JoinedStr):
        return [p for v in n.values for p in parts(v)]
    if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
        return parts(n.left) + parts(n.right)
    return [None]


def joined(n) -> str:
    return "".join("{}" if p is None else p for p in parts(n))


def sources():
    for d in ("foundry_coordinator", "foundry_automation"):
        for f in sorted((ROOT / d).rglob("*.py")):
            if f.name != "project_words.py":
                yield f, ast.parse(f.read_text(encoding="utf-8"))


def said() -> list:
    """(file, line, the sentence) of every text that goes through `say` as it stands in the source."""
    out = []
    for f, tree in sources():
        names = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
                 and (n.module or "").endswith("project_words") for a in n.names}
        for n in ast.walk(tree):
            if names and isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in SAYS and n.args:
                text = joined(n.args[-1])
                if text != "{}":
                    out.append((f.name, n.lineno, text))
    return out


def test_a_game_gets_its_very_own_text():
    for old, _ in PHRASES:
        text = f"x {old} y"
        assert say(GAME, text) is text and say(None, text) is text


def test_every_phrase_still_stands_in_the_source():
    have = "\n".join(joined(n) for _, tree in sources() for n in ast.walk(tree)
                     if isinstance(n, (ast.Constant, ast.JoinedStr, ast.BinOp)))
    gone = [old for old, _ in PHRASES if old not in have]
    assert gone == []


def test_what_is_said_instead_has_no_word_of_a_game():
    for old, new in PHRASES:
        assert not ONLY_A_GAMES.search(new), new
        assert ONLY_A_GAMES.search(old) or old.startswith(("Read the gate's", "pin a red")), old


def test_every_sentence_that_goes_through_reads_well_for_the_other_kind():
    rows = said()
    assert len(rows) > 15
    left = [(f, line, m[0]) for f, line, text in rows
            for m in ONLY_A_GAMES.finditer(say(TOOL, text).replace("assign_game_repair", ""))]
    assert left == []


def test_the_projects_own_text_is_not_changed():
    """The templates are exchanged before a sprint's words are put into them."""
    src = Path(ROOT / "foundry_coordinator" / "engine.py").read_text(encoding="utf-8")
    body = src[src.index("def _wrapup_text("):]
    body = body[:body.index("\n    def ", 10)]
    assert body.count("say(self.") == body.count(".format(**f)") == 4


def test_what_the_lead_is_told():
    from foundry_coordinator import lead as L
    for full in (False, True):
        for write in (False, True):
            text = L.report_contract(full, write)
            assert say(GAME, text) is text
            now = say(TOOL, text)
            assert not ONLY_A_GAMES.search(now.replace("assign_game_repair", "")), ONLY_A_GAMES.search(now)
            assert now.count("assign_game_repair") == text.count("assign_game_repair")


# ------------------------------------------------------------------------------- the setting

def test_side_by_side_is_off_and_the_page_and_the_server_know_it():
    f = S.FIELDS_BY_KEY["software.sprints_at_once"]
    assert S.SOFTWARE_DEFAULTS["sprints_at_once"] == f.default == 1 and (f.min, f.max) == (1, 8)
    assert f.description and f.admin_only and f.scope != "local"
    for n, good in ((1, True), (3, True), (8, True), (0, False), (9, False), ("two", False)):
        given = {"software": {"kind": "blank", "sprints_at_once": n}}
        if good:
            assert PK.validate("software.sprints_at_once", given)["sprints_at_once"] == n
        else:
            with pytest.raises(ValueError, match="sprints_at_once"):
                PK.validate("software.sprints_at_once", given)


# ------------------------------------------------------------------------------- the pages

def _page(name: str) -> str:
    return (CARD / name).read_text(encoding="utf-8")


def _cut(s: str, a: str, b: str) -> str:
    i = s.index(a)
    return s[i:s.index(b, i + len(a))]


def _node(tmp_path, js: str):
    f = tmp_path / "t.js"
    f.write_text(js, encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:2000]
    return json.loads(r.stdout)


needs_node = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")


@needs_node
def test_the_tracks_tab_of_such_a_project(tmp_path):
    s = _page("automation.html")
    track = {"name": "one", "state": "merged", "sprints": [{"task_id": "S-1", "state": "COMPLETE"}], "needs": [],
             "worktree": "C:/w/.tracks/one", "branch": "track/one",
             "merge": {"after": {"push": "ab", "push_why": "no <b>route</b>"}, "folder_stays": ".env is not committed"}}
    st = {"tracks": [track, {**track, "name": "two", "state": "running", "merge": {}}], "slots": {"slot-1": {"lanes": True}},
          "max_agents": 1, "sprints_at_once": 3}
    plan = {"plan_id": "p", "agents": 2, "max_agents": 2, "tracks": [{"name": "one", "sprints": ["S-1"], "needs": []}]}
    js = ("const esc = x => String(x ?? '').replace(/</g, '&lt;'); const when = String; const STATE_CLS = {};\n"
          + _cut(s, "const TRACK_CLS = ", "\n") + "\n" + _cut(s, "function sprintPill(", "\n") + "\n"
          + _cut(s, "const TUNNEL_CLS = ", "function studioTimeline(")
          + _cut(s, "function planHtml(plan, st)", "async function renderTracks")
          + f"const st = {json.dumps(st)}, plan = {json.dumps(plan)};\n"
          "const all = x => x.tracks.map(t => trackCard(t, x)).join('') + plainNumber(x) + planHtml(plan, x);\n"
          "console.log(JSON.stringify([all({...st, plain: true}), all(st), plainNumber({plain: true, sprints_at_once: 1}), "
          "plainNumber({plain: true, sprints_at_once: 2, max_agents: 4})]));\n")
    tool, game, one, two = _node(tmp_path, js)
    assert not ONLY_A_GAMES.search(tool.replace("not a game", "")) and "slot" not in tool
    assert "Merged, not pushed yet: no &lt;b>route" in tool and "It stays: .env" in tool and "max_agents is 1" in tool
    assert "Needs" not in tool and "one sprint at a time" in one and "max_agents is 1" not in two
    assert "<dt>Needs</dt>" in game and "Bind to a slot" in game and "not pushed yet" not in game and "sprints side by side" not in game


@needs_node
def test_all_games_and_all_projects(tmp_path):
    s = _page("control.html")
    js = ("""
const els = {}; const el = k => els[k] = els[k] || {dataset: {}, textContent: k === "#ag-h" ? "All games" : "Every game", options: []};
const $ = el, $$ = () => []; const document = {addEventListener() {}, body: {dataset: {}}}; const POPOUT = "";
const esc = x => String(x); const short = x => x;
const S = {tasks: new Map([["a", {project_id: "a"}], ["b", {project_id: "b"}]]), projectStatus: {}, me: {}};
""" + _cut(s, "/*games-start*/", "/*games-end*/") + """
const pick = {options: [{value: ALL_GAMES, textContent: "All games"}, {value: "a", textContent: "a"}]};
const look = () => { sayProjects(pick); return [gameChip("a"), gameChip("b"), pick.options[0].textContent, els["#ag-h"].textContent,
  wordsOf("b", "is off for this game, x"), els["#allGames .view-lede"].textContent]; };
const before = look(); S.me = {software: ["b"]}; const after = look();
S.me = {software: ["c"]}; pick.options[0].textContent = "All games"; const other = look();
console.log(JSON.stringify([before, after, other]));
""")
    before, after, other = _node(tmp_path, js)
    assert 'title="Game a"' in before[0] and 'title="Game b"' in before[1]
    assert before[2:] == ["All games", "All games", "is off for this game, x", "Every game"]
    assert 'title="Game a"' in after[0] and 'title="Project b"' in after[1]
    assert after[2:5] == ["All projects", "All projects", "is off for this project, x"] and "Every project" in after[5]
    assert other[2:5] == before[2:5]


def test_the_pages_ask_before_they_speak_of_studio():
    s = _page("automation.html")
    for part in ("${st && !st.plain ? laneTunnelsCard(st) : \"\"}", "${st && !st.plain ? `<h2>Studio</h2>",
                 '$("#tab-walk").hidden = !!software();', '["roblox", "slots", "studio", "studio_calls"]'):
        assert part in s, part
    c = _page("control.html")
    assert 'sayProjects($("#sel-project"));' in c and 'sayProjects($("#qb-project"));' in c


def test_the_session_names_them_only_when_there_is_one(app, client, cc):
    from tests.test_control_center import OP_B_KEY, login
    st = app.state.services.automation
    login(client)
    assert "software" not in client.get("/control/api/session").json()
    st.software_projects = lambda: ["tool"]
    assert client.get("/control/api/session").json()["software"] == ["tool"]
    login(client, OP_B_KEY)                              # a key for one other project: not told of this one
    assert "software" not in client.get("/control/api/session").json()


@needs_node
def test_the_grades_speak_of_a_check(tmp_path):
    s = _page("index.html")
    run = {"state": "done", "op": "count", "sessions": 2, "sprints": 1, "why": {"repaired: gate": 2},
           "dropped": [{"task_id": "S-1", "session_id": "x", "why": "gate", "commits": []}]}
    js = ("const esc = x => String(x ?? '');\n" + _cut(s, "const GRADE_WORDS", "async function tabTraining(")
          + f"const g = {json.dumps({'a': {'here': {}, 'online': True, 'run': run}})};\n"
          "const game = gradesHtml(g, String); g.a.software = true;\n"
          "console.log(JSON.stringify([game, gradesHtml(g, String)]));\n")
    game, tool = _node(tmp_path, js)
    assert game.count("the game's gate failed on what it handed over") == 2 and "a check failed" not in game
    assert tool == game.replace("the game's gate failed", "a check failed")


def test_the_way_back_names_what_remove_project_asks_for():
    tree = ast.parse((ROOT / "foundry_client" / "goback.py").read_text(encoding="utf-8"))
    f = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "cannot_run")
    src = joined(next(n.value for n in ast.walk(f) if isinstance(n, ast.Return) and isinstance(n.value, ast.JoinedStr)))
    assert "Finish or cancel its sprints, merge or stop its tracks" in src and "pause" not in src
