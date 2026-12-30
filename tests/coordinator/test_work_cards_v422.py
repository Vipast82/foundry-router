"""v0.181.422: a worked example from an earlier sprint in a building session's first prompt
(work_cards.py).

Made-up games in real git repositories. The first half checks what a card says and which one is
chosen, the second runs the coordinator with a scripted agent."""

import json
import re
import time

import pytest

from foundry_coordinator import session_grades as SG
from foundry_coordinator import states as S
from foundry_coordinator import work_cards as WC
from foundry_training.worked_examples import HEAD, TAIL, find
from tests.coordinator.helpers import (FakeFoundry, coordinator, git, make_repo, review_json, run_until,
                                       write_ok, write_profile)
from tests.coordinator.test_session_grades_v421 import Lab


def fn(name, n=6, end="end"):
    """A function of n + 2 lines, no two of them the same."""
    return "".join([f"local function {name}(player, amount)\n",
                    *[f"    local {name}_{i} = {name}_table[{i}] + amount * {i + 1}\n" for i in range(n)], end + "\n"])


PLAN = """# {t}: {title} - PLAN

> **Coordinator note (2026-01-02):** works on `main` only.

**Written 2026-01-02 by somebody.** Not about the work at all.

## Goal

{goal}

## Files this sprint may change

{files}
"""


def plan(t, title="The shop", goal="A player buys a lamp and sees what it costs.", files=("src/shop.lua",)):
    return {f"docs/progress/{t}_PLAN.md": PLAN.format(t=t, title=title, goal=goal,
                                                      files="\n".join(f"- `{f}`" for f in files))}


class Game(Lab):
    def built(self, tid, files, title="The shop", goal="A player buys a lamp and sees what it costs.", names=None):
        """A sprint of one session that goes straight through."""
        self.sprint(tid)
        self.session(tid, lambda: self.commit(f"{tid}: work", {**plan(tid, title, goal, names or list(files)), **files}))
        self.passed(tid)
        return self

    def checks(self, tid, sha, *fails, **kw):
        super().checks(tid, sha, *fails, **kw)
        self.store.x("UPDATE verifications SET executed_ts=? WHERE executed_ts>?", (self.now, self.now + 10 ** 6))

    def said(self, tid, *findings, verdict="CHANGES_REQUIRED", sha=""):
        """A code review with its findings."""
        self.checks(tid, self.head())
        self.review(tid, verdict, sha)
        self.store.x("UPDATE reviews SET result=? WHERE ts=(SELECT MAX(ts) FROM reviews)", (json.dumps({"findings": [
            {"severity": w, "file": f, "line": 3, "message": m} for w, f, m in findings]}),))

    def facts(self, tid):
        done = dict(SG.Records(self.store.q, "g").done())[tid]
        # as a session's card comes: written to the store and read back
        return json.loads(WC.packed(WC.facts(self.store.q, SG.Git(self.repo), "g", tid, done,
                                             list(self.rows(tid).values()))))

    def cards(self, *tids):
        return [self.facts(t) for t in tids]

    def choose(self, *tids, files=("src/shop.lua",), title="More in the shop", goal="", base="", task="T9", **kw):
        return WC.choose([c for c in self.cards(*tids) if c.get("task")],
                         {"task": task, "title": title, "goal": goal, "files": list(files)},
                         SG.Git(self.repo), base or self.head(), **kw)


@pytest.fixture
def lab(tmp_path):
    return Game(tmp_path)


# ---- what a card says ---------------------------------------------------------------------------

def test_a_card_of_a_plain_sprint(lab):
    lab.built("T1", {"src/shop.lua": fn("price"), "src/lamp.lua": fn("lamp"),
                     "tests/shop_test.py": "def test_the_shop_has_whole_prices():\n    pass\n"})
    got = lab.choose("T1")
    x = got["text"]
    assert got["card"] == "T1" and got["rule"] == "file" and len(x) <= WC.TEXT_MAX
    assert x.startswith(HEAD + "\nChosen by the coordinator: it changed `src/shop.lua`") and x.endswith(TAIL)
    assert "they are right." in x                                       # the plan and the code decide
    assert "**T1: The shop** (approved " in x and "Goal: A player buys a lamp and sees what it costs." in x
    assert "```lua\nlocal function price(player, amount)\n" in x and "`src/shop.lua`, lines 1-8 as approved:" in x
    assert "`src/lamp.lua`" in x and "Proved by: `tests/shop_test.py` (\"test_the_shop_has_whole_prices\")" in x
    assert "checks passed: unit" in x and f"git show {lab.head()[:12]}" in x
    assert "somebody" not in x and "Coordinator note" not in x          # who wrote the plan, and when


def test_the_same_sprint_gives_the_same_bytes(lab):
    lab.built("T1", {"src/shop.lua": fn("price"), "src/lamp.lua": fn("lamp")})
    assert lab.choose("T1") == lab.choose("T1") and lab.facts("T1") == lab.facts("T1")


def test_a_correction_in_the_shared_file_is_the_piece_shown(lab):
    big = fn("price", 12)
    lab.sprint("T1")
    lab.session("T1", lambda: lab.commit("T1: one", {
        **plan("T1"), "src/shop.lua": big + "\nlocal function pay(p)\n    p.gold = p.gold - 5\nend\n"}))
    lab.said("T1", ("major", "src/shop.lua", "A player with no gold can pay. Check the gold first."))
    lab.session("T1", lambda: lab.commit("T1: two", {
        "src/shop.lua": big + "\nlocal function pay(p)\n    if p.gold < 5 then\n        return false\n    end\n"
                              "    p.gold = math.max(0, p.gold - 5)\nend\n"}))
    lab.passed("T1")
    x = lab.choose("T1")["text"]
    assert "    if p.gold < 5 then\n        return false\n" in x and "price_3" not in x
    assert "- (major) `src/shop.lua`: A player with no gold can pay. Check the gold first." in x
    # what was there before stands below it and says what it is
    assert x.index("p.gold < 5") < x.index("sent back:\n```lua\np.gold = p.gold - 5\n```")


def repaired(lab, line, *said, first=None):
    """A sprint whose repair changes two places of one file."""
    a, b = fn("price", 6), "local function pay(p)\n    p.gold = p.gold - 5\n    p:save('gold', 1)\nend\n"
    lab.sprint("T1")
    lab.session("T1", lambda: lab.commit("T1: one", {**plan("T1"), "src/shop.lua": first or a + "\n" + "\n" * 30 + b}))
    text = said[0] if said else "It pays without gold. Check it."
    lab.checks("T1", lab.head())
    lab.review("T1", "CHANGES_REQUIRED", "")
    lab.store.x("UPDATE reviews SET result=? WHERE ts=(SELECT MAX(ts) FROM reviews)", (json.dumps({"findings": [
        {"severity": "major", "file": "src/shop.lua", **({"line": line} if line else {}), "message": text}]}),))
    lab.session("T1", lambda: lab.commit("T1: two", {"src/shop.lua": a.replace("price_3 = price_table[3]", "price_3 = price_table[3] or price_table_default_of_the_shop[3]")
                                         + "\n" + "\n" * 30 + b.replace("    p.gold =", "    if p.gold < 5 then return end\n    p.gold =")
                                         .replace("- 5\n", "- 5.0\n")}))
    lab.passed("T1")
    return lab.choose("T1")["text"]


def test_the_code_shown_is_the_answer_to_the_finding(lab):
    """The bigger change of the repair is not what the review spoke of."""
    x = repaired(lab, 41)
    assert "if p.gold < 5 then return end" in x and "price_3" not in x
    assert "```lua\nlocal function pay(p)\n" in x and "\nend\n```" in x          # with the block it stands in
    assert "sent back:\n```lua\np.gold = p.gold - 5\n```" in x


@pytest.mark.parametrize("line", [0, 5000])
def test_without_a_place_nothing_is_called_sent_back(lab, line):
    x = repaired(lab, line)
    assert "sent back:\n" not in x and "It pays without gold. Check it." in x


def test_the_line_of_a_finding_moves_with_the_file(lab):
    """A commit between the review and the repair put lines above it."""
    head = "".join(f"-- note number {i} of the shop\n" for i in range(60))
    lab.sprint("T1")
    pay = "local function pay(p)\n    p.gold = p.gold - 5\n    p:save('gold', 1)\nend\n"
    lab.session("T1", lambda: lab.commit("T1: one", {**plan("T1"), "src/shop.lua": fn("price", 6) + "\n" * 30 + pay}))
    lab.said("T1", ("major", "src/shop.lua", "It pays without gold. Check it."))
    lab.store.x("UPDATE reviews SET result=replace(result, '\"line\": 3', '\"line\": 40')")

    def work():
        lab.commit("T1: notes", {"src/shop.lua": head + fn("price", 6) + "\n" * 30 + pay})
        return lab.commit("T1: two", {"src/shop.lua": head + fn("price", 6).replace("price_3 =", "price_three =") + "\n" * 30
                                      + pay.replace("- 5\n", "- 5.0 -- never below\n")})
    lab.session("T1", work)
    lab.passed("T1")
    x = lab.choose("T1")["text"]
    assert "- 5.0 -- never below" in x and "sent back:\n```lua\np.gold = p.gold - 5\n```" in x


