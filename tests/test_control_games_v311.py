"""v0.181.311: the control center with several games (Roblox game factory plan item 2.3, plan
8.5): a game chip on rows, the per-game status line, All games in the picker (Live: every game's
sprints; Queue: each game's lanes side by side, read only), the games in More on a phone. With
one project nothing of it shows."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PAGE = Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "static" / "control.html"


def _html() -> str:
    return PAGE.read_text(encoding="utf-8")


def _block() -> str:
    s = _html()
    return s[s.index("/*games-start*/"):s.index("/*games-end*/")]


PRELUDE = r"""
const ESC_MAP = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"};
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ESC_MAP[c]);
const els = {};
const el = () => ({hidden: true, textContent: "", title: "", innerHTML: ""});
const $ = sel => (els[sel] = els[sel] || el());
const clicks = [];
const document = {body: {dataset: {}}, addEventListener: (k, f) => clicks.push(f)};
const S = {tasks: new Map(), projectStatus: {}, project: "", view: "live", allGames: false};
const POPOUT = "";
const taskStatePill = t => `<span class="pill">${t.state}</span>`;
const calls = [];
const selectTask = (p, t) => calls.push(["select", p, t]);
const setView = v => calls.push(["view", v]);
const loadQueueBoard = () => calls.push(["load"]);
const renderQueueBoard = () => calls.push(["render"]);
function add(p, t, state) { S.tasks.set(p + "/" + t, {project_id: p, task_id: t, state}); }
"""


def _run(tmp_path, body: str):
    f = tmp_path / "g.js"
    f.write_text(PRELUDE + _block() + "\n" + body, encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[:2000]
    return json.loads(r.stdout)


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_one_game_shows_nothing_new(tmp_path):
    out = _run(tmp_path, """
add("animaluprising", "AS-1", "IMPLEMENTING");
renderGamesLine(); setAllGames(true);
console.log(JSON.stringify({multi: multiGame(), chip: gameChip("animaluprising"),
  line: $("#games-line").hidden, all: S.allGames, flag: document.body.dataset.allgames}));
""")
    assert out == {"multi": False, "chip": "", "line": True, "all": False, "flag": ""}


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_several_games_get_chips_a_status_line_and_all_games(tmp_path):
    out = _run(tmp_path, """
add("animaluprising", "AS-1", "IMPLEMENTING"); add("animaluprising", "AS-2", "READY");
add("crash", "C-1", "IMPLEMENTING"); add("crash", "C-2", "IMPLEMENTING"); add("crash", "C-3", "AWAITING_HUMAN");
add("crash", "C-0", "COMPLETE"); add("crash", "C-9", "PAUSED");
S.projectStatus = {"animaluprising": {paused: true}};
renderGamesLine();
setAllGames(true);
const body = $("#ag-body").innerHTML;
clicks[0]({target: {closest: () => ({dataset: {agopen: "crash", agtask: "C-2"}})}});
console.log(JSON.stringify({chip: gameChip("crash"), line: $("#games-line").textContent,
  hidden: $("#games-line").hidden, flag: document.body.dataset.allgames,
  hasC1: body.includes('data-agtask="C-1"'), hasDone: body.includes("C-0"),
  evil: gameChip('<b>x</b>'), after: S.allGames, calls}));
""")
    assert out["chip"] == '<span class="pill game-chip" title="Game crash">crash</span>'
    assert out["line"] == ("animaluprising: paused, 1 running, 1 waiting; "
                           "crash: 2 running, 1 waiting for you, 1 paused")
    assert out["hidden"] is False and out["flag"] == ""        # cleared by opening a sprint
    assert out["hasC1"] and not out["hasDone"]
    assert "<b>" not in out["evil"]
    assert out["after"] is False
    assert out["calls"] == [["select", "crash", "C-2"], ["view", "live"]]


def test_the_page_is_wired():
    s = _html()
    for needle in ('id="games-line"', 'id="allGames"', 'id="ag-body"',
                   'value="${ALL_GAMES}" ${S.allGames ? "selected" : ""}>All games</option>',
                   "if (S.allGames) { if (!_aqHtml) renderAllQueues(); return; }",
                   "${gameChip(S.qb.project)}${ownerChip(S.qb.project)}<button", "${gameChip(s.project_id || S.project)}",
                   '["game:" + ALL_GAMES, "All games"', 'if (k.startsWith("game:"))',
                   'body[data-allgames="1"][data-view="live"] #composer'):
        assert needle in s, needle
    # the All games queue is read only: no drag handle, no move buttons in its boards
    block = _block()
    q = block[block.index("async function renderAllQueues"):block.index("function openGameTask")]
    assert "data-qgrip" not in q and "data-qmove" not in q


def test_review_fixes_are_in_place():
    s = _html()
    # a project id never reaches an attribute unescaped, and no id can be the All games value
    assert 'data-more="${esc(k)}"' in s and 'const ALL_GAMES = "\\t*all games";' in s
    # every way to a sprint (Inbox links, the task picker, Open) leaves All games first
    sel = s[s.index("function selectTask(p, t) {"):]
    assert sel.index("if (S.allGames) setAllGames(false);") < sel.index("S.project = p;")
    # controls bound to one game are hidden in All games, and its More rows left out
    for el in ("#sel-task", "#pause-ctl", "#follow-wrap", "#btn-graph", "#btn-inspector"):
        assert f'body[data-allgames="1"] {el}' in s, el
    assert '["inspector", "graph", "follow", "pause"].includes(rows[i][0])' in s
    # the All games queue: debounced, newest answer wins, written only when it changed
    assert "if (S.allGames) { allQueuesSoon(); return; }" in s
    assert "if (seq !== _aqSeq || !S.allGames || S.view !== \"queue\") return;" in s
    assert "if (html !== _aqHtml)" in s and "if (html !== _agHtml)" in s
    # never in a popout; both pickers use one project list
    assert "S.allGames = !!on && multiGame() && !POPOUT;" in s
    assert "const projects = [...new Set([...knownProjects(), S.project].filter(Boolean))].sort();" in s


def test_the_one_game_picker_is_unchanged():
    """With one project the picker's HTML is what it was: no All games option."""
    s = _html()
    assert ('$("#sel-project").innerHTML = (projects.length > 1 ? `<option value="${ALL_GAMES}" '
            '${S.allGames ? "selected" : ""}>All games</option>` : "")') in s
    assert '<select id="qb-project">${multiGame() ? `<option' in s
