"""Checks first, part 4, on the router: the sprint's page says how its agreed checks came out, the
setting says what "done" asks for, and the fixed test tasks can be compared with checks written first."""
import json

import pytest

from foundry_automation import schema
from foundry_router.control_center import ControlCenter, ControlError
from tests.test_checks_first_page import RECORD, _draw, view
from tests.test_control_board import PAGE
from tests.test_control_center import COORD, cc, ingest, login, task_obs  # noqa: F401
from tests.test_fixed_tasks_page_v429d import FIXED, _beat

OUT = {"mode": "on", "result": "FAIL", "commit": "b" * 40, "held": True, "looks": 2, "none": ["C4", "C5"],
       "none_why": {"C5": "no line names it"}, "added": ["tests/checks/T_1_check.lua"], "behind": ["tests/run.luau"], "points": [
    {"label": "C1", "result": "PASS", "why": "", "waived": False, "from": "a" * 12, "files": ["tests/checks/T_1_check.lua"]},
    {"label": "C2", "result": "FAIL", "why": "its Studio check: <b>no coin</b>", "waived": False, "files": ["tests/checks/T_1_check.lua"]},
    {"label": "L3", "result": "UNKNOWN", "why": "a manual suite", "waived": True, "files": []}]}


def test_the_sprints_page_gets_the_outcome_as_the_coordinator_wrote_it(client, cc):  # noqa: F811
    ingest(client, task_obs("IMPLEMENTING", checks_first={**RECORD, "done": {**OUT, "junk": 1}}), headers=COORD)
    login(client)
    assert view(client)["checks_first"]["done"] == OUT
    ingest(client, task_obs("IMPLEMENTING", checks_first=RECORD), headers=COORD)      # off, or not looked at yet
    assert "done" not in view(client)["checks_first"]


def test_the_outcome_is_bounded_and_never_better_than_what_was_sent():
    v = ControlCenter._checks_first_view({"stage": "agreed", "done": {
        "mode": "x", "result": "great", "commit": "c" * 200, "held": "yes", "looks": "many", "none": ["n" * 90] * 90,
        "none_why": {"k" * 90: "w" * 900}, "added": "x", "behind": ["f" * 900] * 90,
        "points": [{"label": "C1", "result": "pass", "why": "w" * 900, "waived": 1, "from": "a" * 90, "files": ["f" * 900] * 9}] * 90 + ["x"]}})["done"]
    assert v["mode"] == "trial" and v["result"] == "UNKNOWN" and len(v["commit"]) == 64 and v["held"] is False and v["looks"] == 0
    assert len(v["none"]) == 40 and len(v["none"][0]) == 20 and len(v["points"]) == 40
    assert v["none_why"] == {"k" * 20: "w" * 300} and "added" not in v and [len(x) for x in v["behind"]] == [300] * 12
    p = v["points"][0]
    assert p["from"] == "a" * 12
    assert p["result"] == "UNKNOWN" and len(p["why"]) == 300 and p["waived"] is False and [len(f) for f in p["files"]] == [300] * 4


@pytest.mark.parametrize("sent", ["PASS", ["PASS"], 5, {}, None])
def test_what_is_no_outcome_is_not_shown(sent):
    assert "done" not in ControlCenter._checks_first_view({"stage": "agreed", "done": sent})


def test_the_page_draws_each_point_and_says_what_it_means(tmp_path):
    html = _draw(tmp_path, {**RECORD, "locked": True, "done": OUT})
    for piece in ("How they came out at <code>bbbbbbbbbbbb</code>", ">passed<", ">no pass<", ">could not be run<",
                  "left to the review", "&lt;b&gt;no coin&lt;/b&gt;", "the review judges them: C4, C5 (no line names it)",
                  "carried over from <code>aaaaaaaaaaaa</code>", "the reviewer sees them: tests/checks/T_1_check.lua",
                  "the reviewer was told: tests/run.luau", "on this page only",
                  "not done while one of them has no pass", "At least once the sprint was not accepted because of it.",
                  "not whether the step helps"):
        assert piece in html, piece
    assert "<b>no coin</b>" not in html
    trial = _draw(tmp_path, {**RECORD, "locked": True, "done": {**OUT, "mode": "trial", "none": []}})
    assert "Trial: this is only looked at. Nothing was held back" in trial and "would have been held back" in trial
    assert "not done while" not in trial and "the review judges them" not in trial
    assert "How they came out" not in _draw(tmp_path, {**RECORD, "locked": True})


def test_the_settings_say_what_done_asks_for():
    said, cmd = schema._AUTO_DESC["checks_first"], schema._AUTO_DESC["checks_first_command"]
    assert "the commit under review" in said and "nothing is held back" in said and "cannot be run is no pass" in said
    assert "exit code 0" in cmd and schema.AUTOMATION_DEFAULTS["checks_first"] == "off"


def test_checks_written_first_can_be_chosen_for_the_fixed_test_tasks(client, cc):  # noqa: F811
    login(client)
    _beat(client, {"proj": FIXED})
    ask = lambda what, key: cc.create_action("owner", [], {"kind": "fixed_tasks", "project_id": "proj",   # noqa: E731
                                                           "idempotency_key": key, "op": "start", "what": what,
                                                           "persona": "P"}, scopes=["admin"])
    a = ask("checks", "k1aaaaaaa")
    [row] = cc.db.query("SELECT payload FROM cc_actions WHERE action_id=?", (a["action_id"],))
    assert json.loads(row["payload"]) == {"op": "start", "what": "checks", "persona": "P"}
    with pytest.raises(ControlError, match="examples or checks"):
        ask("everything", "k2aaaaaaa")
    page = PAGE.read_text(encoding="utf-8")
    assert "both sides know the task's tests, and nobody reviews" in page.lower().replace("\n", " ")
    assert 'checks: "With and without checks written first"' in page and '<option value="checks"' in page