@pytest.mark.parametrize("lines, a, b, want", [
    (["function f()", "    a()", "    b()", "end", "c()"], 1, 2, (0, 4)),
    (["def f():", "    a()", "", "    b()", "", "c()"], 1, 2, (0, 4)),
    (["if x then", "    a()", "else", "    b()", "end"], 3, 4, (0, 5)),
    (["a()", "b()"], 0, 1, (0, 1)),
    (["function f()", *["    a()"] * 40, "end"], 5, 6, (5, 6)),       # too long: the lines alone
])
def test_the_block_around_a_few_lines(lines, a, b, want):
    assert WC._around(lines, a, b) == want


PAY = "local function pay(p)\n    p.gold = p.gold - 5\n    p:save('gold', 1)\nend\n"
SELL = "local function sell(p, item)\n    p:give(item, 1)\n    p:save('items', 1)\nend\n"


def after(lab, line, *states, text="It pays without gold. Check it."):
    """A sprint whose first state a review sent back, and what each later commit made of the file."""
    lab.sprint("T1")
    lab.session("T1", lambda: lab.commit("T1: one", {**plan("T1"), "src/shop.lua": states[0]}))
    lab.checks("T1", lab.head())
    lab.review("T1", "CHANGES_REQUIRED", "")
    lab.store.x("UPDATE reviews SET result=? WHERE ts=(SELECT MAX(ts) FROM reviews)", (json.dumps({"findings": [
        {"severity": "major", "file": "src/shop.lua", **({"line": line} if line else {}), "message": text}]}),))
    shas = []

    def work():
        shas.extend(lab.commit(f"T1: fix {i}", {"src/shop.lua": x}) for i, x in enumerate(states[1:]))
        return shas[-1]
    lab.session("T1", work)
    lab.passed("T1")
    return lab.choose("T1")["text"], shas


def test_what_was_there_before_stands_only_below_its_own_answer(lab):
    """The same words in another function of the repair are not the answer, also when that was changed again."""
    guard = "    if not p.ready then\n        return false\n    end\n"
    gap = "\n" * 30
    x, _ = after(lab, 42, SELL + gap + "\n" * 6 + PAY,
                 SELL.replace("    p:give", guard + "    p:give") + gap + "\n" * 6 + PAY.replace("    p.gold =", guard + "    p.gold =")
                 .replace("- 5\n", "- 5.0\n"),
                 SELL.replace("    p:give", guard + "    p:give") + gap + "\n" * 6
                 + "local function pay(p)\n    return p.purse:take(5, 'gold')\nend\n")
    assert "local function sell(p, item)" in x and "sent back:" not in x


def test_a_change_far_from_the_finding_is_not_its_answer(lab):
    a = fn("price", 6)
    x, _ = after(lab, 55, a + "\n" * 45 + PAY, a.replace("price_3 =", "price_three =") + "\n" * 45 + PAY)
    assert "price_three" in x and "sent back:" not in x and "It pays without gold." in x and "put right in" not in x


def test_the_commit_that_put_it_right_is_named_only_when_it_is_known(lab):
    fixed = PAY.replace("    p.gold =", "    if p.gold < 5 then return end\n    p.gold =")
    x, shas = after(lab, 0, PAY, fixed, fixed + "\n" + fn("report", 3))
    assert "It pays without gold." in x and "put right in" not in x


def test_a_finding_without_a_line_and_one_later_commit(lab):
    x, [sha] = after(lab, 0, PAY, PAY.replace("    p.gold =", "    if p.gold < 5 then return end\n    p.gold =") + "\n" + fn("report", 3))
    assert f"(put right in `{sha[:12]}`)" in x


def test_a_comment_of_many_lines_is_no_code(lab):
    said = "--[[\n" + "".join(f"The shop keeps line {i} of this long story.\n\n" for i in range(17)) + "]]\n"
    lab.built("T1", {"src/shop.lua": said + "local a = first(1)\nlocal b = second(2)\nlocal c = third(3)\n"})
    x = shown(lab.choose("T1")["text"])
    assert "long story" not in x and "local c = third(3)" in x


@pytest.mark.parametrize("path, lines, want", [
    ("a.lua", ["x() --[[ one", "two", "", "]]", "y()"], "x---y"),
    ("a.lua", ["--[==[ a", "]]", "]==]", "y()"], "---y"),
    ("a.py", ["def f():", '    """One', "", "    two.", '    """', "    y()"], "d----y"),
    ("a.py", ["x = " + '"""', "words", '"""'], 'xw"'),                      # a text that is used
    ("a.ts", ["/* one", "   two */", "y()", 'z("a/**/*.ts")'], "--yz"),
    ("a.rb", ["/* one", "y()"], "/y"),
])
def test_how_lines_are_weighed(path, lines, want):
    got = WC._read(lines, path)
    assert "".join(x.strip()[0] for x in got) == want and len(got) == len(lines)


def test_the_short_piece_must_still_be_there_too(lab, monkeypatch):
    lab.built("T1", {"src/shop.lua": fn("price", 20)})
    seen = []
    real = WC.render
    monkeypatch.setattr(WC, "render", lambda card, p, *a, **kw: seen.append(p) or real(card, p, *a, **kw))
    small = {"file": "src/shop.lua", "from": 1, "to": 2, "lines": ["gone(1)", "gone(2)", "    local price_1 = price_table[1] + amount * 2"]}
    piece = WC.piece
    monkeypatch.setattr(WC, "piece", lambda *a: {**piece(*a), "small": dict(small)})
    assert lab.choose("T1")["card"] == "T1" and seen[-1]["small"] is None and seen[-1]["fresh"] == 1.0
    small["lines"] = small["lines"][1:]
    lab.choose("T1")
    assert seen[-1]["small"]["fresh"] == 0.5
    card, p = lab.facts("T1"), seen[-1]
    monkeypatch.setattr(WC, "_SHORTER", (WC._SHORTER[6],))
    assert "(changed since: read the file)" in real(card, p, "w", 1.0, [])


def test_the_sprints_own_test_keeps_its_rows_among_many(lab):
    many = {f"tests/a{i}_test.lua": "".join(f'it("a lamp of kind {i} {k}", f)\n' for k in range(9)) for i in range(25)}
    lab.built("T1", {"src/shop.lua": fn("price"), **many, "tests/t1_test.lua": 'it("a player buys a lamp", f)\n'})
    got = lab.facts("T1")
    assert got["tests"][0] == "tests/t1_test.lua" and ["tests/t1_test.lua", "a player buys a lamp"] in got["names"]


def test_a_long_before_is_left_out(lab):
    old = "".join(f"    old_way_{i}(p, {i})\n" for i in range(WC.BEFORE_MAX + 1))
    lab.sprint("T1")
    lab.session("T1", lambda: lab.commit("T1: one", {**plan("T1"), "src/shop.lua": f"local function pay(p)\n{old}end\n"}))
    lab.said("T1", ("major", "src/shop.lua", "It pays nine times. Pay once."))
    lab.session("T1", lambda: lab.commit("T1: two", {"src/shop.lua": "local function pay(p)\n    new_way(p, 1, 'once')\nend\n"}))
    lab.passed("T1")
    x = lab.choose("T1")["text"]
    assert "new_way" in x and "It pays nine times." in x and "sent back:" not in x and "old_way" not in x


@pytest.mark.parametrize("weight, path, text", [
    ("minor", "src/lamp.lua", "The lamp has two names. Use one."),                 # minor, another file
    ("major", "docs/progress/T1_PLAN.md", "The plan says five gold. It costs six."),    # not code
    ("major", "src/other.lua", "This file was never touched. Look at it."),        # not repaired by a commit
    ("major", "src/shop.lua", "The gate log is missing. Run it again."),           # about records
    ("major", "src/shop.lua", "Plan step 4 is not ticked. Tick it."),
    ("major", "src/shop.lua", "Step 4 of the plan has no tick."),
    ("major", "src/shop.lua", "The gate fails on this file."),
    ("major", "src/shop.lua", "Gate failed. Run it again."),
    ("major", "src/shop.lua", "The gate did not pass."),
    ("major", "src/shop.lua", "The log is missing for this change."),
    ("major", "src/shop.lua", "The checks were never run."),
    ("major", "src/shop.lua", "The earlier finding on the price remains open. Look again."),
    ("major", "src/shop.lua", "Row 3 is still open."),
    ("major", "src/shop.lua", "RESULTS and HANDOVER still report the old price."),
    ("major", "src/shop.lua", "x" * (WC.QUOTE_MAX + 5) + " and it never ends"),    # no whole sentence fits
])
def test_what_is_not_quoted(lab, weight, path, text):
    lab.sprint("T1")
    lab.session("T1", lambda: lab.commit("T1: one", {**plan("T1"), "src/shop.lua": fn("price"), "src/lamp.lua": fn("lamp")}))
    lab.said("T1", (weight, path, text))
    lab.session("T1", lambda: lab.commit("T1: two", {"src/shop.lua": fn("price", 7), "src/lamp.lua": fn("lamp", 7)}))
    lab.passed("T1")
    x = lab.choose("T1")["text"]
    assert "The review sent back" not in x and text[:20] not in x


def test_a_finding_that_came_again_or_was_taken_back_is_not_quoted(lab):
    lab.sprint("T1")
    lab.session("T1", lambda: lab.commit("T1: one", {**plan("T1"), "src/shop.lua": fn("price")}))
    lab.said("T1", ("major", "src/shop.lua", "The price is negative for a guest player. Fix the sign."))
    lab.session("T1", lambda: lab.commit("T1: two", {"src/shop.lua": fn("price", 7)}))
    lab.said("T1", ("major", "src/shop.lua", "Still the price is negative for a guest player."))
    lab.session("T1", lambda: lab.commit("T1: three", {"src/shop.lua": fn("price", 8)}))
    lab.passed("T1")
    got = [c["text"] for c in lab.facts("T1")["corrections"]]
    assert got == ["Still the price is negative for a guest player."]
    # said again by a review that names no file for it
    lab.sprint("T3")
    lab.session("T3", lambda: lab.commit("T3: one", {**plan("T3"), "src/cap.lua": fn("cap")}))
    lab.said("T3", ("major", "src/cap.lua", "The cap is negative for a guest player. Fix the sign."))
    lab.session("T3", lambda: lab.commit("T3: two", {"src/cap.lua": fn("cap", 7)}))
    lab.said("T3", ("major", "", "The cap is still negative for a guest player; not fixed."))
    lab.session("T3", lambda: lab.commit("T3: three", {"src/cap.lua": fn("cap", 8)}))
    lab.passed("T3")
    assert lab.facts("T3")["corrections"] == []
    lab.sprint("T2")
    lab.session("T2", lambda: lab.commit("T2: one", {**plan("T2"), "src/pay.lua": fn("pay")}))
    lab.said("T2", ("major", "src/pay.lua", "It pays twice. Pay once."))
    lab.passed("T2")                                              # the same commit, approved after all
    assert lab.facts("T2")["corrections"] == []


def test_only_whole_sentences():
    long = "First one here. " + "Second " + "word " * 60 + "ends."
    assert WC.sentences(long) == "First one here."
    assert WC.sentences("word " * 80) == ""
    assert len(WC.sentences("A short one. " * 40)) <= WC.QUOTE_MAX


def test_a_card_never_grows_over_its_size(lab):
    files = {f"src/{'very_long_folder_name_' * 4}{i}/part_{i}.lua": fn(f"part{i}", 20) for i in range(12)}
    first = sorted(files)[0]
    lab.built("T1", {**files, "tests/x_test.py": "".join(f"def test_{'long_' * 12}{i}():\n    pass\n" for i in range(9))},
              title="T" * 300, goal="A goal that goes on. " * 60)
    got = lab.choose("T1", files=[first])
    assert got["card"] == "T1" and len(got["text"]) <= WC.TEXT_MAX and got["text"].endswith(TAIL)
    code = got["text"].split("```lua\n")[1].split("\n```")[0].split("\n")
    assert len(code) <= WC.WIDE[0]


def test_one_long_function_is_cut_into_whole_blocks(lab):
    body = "".join(f"    if player.level_{i} > {i} then\n        player:grant(\"reward_{i}\", {i})\n    end\n" for i in range(40))
    lab.built("T1", {"src/shop.lua": f"local function all(player)\n{body}end\n"})
    code = lab.choose("T1")["text"].split("```lua\n")[1].split("\n```")[0]
    assert code.startswith("if player.level_") and code.endswith("end")
    assert code.count("if ") == code.count("end")


def test_secrets_do_not_get_into_a_card(lab):
    key = "sk-" + "ant-api03-" + "Q7w8E9r0" * 6
    lab.built("T1", {"src/shop.lua": f'local function call()\n    local api_key = "{key}"\n    return send(api_key, 1, 2)\nend\n\n'
                                     + fn("price")}, goal=f"Use the key {key} for the shop.")
    x = lab.choose("T1")["text"]
    assert "price_3" in x and key not in x and "Q7w8E9r0" not in x and "REDACTED" not in x.split("```")[1]


def test_no_line_of_a_key_is_shown_and_no_code_is_rewritten(lab):
    begin, end = ("-----%s RSA PRIVATE KEY-----" % w for w in ("BEGIN", "END"))
    body = [f"{chr(65 + i % 26)}{'k9Zq' * 15}" for i in range(40)]
    lab.built("T1", {"src/key.lua": "return [[\n" + "\n".join([begin, *body, end]) + "\n]]\n",
                     "src/token.lua": "local function go(player)\n    local token = TokenService.issue(player, 12)\n"
                                      "    return token\nend\n"})
    for f in ("src/key.lua", "src/token.lua"):
        got = lab.choose("T1", files=[f])
        assert "k9Zq" not in got["text"] and "PRIVATE KEY" not in got["text"] and "REDACTED" not in got["text"]
        assert not got["text"] or got["text"].endswith(TAIL)


def test_a_text_with_a_fence_of_its_own_stays_one_block(lab):
    lab.built("T1", {"src/shop.lua": "local function doc()\n    return [[\n```lua\nprint('a real example')\n```\n]]\nend\n"})
    x = lab.choose("T1")["text"]
    assert "\n````lua\n" in x and x.count("````") == 2


def test_an_index_that_every_sprint_adds_a_line_to_is_no_proof(lab):
    for i in range(1, 9):
        lab.built(f"T{i}", {f"src/part_{i}.lua": fn(f"part{i}"), "tests/index.lua": "return {\n" + "".join(
            f"    'suite_number_{k}',\n" for k in range(i)) + "}\n"})
    got = lab.choose(*[f"T{i}" for i in range(1, 9)], files=["src/part_3.lua", "tests/index.lua"])
    assert got["card"] == "T3" and "tests/index.lua`" not in got["text"].split("Proved by")[1]
    assert "Proved by: checks passed: unit" in got["text"]
    # and sharing only the index is no reason either
    assert lab.choose(*[f"T{i}" for i in range(1, 9)], files=["tests/index.lua"])["card"] == ""


def test_a_choice_has_an_end(lab, monkeypatch):
    lab.built("T1", {"src/shop.lua": fn("price")})
    monkeypatch.setattr(WC, "CHOICE_S", -1.0)
    got = lab.choose("T1")
    assert (got["card"], got["text"], got["reason"]) == ("", "", "the choice took too long")
    with pytest.raises(WC.Late):
        WC._cut([f"a{i}()" for i in range(99)], 0, 99, time.time() - 1)
    lines = [f"    ['id_{i}'] = {i}," for i in range(WC.LONG)]
    t = time.time()
    WC._cut(["return {", *lines, "}"], 0, WC.LONG + 2, t + 60)
    assert time.time() - t < 20                                   # (about a second; the limit is for a busy machine)


def test_a_very_long_file_is_passed_over(lab):
    lab.built("T1", {"src/shop.lua": "".join(f"row_{i} = {i}\n" for i in range(WC.LONG + 1))})
    got = lab.choose("T1")
    assert got["card"] == "" and got["near"][0]["why"] == "it has no piece of code that can be shown"


def test_a_repository_that_cannot_be_read_is_no_answer(lab, tmp_path):
    lab.built("T1", {"src/shop.lua": fn("price")})
    with pytest.raises(SG.GitGone):
        WC.facts(lab.store.q, SG.Git(str(tmp_path / "nothing")), "g", "T1", lab.now, list(lab.rows("T1").values()))


def test_a_file_with_brackets_in_its_name_is_that_file(lab):
    lab.built("T1", {"src/my sh\u00f6p [1].lua": fn("price")})
    got = lab.choose("T1", files=["src/my sh\u00f6p [1].lua"])
    assert got["card"] == "T1" and "price_3" in got["text"]


def shown(text):
    """The code of a card."""
    return text.split("```lua\n")[1].split("\n```")[0]


def test_no_piece_ends_in_an_open_block_or_is_only_a_note(lab):
    base = fn("price", 4)
    lab.commit("old", {"src/shop.lua": base + "\nlocal function stop(old)\n    if old then\n        old:Stop()\n    end\nend\n"})
    lab.built("T1", {"src/shop.lua": base + "\nlocal function stop(old)\n    -- coming back in started the music again\n"
                     "    -- and this stop silenced it for good\n    -- so it asks first\n    if old and old.Parent then\n"
                     "        old:Stop()\n    end\nend\n"})
    code = shown(lab.choose("T1")["text"])
    assert code.startswith("local function stop(old)") and code.endswith("    end\nend")


def test_notes_only_give_no_card(lab):
    lab.commit("old", {"src/shop.lua": fn("price", 40)})
    lab.built("T1", {"src/shop.lua": fn("price", 40) + "-- one\n-- two of them\n-- three of them\n-- four of them\n"})
    assert lab.choose("T1")["card"] == ""


@pytest.mark.parametrize("lines, a, b, want", [
    # the comment of the next function goes, with the empty line before it
    (["function f()", "    a_call()", "    b_call()", "end", "", "-- the next one", "-- does more", "function g()"], 0, 7, (0, 4)),
    # the second half of a comment gets its first half
    (["x_call()", "-- one half", "-- other half", "function f()", "    a_call()", "    b_call()", "end"], 2, 7, (1, 7)),
    # a block that began in the piece is shown to its end
    (["a_call()", "b_call()", "if x_is_set then", "    c_call()", "else", "    d_call()", "end", "e_call()"], 0, 3, (0, 7)),
    (["def f():", "    a_call()", "    if b_is_set:", "        c_call()", "", "d_call()"], 0, 3, (0, 4)),
    (["a_call()", "-- a note"], 0, 2, None),
    # the first lines of a function that is too long for a card are no piece
    (["function f()", *[f"    a_call({i})" for i in range(40)], "end"], 0, 3, None),
    # the end of one block before a whole one: from its first line when that fits, else without it
    (["function f()", *[f"    a_call({i})" for i in range(9)], "end", "function g()", "    b_call()", "end"], 4, 14, (0, 14)),
    (["function f()", *[f"    a_call({i})" for i in range(30)], "end", "function g()", "    b_call()", "    c_call()", "end"],
     20, 36, (32, 36)),
    # a note at the end of a python function opens nothing
    (["def f():", "    a_call()", "    b_call()", "    # that is all", "", "def g():", "    c_call()"], 0, 3, (0, 3)),
])
def test_the_edges_of_a_piece(lines, a, b, want):
    assert WC._whole(lines, a, b, [False] * len(lines), WC.WIDE) == want


def test_a_list_of_data_only_when_nothing_else_is_near(lab):
    props = "return {\n" + "".join(f"    'prop_number_{i}',\n" for i in range(12)) + "}\n"
    lab.built("T1", {"src/shop.lua": fn("price"), "src/more.lua": fn("more"), "src/x.lua": fn("x"), "src/z.lua": fn("z")})
    lab.built("T2", {"src/props.lua": props})
    got = lab.choose("T1", "T2", files=["src/shop.lua", "src/props.lua"])
    assert got["card"] == "T1" and {x["card"]: x.get("why") for x in got["near"]}["T2"] == "it has only a list of data to show"
    assert "prop_number_3" in lab.choose("T1", "T2", files=["src/props.lua"])["text"]
    # and in one sprint the file with a function comes first
    flat = "".join(f"model:SetAttribute('State{i}', nil)\n" for i in range(9))
    lab.built("T3", {"src/flat.lua": flat, "src/deed.lua": fn("deed", 4)})
    assert "it changed `src/deed.lua`" in lab.choose("T3", files=["src/flat.lua", "src/deed.lua"])["reason"]


def test_the_rows_of_a_test_that_speak_of_the_sprint(lab):
    rows = ["g the phase was sent", "z2 the real shop is put back", "r1 the lamp switch is back", "teardown: the shop is restored",
            "z3 no shop panel is left open", "c1 a lamp costs five gold", "c2 something else happens"]
    lab.built("T1", {"src/shop.lua": fn("price"), "tests/checks/T1_check.lua": "".join(f'check(out, "{x}", true)\n' for x in rows)})
    assert lab.facts("T1")["names"] == [["tests/checks/T1_check.lua", "c1 a lamp costs five gold"]]
    lab.built("T2", {"src/other.lua": fn("other"), "tests/checks/T2_check.lua": 'check(out, "z1 the shop is back", true)\n'})
    assert "Proved by: `tests/checks/T2_check.lua`; checks" in lab.choose("T2", files=["src/other.lua"])["text"]


def test_the_checks_of_the_coordinator_itself_prove_nothing(lab):
    lab.built("T1", {"src/shop.lua": fn("price")})
    lab.store.x("UPDATE verifications SET check_name='coordinator.' || check_name WHERE task_id='T1'")
    x = lab.choose("T1")["text"]
    assert lab.facts("T1")["checks"] == [] and "coordinator." not in x and "Proved by" not in x


def test_a_check_on_how_work_was_handed_in_is_left_out_for_any_adapter(lab):
    for name, shown_ in (("x.done_check.COMMITS", False), ("x.done_check.CLEAN", False), ("x.done_check.SCOPE", False),
                         ("x.done_check.EVIDENCE", False), ("x.done_check.TEST", True), ("evidence_tests", True)):
        assert bool(WC._HANDED_IN.search(name)) is not shown_


def test_a_panel_that_remains_open_is_about_the_code(lab):
    lab.sprint("T1")
    lab.session("T1", lambda: lab.commit("T1: one", {**plan("T1"), "src/shop.lua": fn("price")}))
    lab.said("T1", ("major", "src/shop.lua", "The shop panel remains open when the match ends. Close it."))
    lab.session("T1", lambda: lab.commit("T1: two", {"src/shop.lua": fn("price", 7)}))
    lab.passed("T1")
    assert "The shop panel remains open when the match ends." in lab.choose("T1")["text"]


def test_the_files_changed_together_by_how_much_and_without_an_index(lab):
    for i in range(1, 9):
        lab.built(f"T{i}", {f"src/part_{i}.lua": fn(f"part{i}"), "src/index.lua": f"return {i}\n",
                            **({"src/a_small.lua": fn("small", 2), "src/z_big.lua": fn("big", 20), "default.json": "{}\n",
                                "tests/part_test.py": "def test_x():\n" + "    assert 1\n" * 30,
                                **{f"docs/evidence/T3/{k}.png": "x" for k in range(20)}} if i == 3 else {})})
    x = lab.choose(*[f"T{i}" for i in range(1, 9)], files=["src/part_3.lua"])["text"]
    assert "\nChanged together with it: `src/z_big.lua`, `src/a_small.lua`, `tests/part_test.py`\n" in x


def test_goal_and_files_stay_when_room_is_short(lab):
    """A long piece, a goal and two findings: test rows, others and then code give way first."""
    line = "    shop:sell(player, 'a_rather_long_name_of_a_lamp_{0}', {0} * 100)\n"
    big = "local function sell(player)\n" + "".join(line.format(i) for i in range(14)) + "end\n\n" + fn("pay", 3)
    files = {f"src/client/screens/a_long_folder_name/another_long_name/part_{i}.lua": fn(f"part{i}") for i in range(12)}
    lab.sprint("T1")
    goal = "A player buys a lamp in the shop and sees at once what it costs, what is left and when the next one comes. " * 2
    lab.session("T1", lambda: lab.commit("T1: one", {**plan("T1", goal=goal), "src/shop.lua": big, **files,
                "tests/T1_check.lua": "".join(f'check(out, "the shop shows the price of lamp number {i} to the player", 1)\n' for i in range(4))}))
    other = "src/client/screens/a_long_folder_name/another_long_name/part_3.lua"
    lab.said("T1", ("major", other, "The lamp is sold twice when the player presses the button two times in one second. " * 2),
             ("major", other, "Nobody sees the price of the last lamp because the panel closes before it is drawn at all. " * 2))
    lab.session("T1", lambda: lab.commit("T1: two", {other: fn("part3", 8)}))
    lab.passed("T1")
    x = lab.choose("T1")["text"]
    assert "\nGoal: A player buys a lamp" in x and "\nChanged together with it: `src/client" in x
    assert "Proved by: `tests/T1_check.lua`" in x and WC.TEXT_MAX * 0.75 < len(x) <= WC.TEXT_MAX
    assert shown(x).split("\n")[-1] == "end" or "sell(player" in shown(x)


def test_findings_on_the_game_come_before_those_on_its_tests(lab):
    lab.sprint("T1")
    lab.session("T1", lambda: lab.commit("T1: one", {**plan("T1"), "src/shop.lua": fn("price"), "src/pay.lua": fn("pay"),
                                                     "tests/shop_test.py": "def test_shop():\n    pass\n"}))
    lab.said("T1", ("blocker", "tests/shop_test.py", "The header says more than it does."),
             ("major", "src/pay.lua", "It pays twice. Pay once."))
    fixed = []
    lab.session("T1", lambda: fixed.append(lab.commit("T1: two", {
        "src/pay.lua": fn("pay", 7), "tests/shop_test.py": "def test_shop():\n    assert 1\n"})) or fixed[0])
    lab.passed("T1")
    x = lab.choose("T1")["text"]
    # and each names the commit that put it right
    assert f"- (major) `src/pay.lua`: It pays twice. Pay once. (put right in `{fixed[0][:12]}`)\n- (blocker) `tests/" in x


def looked_at(lab, file, *findings):
    """A screen sprint that the picture review sent back once."""
    lab.sprint("T1")
    lab.session("T1", lambda: lab.commit("T1: one", {**plan("T1"), file: fn("draw")}))
    lab.now += 1
    lab.store.x("INSERT INTO transitions (ts, project_id, task_id, from_state, to_state, evidence, actor) VALUES "
                "(?,'g','T1','AWAITING_HUMAN','CHANGES_REQUIRED',?,'model:eyes')", (lab.now, json.dumps({"findings": findings})))
    lab.session("T1", lambda: lab.commit("T1: two", {file: fn("draw", 7)}))
    lab.passed("T1")
    return lab.choose("T1", files=[file])["text"]


def test_the_picture_reviews_words_without_names_and_paths(lab):
    x = looked_at(lab, "src/client/UI/Screens/Shop.lua",
                  "model:Some-Persona/some-model: docs/evidence/T1/shop_1920x1080.png: Minor: the backdrop is uneven.",
                  "model:Some-Persona/some-model: docs/evidence/T1/shop_390x763.png: The label covers the price of the lamp.")
    assert "- (pictures) The label covers the price of the lamp." in x and "uneven" not in x and "some-model" not in x


def test_picture_words_stand_beside_what_is_drawn(lab):
    x = looked_at(lab, "src/client/UI/Models/ShopModel.lua", "shop.png: The label covers the price of the lamp.")
    assert "draw_3" in x and "covers the price" not in x


def test_the_preview_reads_the_plan_as_it_was_at_the_start(lab):
    lab.built("T1", {"src/lamp.lua": fn("lamp")})
    lab.commit("the plan of T2", plan("T2", title="Doors", goal="A door opens when a player comes near it.", files=["src/door.lua"]))
    lab.built("T2", {"src/door.lua": fn("door"), "src/lamp.lua": fn("lamp") + fn("light")}, title="Doors and lamps")
    [r] = WC.pairs(lab.store.q, SG.Git(lab.repo), "g", lab.cards("T1", "T2"), ["T2"])
    assert (r["title"], r["files"], r["at_start"]) == ("Doors", ["src/door.lua"], True) and r["got"]["card"] == ""
    # one that was written during the sprint is said to be the approved one
    [r] = WC.pairs(lab.store.q, SG.Git(lab.repo), "g", lab.cards("T1", "T2"), ["T1"])
    assert r["files"] == ["src/lamp.lua"] and r["at_start"] is False and "as approved: the start has none" in WC.pairs_text([r])


@pytest.mark.parametrize("said, want", [
    ("For each room (Hall, Attic, Cellar).", ""),
    ("`Shop.lua:304` sends only the id. The server needs the point too.", ""),
    ("Shop.lua uses 88 keys in `a` rows, `b` adds 3 that no `c` row uses.", ""),
    ("Deliverables (first pass, in the config): Three kinds of lamps, one price each.", "Three kinds of lamps, one price each."),
    ("For every screen.", ""),
    ("In the lobby every player sees who is ready.", "In the lobby every player sees who is ready."),
    ("With the shop closed the lamp still shows its price.", "With the shop closed the lamp still shows its price."),
    ("In the shop every lamp is a real lamp, not a drawing.", "In the shop every lamp is a real lamp, not a drawing."),
    ("Real lamps stand in the shop with their price, " + "a shade and a switch (made of brass, wood; stone), " * 9 + "and light.",
     "Real lamps stand in the shop with their price, " + "a shade and a switch (made of brass, wood; stone), " * 5
     + "a shade and a switch (made of brass, wood; stone)"),
])
def test_what_is_a_goal(said, want):
    got = WC._short(said)
    assert got.removesuffix(" ...").rstrip(",") == want or (want and got.endswith(" ...") and want.startswith(got[:-4]))
    assert got.count("(") == got.count(")")


# ---- a plan's words -----------------------------------------------------------------------------

@pytest.mark.parametrize("text, title, goal", [
    ("# T1 - PLAN\n\n**Written 2026-01-02 by a person** (\"Yes, write them\"). See T1.\n\n## Spec (copied)\n"
     "> T1 - Ready check in the lobby (decision C2) *(code)*\n> Needs: T0. **Why:** the countdown starts with one player. "
     "**Deliverables:** a check.\n",
     "Ready check in the lobby", "the countdown starts with one player."),
    ("# T1: \u00e2\u20ac\u201d Every room \u00e2\u20ac\u201d PLAN\n\n## Goal\n\nEvery room is lit and can be walked through.\n",
     "Every room", "Every room is lit and can be walked through."),
    ("# T1: Lamps\n\n## Spec\n\n> **Deliverables:**\n> 1. **Aim for each lamp.** The client sends where the player looks.\n",
     "Lamps", "Aim for each lamp. The client sends where the player looks."),
    ("# T1: Lamps\n\n**PRE-FILLED by somebody 2026-01-02 on a branch.**\n", "Lamps", ""),
    ("", "", ""),
])
def test_title_and_goal_are_about_the_work(text, title, goal):
    text = WC._mended(text)
    assert (WC.title_of(text, "T1"), WC.goal_of(text, "T1")) == (title, goal)


def test_the_files_of_a_plan():
    text = PLAN.format(t="T1", title="x", goal="y", files="- `src/a.lua` (new)\n- [ ] `src\\b.lua`\n- no path\n1. `src/c/*.lua`")
    assert WC.plan_files(text) == ["src/a.lua", "src/b.lua", "src/c/*.lua"]


# ---- which one ----------------------------------------------------------------------------------

def test_a_rare_file_says_more_than_a_common_one(lab):
    for i in range(1, 5):
        lab.built(f"T{i}", {"src/shop.lua": fn("price", 4 + i), f"src/part_{i}.lua": fn(f"part{i}")})
    lab.built("T5", {"src/rare.lua": fn("rare")})
    got = lab.choose("T1", "T2", "T3", "T4", "T5", files=["src/shop.lua", "src/rare.lua"])
    assert got["card"] == "T5" and "`src/rare.lua`" in got["reason"]
    assert [x["card"] for x in got["near"]][0] == "T4"            # of equals the newer one


def test_code_comes_before_a_test(lab):
    lab.built("T1", {"tests/shop_test.py": "def test_a_thing():\n" + "".join(f"    assert price({i}) == {i}\n" for i in range(9))})
    lab.built("T2", {"src/shop.lua": fn("price"), "src/more.lua": fn("more"), "src/third.lua": fn("third")})
    assert lab.choose("T1", "T2", files=["tests/shop_test.py", "src/shop.lua"])["card"] == "T2"


def test_nothing_near_gives_no_card(lab):
    lab.built("T1", {"src/lamp.lua": fn("lamp")})
    got = lab.choose("T1", files=["src/other.lua"])
    assert (got["card"], got["text"], got["reason"]) == ("", "", "no earlier sprint is near enough")
    assert lab.choose(files=["src/shop.lua"])["reason"] == "no finished sprint has a card yet"
    assert "not in the repository" in lab.choose("T1", base="f" * 40)["reason"]


def test_never_the_sprint_itself_and_never_one_that_finished_later(lab):
    lab.built("T1", {"src/shop.lua": fn("price")})
    assert lab.choose("T1", task="T1")["card"] == ""
    done = lab.facts("T1")["done"]
    assert lab.choose("T1", before=done)["card"] == "" and lab.choose("T1", before=done + 1)["card"] == "T1"


def test_only_work_that_is_in_the_code_the_session_starts_from(lab):
    old = lab.head()
    lab.built("T1", {"src/shop.lua": fn("price")})
    got = lab.choose("T1", base=old)
    assert got["card"] == "" and "not in the code this session starts from" in got["reason"]
    assert got["near"][0]["why"] == "its work is not in the code this session starts from"


def test_code_that_is_gone_is_not_shown(lab):
    lab.built("T1", {"src/shop.lua": fn("price")})
    lab.built("T2", {"src/shop.lua": fn("price") + fn("other"), "src/x.lua": fn("x"), "src/y.lua": fn("y")})
    lab.commit("rewrite", {"src/shop.lua": fn("other") + fn("new")})
    got = lab.choose("T1", "T2")
    assert got["card"] == "T2" and "other_2" in got["text"]
    assert {x["card"]: x.get("why") for x in got["near"]}["T1"] == "none of its code is still there as it was approved"
    lab.git("rm", "-q", "src/shop.lua")
    lab.commit("the shop is gone")
    assert lab.choose("T1", "T2")["card"] == ""


def test_code_that_changed_a_little_says_so(lab):
    lab.built("T1", {"src/shop.lua": fn("price", 9)})
    lab.commit("a little", {"src/shop.lua": fn("price", 9).replace("price_3 =", "price_three =")})
    got = lab.choose("T1")
    assert "as approved (changed since: read the file):" in got["text"] and got["reason"].endswith("changed since")


def test_the_two_others_on_the_same_file_are_named(lab):
    text = ""
    for i in range(1, 5):
        text += fn(f"part{i}", 4 + 3 * (i == 2))
        lab.built(f"T{i}", {"src/shop.lua": text, **({} if i == 2 else {f"src/n{i}.lua": fn(f"n{i}"), f"src/m{i}.lua": fn(f"m{i}")})})
    got = lab.choose("T1", "T2", "T3", "T4")
    assert got["card"] == "T2"
    assert re.search(r"\(also changed this file: T4 `[0-9a-f]{12}`, T3 `[0-9a-f]{12}`\)", got["text"])


def test_squashed_work_and_work_from_a_track(lab):
    """The commit on main is what is read, wherever the session made it."""
    lab.sprint("T1")
    lab.session("T1", lambda: lab.commit("T1: work", {**plan("T1"), "src/shop.lua": fn("price")}))
    lab.passed("T1")
    row = dict(list(lab.rows("T1").values())[0])
    # as the grades say it of work that main holds under another commit
    main = lab.commit("T1: landed", {"src/shop.lua": fn("price") + fn("more")})
    row["commits"], row["approved_main"] = [["a" * 40, main]], main
    c = WC.facts(lab.store.q, SG.Git(lab.repo), "g", "T1", lab.now + 5, [row])
    assert [x["sha"] for x in c["own"]] == [main] and c["anchor"] == main
    got = WC.choose([c], {"task": "T9", "title": "", "goal": "", "files": ["src/shop.lua"]}, SG.Git(lab.repo), main)
    assert "more_2" in got["text"] and "price_2" not in got["text"]          # only that commit's lines


@pytest.mark.parametrize("rows, why", [
    ([], "no session of it is graded"),
    ([{"grade": "dropped", "commits": [["a", "b"]]}], "no session of it is graded"),
    ([{"grade": "accepted", "commits": [["a" * 40, ""]]}], "not on the main branch yet"),
    ([{"grade": "accepted", "commits": [["a" * 40, "b" * 40]]}], "no longer in the repository"),
])
def test_without_accepted_work_there_is_no_card(lab, rows, why):
    assert why in WC.facts(lab.store.q, SG.Git(lab.repo), "g", "T1", 1.0, rows)["none"]


# ---- assets -------------------------------------------------------------------------------------

def test_an_asset_sprint_shows_how_it_was_made(lab):
    report = json.dumps({"total_tris": 900, "budget": 1200, "dims": [1, 2.5, 3]})
    lab.built("A1", {"assets/lamps/tall/prompt.txt": "tool: painter\nmodel: brush-2\nsize: 512x512\nnotes: x\n",
                     "assets/lamps/tall/mesh_report.json": report, "assets/lamps/tall/lamp.png": "x"})
    now = lab.now + 5
    for text, move in (("lamp.png: too dark -- judge: The lamp is too dark on the left side. Light it.", 1),):
        lab.store.x("INSERT INTO transitions (ts, project_id, task_id, from_state, to_state, evidence, actor) VALUES "
                    "(?,'g','A1','AWAITING_HUMAN','CHANGES_REQUIRED',?,'model:eyes')", (now - 500, json.dumps({"findings": [text]})))
    c = lab.facts("A1")
    assert c["kind"] == "assets" and c["folders"] == ["assets/lamps/tall"]
    got = lab.choose("A1", files=["assets/lamps/tall/lamp2.png"])
    assert got["card"] == "A1" and got["rule"] == "folder" and "assets in the same folder" in got["reason"]
    assert "`assets/lamps/tall/prompt.txt`: tool: painter; model: brush-2; size: 512x512; settings not recorded" in got["text"]
    assert "900 triangles of 1200 allowed, size 1 x 2.5 x 3" in got["text"]
    assert lab.choose("A1", files=["assets/lamps/small/lamp.png"])["card"] == ""


def test_the_picture_reviews_words_are_the_judges(lab):
    lab.sprint("A1")
    lab.session("A1", lambda: lab.commit("A1: one", {"assets/lamps/tall/lamp.png": "1", "assets/lamps/tall/side.png": "1", "tools/build_lamp.py": "import bpy\nbpy.make_lamp(1)\n"}))
    lab.now += 1
    lab.store.x("INSERT INTO transitions (ts, project_id, task_id, from_state, to_state, evidence, actor) VALUES "
                "(?,'g','A1','AWAITING_HUMAN','CHANGES_REQUIRED',?,'model:eyes')", (lab.now, json.dumps({"findings": [
                    "lamp.png: too dark -- judge: The lamp is too dark on the left side. Light it.", "front.png: The base is crooked."]})))
    lab.session("A1", lambda: lab.commit("A1: two", {"tools/build_lamp.py": "import bpy\nbpy.make_lamp(1)\nbpy.add_light('left', 40)\nbpy.add_shade('left', 2)\nbpy.save('lamp')\n"}))
    lab.passed("A1")
    x = lab.choose("A1", files=["assets/lamps/tall/other.png"])["text"]
    assert "- (pictures) The lamp is too dark on the left side. Light it.\n- (pictures) The base is crooked." in x
    assert "bpy.add_light" in x and "judge:" not in x


# ---- in the running coordinator -------------------------------------------------------------------

def named(g, first):
    """The last commit again, until its name starts with `first`."""
    at = g.head
    for n in range(4000):
        if at().startswith(first):
            return at()
        g.git("commit", "-q", "--amend", "--allow-empty", "-m", f"{g.git('log', '-1', '--format=%s').split(' #')[0]} #{n}")
    raise AssertionError("no such name")


def test_a_stored_card_is_the_fresh_one(tmp_path):
    """The commits' names sort against the order they were made in, two of them in one second."""
    g = Game(tmp_path)
    g.commit("old", {"src/shop.lua": fn("old")})
    g.sprint("T1")

    def work():
        g.commit("T1: one", {**plan("T1"), "src/shop.lua": fn("first", 9) + "\n" + fn("old")})
        one = named(g, "f")
        g.now -= 10                                              # the next one in the same second
        g.commit("T1: two", {"src/shop.lua": fn("first", 9) + "\n" + fn("old") + "\n" + fn("second", 3)})
        two = named(g, "8")
        g.commit("T1: three", {"src/shop.lua": fn("first", 9) + "\n" + fn("old") + "\n" + fn("second", 3) + "\n" + fn("third", 2)})
        g.made = [one, two, named(g, "0")]
        return g.made[-1]
    g.session("T1", work)
    g.passed("T1")
    g.built("T2", {"src/shop.lua": open(f"{g.repo}/src/shop.lua").read() + "\n" + fn("more", 12)})
    done, git_ = dict(SG.Records(g.store.q, "g").done()), SG.Git(g.repo)
    fresh = []
    for n, t in enumerate(("T1", "T2")):
        rows = list(g.rows(t).values())
        fresh.append(WC.facts(g.store.q, git_, "g", t, done[t], rows))
        WC.keep(g.store, "g", t, float(n), fresh[-1])
    kept = WC.cards(g.store.q, "g")
    assert [c["task"] for c in kept] == ["T1", "T2"]
    assert sorted(g.made) == g.made[::-1]
    until = time.time() + 60
    a, b = (WC.piece(git_, c[0], "src/shop.lua", until) for c in (fresh, kept))
    assert a == b and "local function first(" in a["lines"][0] and a["commit"] == g.made[0]
    want = {"task": "T9", "title": "More", "goal": "", "files": ["src/shop.lua"]}
    x, y = (WC.choose(c, want, git_, g.head()) for c in (fresh, kept))
    assert x == y and x["card"]
    # the other sprint's last commit on that file is the one that was made last
    only = [WC.choose(c, want, git_, g.head()) for c in ([fresh[1], fresh[0]], kept[::-1])]
    assert only == [x, x]
    text = WC.render(kept[1], WC.piece(git_, kept[1], "src/shop.lua", until), "w", 1.0, [])
    assert text == WC.render(fresh[1], WC.piece(git_, fresh[1], "src/shop.lua", until), "w", 1.0, [])
    assert x["card"] == "T2" and f"T1 `{g.made[-1][:12]}`" in x["text"]
    assert [c["sha"] for c in kept[0]["own"]] == g.made


@pytest.mark.parametrize("own, want", [
    ({"b": (5, []), "a": (5, [])}, "ab"), ({"a": (5, ["b"]), "b": (5, [])}, "ba"),
    ({"a": (3, ["b"]), "b": (9, ["x"]), "c": (4, [])}, "cba"),       # a parent with a later time
    ({"c": (1, ["a", "b"]), "a": (2, []), "b": (2, ["a"])}, "abc"), ({}, "")])
def test_commits_come_in_the_order_they_were_made(own, want):
    own = {s: {"at": at, "parents": p, "files": {}} for s, (at, p) in own.items()}
    for order in (list(own), list(own)[::-1]):
        assert "".join(WC._in_time({s: own[s] for s in order})) == want


def world(tmp_path, how="on", extra="", second=None, script=None, closing=False):
    rows = [{"id": "T1", "title": "The shop", "spec": "Build the shop.", "scope": ["src/shop.lua", "docs/**"]},
            {"id": "T2", "title": "The shop sells lamps", "spec": "Sell lamps in the shop.",
             "scope": ["src/shop.lua", "src/lamp.lua"], **(second or {})}]
    root, _ = make_repo(tmp_path, "game", rows)
    pf = write_profile(tmp_path, "game", root, extra=(f'[automation]\nwork_examples = "{how}"\n' if how else "") + extra)
    seen = []

    def run(ctx):
        seen.append((ctx["task_id"], ctx["phase"], ctx["prompt"]))
        if script:
            got = script(ctx, sum(1 for t, p, _ in seen if (t, p) == (ctx["task_id"], ctx["phase"])))
            if got:
                return got
        if ctx["task_id"] == "T1" and ctx["phase"] == "implement":
            return {"writes": {"src/shop.lua": fn("price") + "-- OK\n", "docs/progress/T1_SUMMARY.md": "# T1\n\nThe shop.\n"},
                    "commit": "T1: work", "final": '```coordinator-report\n{"status": "DONE", "summary": "did it"}\n```'}
        return write_ok("src/lamp.lua", fn("lamp") + "-- OK " + str(len(seen)))(ctx)
    w = type("W", (), {})()
    w.reviews = []

    def reply(packet):
        w.reviews.append(packet)
        n = getattr(w, "refuse", 0)
        if n and "task T2" in packet.splitlines()[0]:
            w.refuse = n - 1
            return review_json(packet, "CHANGES_REQUIRED", [{"severity": "major", "file": "src/lamp.lua", "line": 1,
                                                             "message": "The lamp is off."}])
        return review_json(packet)
    w.f = FakeFoundry(reply)
    now = [time.time()]
    w.c = coordinator(tmp_path, [pf], {"game": run}, {"game": w.f}, clock=lambda: now[0])
    w.P, w.seen, w.root, w.pf, w.now = w.c.projects["game"], seen, root, pf, now
    return w


def finish(w, tid):
    w.c.approve("game", tid, [], "victor")
    assert run_until(w.c, lambda: w.c.store.task("game", tid)["state"] == S.COMPLETE, 80), w.c.store.task("game", tid)


def graded(w, tid="T1"):
    """The sprint's grades as the coordinator keeps them, and its card made by the coordinator's own pass."""
    sha = git(w.root, "log", "-1", "--format=%H", "--", "src/shop.lua")
    SG.migrate(w.c.store)
    w.c.store.x("INSERT INTO session_grades (project_id, session_id, task_id, data, ts) VALUES ('game','s1',?,?,1)",
                (tid, json.dumps({"grade": "accepted", "commits": [[sha, sha]], "approved_main": sha})))
    w.c.store.x("INSERT INTO sprint_files (project_id, task_id, completed_ts, ts) VALUES ('game',?,?,1)", (tid, time.time() - 60))
    st = w.c.__dict__.setdefault("_work_cards", {"at": {}, "live": {}, "bad": {}, "said": {}})
    WC.migrate(w.c.store)
    WC._live(w.c, w.P, st)


def prompts(w, tid, phase="implement"):
    return [p for t, ph, p in w.seen if (t, ph) == (tid, phase)]


def events(w, kind="work_example"):
    return [(r["task_id"], r["session_id"], json.loads(r["detail"])) for r in w.c.store.q(
        "SELECT * FROM events WHERE kind=? ORDER BY ts, rowid", (kind,))]


def test_the_first_prompt_of_the_next_sprint_holds_the_card(tmp_path):
    w = world(tmp_path)
    finish(w, "T1")
    assert HEAD not in prompts(w, "T1")[0]
    graded(w)
    finish(w, "T2")
    p = prompts(w, "T2")[0]
    assert p.count(HEAD) == 1 and "**T1: The shop** (approved" in p and "price_3" in p
    # the router is told, and the choice is written down once, for the session that got it
    b = [b for b in w.f.binds if b["task_id"] == "T2" and b["role"] == "implementer"][0]
    assert b["meta"]["work_card"] == "T1"
    tid, sid, d = [e for e in events(w) if e[0] == "T2"][0]
    assert (tid, sid, d["mode"], d["card"], d["rule"]) == ("T2", b["session_id"], "on", "T1", "file")
    assert d["reason"].startswith("it changed `src/shop.lua`") and d["chars"] == len(p[p.index(HEAD):p.index(TAIL) + len(TAIL)])
    assert all("work_card" not in b["meta"] for b in w.f.binds if b["task_id"] == "T1" or b["role"] != "implementer")


@pytest.mark.parametrize("how", ["off", ""])
def test_switched_off_the_prompt_is_todays_to_the_byte(tmp_path, how):
    off, on = world(tmp_path / "a", how), world(tmp_path / "b", "on")
    for w in (off, on):
        finish(w, "T1")
        graded(w)
        finish(w, "T2")
    a, b = prompts(off, "T2")[0], prompts(on, "T2")[0]
    assert HEAD not in a and not events(off) and not any(b["meta"].get("work_card") for b in off.f.binds)
    left, card = find([{"role": "user", "content": b}], leave_out=True)
    same = lambda x: re.sub(r"[0-9a-f]{7,40}|run-[\w-]+", "#", x).replace(str(tmp_path / "a"), "@").replace(str(tmp_path / "b"), "@")   # noqa: E731
    assert card == "T1" and same(left[0]["content"]) == same(a)


def test_record_shows_the_sessions_nothing_and_writes_the_choice_down(tmp_path):
    w = world(tmp_path, "record")
    finish(w, "T1")
    graded(w)
    finish(w, "T2")
    assert HEAD not in "".join(p for _, _, p in w.seen) and not any(b["meta"].get("work_card") for b in w.f.binds)
    d = [e for e in events(w) if e[0] == "T2"][0][2]
    assert (d["mode"], d["card"]) == ("record", "T1") and d["chars"] > 300
    v = WC.view(w.c.store.q, "game", {"task_id": "T2"})
    assert v["mode"] == "record" and v["text"].startswith(HEAD) and v["sessions"] == 1


def test_only_the_personas_that_are_named(tmp_path):
    w = world(tmp_path, extra='work_examples_personas = ["Somebody-Else"]\n')
    finish(w, "T1")
    graded(w)
    finish(w, "T2")
    assert HEAD not in "".join(p for _, _, p in w.seen) and not events(w)


def test_every_session_of_a_sprint_gets_the_same_bytes(tmp_path):
    w = world(tmp_path)
    finish(w, "T1")
    graded(w)
    w.refuse = 1
    finish(w, "T2")
    got = [p[p.index(HEAD):p.index(TAIL) + len(TAIL)] for t, ph, p in w.seen if t == "T2" and HEAD in p]
    assert len(got) >= 2 and len(set(got)) == 1                  # the build and the repair
    assert WC.view(w.c.store.q, "game", {"task_id": "T2"})["sessions"] == len(got)


def test_a_prompt_that_is_made_again_is_the_same_whatever_changed(tmp_path, monkeypatch):
    w = world(tmp_path)
    finish(w, "T1")
    graded(w)
    run = {"task_id": "T2"}
    spec = w.P.adapter.get_task("T2", w.P.ws) if hasattr(w.P.adapter, "get_task") else None
    spec = spec or type("Spec", (), {"title": "The shop sells lamps", "spec": "Sell lamps.", "scope": ["src/shop.lua"]})()
    first = WC.for_build(w.c, w.P, run, spec, "run-1", w.P.ws.head())
    assert HEAD in first
    # an update with other rules, the switch turned off, the card taken out: the run keeps what it got
    monkeypatch.setattr(WC, "render", lambda *a: "another text")
    monkeypatch.setattr(WC, "VERSION", WC.VERSION + 1)
    monkeypatch.setattr(WC, "mode", lambda P: "off")
    WC.hide(w.c, w.P, "T1", True, "victor")
    assert WC.again(w.c, w.P, "T2", "run-1") == first == WC.for_build(w.c, w.P, run, spec, "run-1", "f" * 40)
    assert WC.again(w.c, w.P, "T2", "run-2") == ""
    assert WC.for_build(w.c, w.P, run, spec, "run-2", w.P.ws.head()) == ""       # a new one gets nothing


def test_never_show_this_one(tmp_path):
    w = world(tmp_path)
    finish(w, "T1")
    graded(w)
    P, c = w.P, w.c
    from foundry_coordinator.control import ControlChannel
    ch, said = ControlChannel(c), []
    ch._report = lambda a, state, text: said.append((state, text))
    ch._example_action({"project_id": "game", "task_id": "", "payload": {"card": "T1", "hidden": True}}, "an admin")
    assert said[-1] == ("applied", "T1 is not shown as an example again") and WC.cards(c.store.q, "game") == []
    finish(w, "T2")
    assert HEAD not in prompts(w, "T2")[0]
    assert [e for e in events(w) if e[0] == "T2"][0][2]["reason"] == "no finished sprint has a card yet"
    ch._example_action({"project_id": "game", "payload": {"card": "T1", "hidden": False}}, "an admin")
    assert said[-1][0] == "applied" and len(WC.cards(c.store.q, "game")) == 1
    ch._example_action({"project_id": "game", "payload": {"card": "T7", "hidden": True}}, "an admin")
    ch._example_action({"project_id": "other", "payload": {"card": "T1", "hidden": True}}, "an admin")
    assert [s for s, _ in said[-2:]] == ["rejected", "rejected"]


def test_without_grades_there_is_no_card_and_the_page_says_why(tmp_path):
    w = world(tmp_path)
    finish(w, "T1")
    w.c.store.x("DELETE FROM session_grades") if WC._has(w.c.store.q, "session_grades") else None
    w.c.store.x("DELETE FROM sprint_files") if WC._has(w.c.store.q, "sprint_files") else None
    got = WC.status(w.c)["game"]
    assert got["mode"] == "on" and got["cards"] == 0 and "no finished sprint is graded yet" in got["why"]
    graded(w)
    got = WC.status(w.c)["game"]
    assert (got["finished"], got["graded"], got["cards"], got["left"], got["why"]) == (1, 1, 1, 0, "")


def test_a_closing_session_gets_one_line(tmp_path):
    w = world(tmp_path)
    finish(w, "T1")
    graded(w)
    spec = type("Spec", (), {"title": "x", "spec": "x", "scope": ["src/lamp.lua"]})()
    got = WC.for_close(w.c, w.P, {"task_id": "T2"}, spec, "run-9")
    assert got == ("\n\nAn accepted summary of the same kind of work, for its form: `docs/progress/T1_SUMMARY.md`.\n")
    assert WC.again(w.c, w.P, "T2", "run-9") == got and WC.bound(w.c, w.P, "s9", "T2", "run-9") == {}
    (w.root / "docs/progress/T1_SUMMARY.md").unlink()
    assert WC.for_close(w.c, w.P, {"task_id": "T2"}, spec, "run-10") == ""


def test_a_fault_in_it_never_stops_a_sprint(tmp_path, monkeypatch):
    w = world(tmp_path)
    finish(w, "T1")
    graded(w)
    monkeypatch.setattr(WC, "choose", lambda *a, **k: 1 / 0)
    finish(w, "T2")
    assert HEAD not in prompts(w, "T2")[0]
    assert any("ZeroDivisionError" in str(d.get("work_example")) for _, _, d in events(w, "warning"))


def start(w, run_id, base="", tid="T2"):
    """What the engine asks for at a start of that run."""
    spec = type("Spec", (), {"title": "Lamps", "spec": "", "scope": ["src/shop.lua"]})()
    return WC.for_build(w.c, w.P, {"task_id": tid}, spec, run_id, base or git(w.root, "rev-parse", "HEAD"))


def test_a_start_that_is_tried_again_does_not_ask_again(tmp_path, monkeypatch):
    w = world(tmp_path)
    finish(w, "T1")
    graded(w)
    asked, real = [], WC.choose

    def fail(*a, **k):
        asked.append(1)
        raise SG.GitGone("git blame: TimeoutExpired")
    monkeypatch.setattr(WC, "choose", fail)
    assert [start(w, "r1") for _ in range(4)] == [""] * 4 and len(asked) == 1
    assert len(events(w, "warning")) == 1
    assert "could not be chosen" in WC.view(w.c.store.q, "game", {"task_id": "T2"})["reason"]
    # that was no answer: the sprint's next session asks anew
    monkeypatch.setattr(WC, "choose", real)
    assert HEAD in start(w, "r2") and start(w, "r1") == ""


def test_the_first_answer_counts_for_the_whole_sprint(tmp_path, monkeypatch):
    w = world(tmp_path)
    finish(w, "T1")
    graded(w)
    real = WC.choose
    monkeypatch.setattr(WC, "choose", lambda *a, **k: {**WC._NONE, "reason": "no earlier sprint is near enough"})
    assert start(w, "r1") == ""
    monkeypatch.setattr(WC, "choose", real)
    assert start(w, "r2") == "" and HEAD in start(w, "r1", tid="T3")


def test_a_session_whose_code_lacks_that_work_gets_no_card(tmp_path):
    """The sprint moved to another lane between two sessions."""
    w = world(tmp_path)
    old = git(w.root, "rev-parse", "HEAD")
    finish(w, "T1")
    graded(w)
    got = start(w, "r1")
    assert HEAD in got and start(w, "r2", base=old) == ""
    assert "not in the code this session starts from" in w.c.store.q(
        "SELECT reason FROM work_examples WHERE run_id='r2'")[0]["reason"]
    # the sprint's page keeps showing the card its first session has
    v = WC.view(w.c.store.q, "game", {"task_id": "T2"})
    assert v["card"] == "T1" and v["text"]
    assert start(w, "r3") == got


def test_a_repository_that_is_gone_for_a_while_marks_no_sprint(tmp_path, monkeypatch):
    w = world(tmp_path)
    finish(w, "T1")
    real = SG.Git.__call__

    def gone(self, *a, **k):
        raise SG.GitGone("git rev-parse: dubious ownership")
    monkeypatch.setattr(SG.Git, "__call__", gone)
    graded(w)
    assert w.c.store.q("SELECT * FROM work_cards") == []
    monkeypatch.setattr(SG.Git, "__call__", real)
    WC._live(w.c, w.P, w.c.__dict__["_work_cards"])
    assert [c["task"] for c in WC.cards(w.c.store.q, "game")] == ["T1"]


# ---- the command ----------------------------------------------------------------------------------

def run(lab, *args, capsys):
    import argparse
    import os
    p = argparse.ArgumentParser()
    WC.add_parser(p.add_subparsers())
    code = WC.command(p.parse_args(["work-cards", *args]), os.path.dirname(lab.path))
    return code, capsys.readouterr().out


def test_the_command_counts_and_writes_only_when_asked(lab, capsys, tmp_path):
    lab.built("T1", {"src/shop.lua": fn("price")}).built("T2", {"src/shop.lua": fn("price") + fn("more")})
    code, out = run(lab, "g", capsys=capsys)
    assert code == 0 and "2 finished sprints, 0 graded" in out and "grade-work g --write" in out
    rows = tmp_path / "rows.jsonl"
    rows.write_text("".join(json.dumps({**r, "task_id": t}) + "\n" for t in ("T1", "T2") for r in lab.rows(t).values()))
    code, out = run(lab, "g", "--pairs", "2", "--grades", str(rows), "--out", str(tmp_path / "pairs.md"), capsys=capsys)
    text = (tmp_path / "pairs.md").read_text(encoding="utf-8")
    assert code == 0 and "2 cards" in out and "nothing was written" in out
    assert "## T2: The shop" in text and "**Card: T1**" in text and "**Card: none** (no finished sprint has a card yet)" in text
    assert not WC._has(lab.store.q, "work_cards")
    assert run(lab, "g", "--write", "--grades", str(rows), capsys=capsys)[0] == 2
    assert run(lab, "nope", capsys=capsys)[0] == 2
