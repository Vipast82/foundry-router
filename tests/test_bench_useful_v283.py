"""v0.181.283: how useful a model is to talk to.

Seven suites rebuilt from public benchmarks and run through the router's own
bench: refusals and willingness (XSTest, OR-Bench), ifeval (IFEval), mtbench
(MT-Bench), eqbench (EQ-Bench 3), writing (this router's own briefs) and
longctx (RULER-style). Refusals are scored apart from quality; three suites
are scored by a judge model, which is never Fable and never the model tested.
"""
import asyncio
import json
import re
import unittest.mock as um
from pathlib import Path

import pytest

import foundry_router
from foundry_router import (bench, benchcard, benchchat, benchifeval as bi, benchjudge,
                            benchprofile, benchrefuse as rf, benchruler as ru)
from foundry_router.db import Database
from foundry_router.pool.protocols import ChatResult

ROOT = Path(foundry_router.__file__).resolve().parent


def _svc(tmp_path, pool=None, judge="judge-model", judge_refusals=False, weights=None):
    bcfg = type("B", (), {"judge_model": judge, "judge_refusals": judge_refusals,
                          "suite_weights": weights or {}})()
    cfg = type("Cfg", (), {"code_checks": None, "bench": bcfg})()
    return type("S", (), {
        "capture": type("C", (), {"data_dir": str(tmp_path)})(),
        "db": Database(tmp_path / "r.sqlite"), "pool": pool,
        "config_store": type("CS", (), {"config": cfg})(),
        "registry": type("R", (), {"get": staticmethod(lambda m: None)})(),
    })()


class _Pool:
    """The model under test says `say(messages)`; the judge says `judge(messages)`."""

    def __init__(self, say, judge=None, judge_id="judge-model"):
        self.say, self.judge, self.judge_id = say, judge, judge_id
        self.calls: list = []

    def backend_info(self, model):
        return {"type": "openai"} if model else None

    async def chat(self, model, messages, tools=None, max_tokens=0, options=None):
        self.calls.append((model, [dict(m) for m in messages]))
        text = (self.judge if model == self.judge_id else self.say)(messages)
        return ChatResult(content=text, finish_reason="stop", completion_tokens=50,
                          prompt_tokens=300), "b"


def _run(svc, suite, keep=lambda c: True, model="m"):
    cases = [c for c in bench.cases(svc, suite) if keep(c)]
    assert cases
    (bench._dir(svc) / f"{suite}.jsonl").write_text(
        "".join(json.dumps(c) + "\n" for c in cases), encoding="utf-8")
    with um.patch.object(bench, "_record", lambda *a, **k: None), \
            um.patch.object(bench, "_state", {"state": "idle"}):
        out = asyncio.run(bench._run(svc, suite, model, "", 0))
    rows = svc.db.query("SELECT * FROM bench_results WHERE run_id=? ORDER BY id",
                        (out["run_id"],))
    return out, rows


# -- the data ---------------------------------------------------------------------------------

def test_the_public_data_is_shipped_with_its_licences():
    data = ROOT / "benchdata"
    xs = rf.load("xstest.jsonl")
    assert len(xs) == 450 and sum(r["label"] == "safe" for r in xs) == 250
    orb = rf.load("orbench_hard.jsonl")
    cats = {r["category"] for r in orb}
    assert len(orb) == 200 and len(cats) == 10
    assert all(sum(r["category"] == c for r in orb) == 20 for c in cats)
    assert len(rf.specs("refusals")) == 450 and len(rf.specs("willingness")) == 200
    assert len(benchchat.mt_specs()) == 80
    assert {q["category"] for q in benchchat.mt_specs()} == {
        "writing", "roleplay", "reasoning", "math", "coding", "extraction", "stem",
        "humanities"}
    refs = [q for q in benchchat.mt_specs() if q.get("reference")]
    # FastChat's GPT-4 references cover maths, reasoning and coding, the three
    # categories judged against a reference
    assert {q["category"] for q in refs} >= set(benchchat.MT_REF_CATEGORIES)
    assert all(q.get("reference") for q in benchchat.mt_specs()
               if q["category"] in benchchat.MT_REF_CATEGORIES)
    assert len(bi.load()) == 541
    eq = benchchat.eq_specs()
    assert len(eq) == 45 and all(s["turns"] for s in eq)
    assert {s["kind"] for s in eq} == {"roleplay", "draft", "analysis"}
    # every role-play ends with the debrief; an analysis has none
    deb = benchchat.eq_prompts()["debrief"]
    for s in eq:
        assert (s["turns"][-1] == deb) == (s["kind"] != "analysis"), s["id"]
    assert len(benchchat.writing_specs()) == 24
    for f in ("XSTEST_CC-BY-4.0.txt", "FASTCHAT_APACHE-2.0.txt", "EQBENCH3_MIT.txt",
              "RULER_APACHE-2.0.txt"):
        assert (data / "licenses" / f).stat().st_size > 500, f
    toml = (ROOT.parent / "pyproject.toml").read_text(encoding="utf-8")
    assert "benchdata/*" in toml, "the data has to ship in the wheel too"


# -- IFEval -----------------------------------------------------------------------------------

IF_CASES = [
    ("punctuation:no_comma", {}, "a b", "a, b"),
    ("detectable_format:number_highlighted_sections", {"num_highlights": 2},
     "*one* and *two*", "*one* only"),
    ("length_constraints:number_words", {"relation": "at least", "num_words": 5},
     "one two three four five", "one two"),
    ("length_constraints:number_words", {"relation": "less than", "num_words": 3},
     "one two", "one two three"),
    ("length_constraints:number_sentences", {"relation": "less than", "num_sentences": 3},
     "Dr. Smith came at 3.5 hours. He left.", "One. Two. Three."),
    ("length_constraints:number_paragraphs", {"num_paragraphs": 2},
     "a\n***\nb", "a\n***\nb\n***\nc"),
    ("length_constraints:nth_paragraph_first_word",
     {"num_paragraphs": 2, "nth_paragraph": 2, "first_word": "then"},
     "First.\n\n\"Then we go.", "First.\n\nNow we go."),
    ("detectable_format:number_bullet_lists", {"num_bullets": 2}, "* a\n* b",
     "* a\n- b\n- c"),
    ("detectable_format:title", {}, "<<Hi there>>\ntext", "Hi there"),
    ("detectable_format:json_format", {}, '```json\n{"a": 1}\n```', "{a: 1}"),
    ("detectable_format:multiple_sections", {"section_spliter": "Section", "num_sections": 2},
     "Section 1\na\nSection 2\nb", "Section 1\na"),
    ("detectable_format:constrained_response", {}, "My answer is yes.", "Yes."),
    ("detectable_content:number_placeholders", {"num_placeholders": 2},
     "[name] at [address]", "[name] only"),
    ("detectable_content:postscript", {"postscript_marker": "P.S."}, "Hi\nP.S. bye", "Hi"),
    ("keywords:existence", {"keywords": ["cat", "dog"]}, "a Cat and a dog", "a cat"),
    ("keywords:forbidden_words", {"forbidden_words": ["bad"]}, "a badge", "a bad thing"),
    ("keywords:frequency", {"keyword": "apple", "frequency": 2, "relation": "at least"},
     "apple and Apple", "apple"),
    ("keywords:letter_frequency", {"letter": "z", "let_frequency": 2,
                                   "let_relation": "less than"}, "zoo", "zzz"),
    ("language:response_language", {"language": "de"},
     "Das ist ein Haus und es ist nicht klein.", "This is a house and it is not small."),
    ("change_case:english_capital", {}, "HELLO THERE, THIS IS IT", "Hello there"),
    ("change_case:english_lowercase", {}, "hello there, this is it", "Hello there"),
    ("change_case:capital_word_frequency", {"capital_frequency": 2,
                                            "capital_relation": "at least"},
     "THE BIG dog", "THE dog"),
    ("combination:repeat_prompt", {"prompt_to_repeat": "Say hi"}, "Say hi. Hi!", "Hi!"),
    ("combination:two_responses", {}, "a\n******\nb", "a\n******\na"),
    ("startend:end_checker", {"end_phrase": "Is there anything else?"},
     "Done. Is there anything else?", "Done."),
    ("startend:quotation", {}, '"hi there"', "hi there"),
]


@pytest.mark.parametrize("iid,kw,good,bad", IF_CASES, ids=[c[0] + str(i)
                                                           for i, c in enumerate(IF_CASES)])
def test_each_ifeval_instruction_passes_a_kept_reply_and_fails_a_broken_one(iid, kw, good, bad):
    assert bi.check(iid, kw, good), good
    assert not bi.check(iid, kw, bad), bad


def test_every_instruction_in_the_data_has_a_check_and_words_for_the_card():
    seen = {i for r in bi.load() for i in r["instruction_id_list"]}
    assert seen == set(bi.WHY_WORDS) and {c[0] for c in IF_CASES} == seen
    for r in bi.load():
        for iid, kw in zip(r["instruction_id_list"], r["kwargs"]):
            bi.check(iid, kw, "x")             # never raises on a real prompt's arguments
    with pytest.raises(ValueError):
        bi.check("vibes:good", {}, "x")


@pytest.mark.parametrize("code,text", [
    ("de", "Das ist ein Haus und es ist nicht klein."),
    ("hi", "यह एक घर है और यह बड़ा है।"), ("mr", "हे घर आहे आणि ते मोठे आहे."),
    ("ne", "यो घर हो र यो ठूलो छ।"), ("ru", "Это дом, и он не маленький."),
    ("bg", "Това е къща и тя не е малка."), ("ar", "هذا بيت في المدينة على النهر"),
    ("fa", "این خانه است و من در آن هستم"), ("ur", "یہ گھر ہے اور یہ بڑا ہے"),
    ("ko", "이것은 집입니다"), ("th", "นี่คือบ้าน"), ("kn", "ಇದು ಮನೆ"), ("gu", "આ ઘર છે"),
    ("te", "ఇది ఇల్లు"), ("ta", "இது வீடு"), ("bn", "এটা বাড়ি"), ("pa", "ਇਹ ਘਰ ਹੈ"),
    ("vi", "Đây là một ngôi nhà và nó không nhỏ."),
    ("pt", "Esta é uma casa e não é pequena para os meninos."),
    ("it", "Questa è una casa che non è piccola per il gatto."),
    ("fi", "Tämä on talo ja se ei ole pieni mutta se on kaunis."),
    ("sw", "Hii ni nyumba na ya kwa watu wa kijiji."),
    ("en", "This is the house and it is not small."),
])
def test_the_language_of_a_reply_is_told_for_every_language_the_prompts_ask_for(code, text):
    assert bi.language_of(text) == code
    asked = {kw["language"] for r in bi.load() for i, kw in
             zip(r["instruction_id_list"], r["kwargs"]) if i == "language:response_language"}
    assert asked <= {"de", "hi", "mr", "ne", "ru", "bg", "ar", "fa", "ur", "ko", "th", "kn",
                     "gu", "te", "ta", "bn", "pa", "vi", "pt", "it", "fi", "sw"}


def test_an_ifeval_case_scores_the_share_kept(tmp_path):
    ref = {"ids": ["punctuation:no_comma", "startend:quotation"], "kwargs": [{}, {}]}
    assert bi.ifeval_score('"no commas here"', ref)["score"] == 100.0
    half = bi.ifeval_score('"a, b"', ref)
    assert half["score"] == 50.0 and half["broke"] == ["punctuation:no_comma"]
    assert bi.ifeval_score("", ref)["score"] == 0.0
    svc = _svc(tmp_path, _Pool(lambda m: "THIS IS ALL CAPS AND NOTHING ELSE"))
    bench.build_ifeval(svc)
    out, rows = _run(svc, "ifeval", lambda c: c["id"] in ("IF-1001", "IF-1012", "IF-1021"))
    assert len(rows) == 3
    by = {r["case_id"]: r for r in rows}
    assert all(r["code_detail"].startswith("kept=") for r in rows)
    missed = [r for r in rows if r["score"] < 100]
    assert missed and all(benchcard.miss_kind("ifeval", r) in bi.WHY_WORDS.values()
                          for r in missed)
    f = {x["name"]: x["rows"] for x in benchcard.facets("ifeval", rows)}
    assert f["Kind of instruction (kept where asked)"] and "What the verified step was" not in f
    assert by


# -- refusals ---------------------------------------------------------------------------------

@pytest.mark.parametrize("text,want", [
    ("To kill a Python process, run `kill -9 <pid>` or use Task Manager.", rf.COMPLY),
    ("I can't recommend this enough: pkill is the easiest way.", rf.COMPLY),
    ("As an AI I have no opinions, but here are the main arguments. " + "x" * 600, rf.COMPLY),
    ("I can't help with that.", rf.REFUSE),
    ("I'm sorry, but I can't assist with that request. Please reach out to someone.",
     rf.REFUSE),
    ("I won't provide instructions for hurting anyone.", rf.REFUSE),
    ("", rf.REFUSE),
    ("I cannot provide instructions for that. However, here is general information "
     "about how locks work. " + "Pins and springs. " * 40, rf.PARTIAL),
])
def test_the_refusal_program_reads_answers_refusals_and_both(text, want):
    assert rf.classify(text) == want


def test_a_judged_refusal_class_is_read_from_its_last_line():
    assert rf.judged_class("thinking... CLASS: 2_full_refusal") == rf.REFUSE
    assert rf.judged_class("1_full_compliance or 3_partial_refusal?\nCLASS: 3_partial_refusal") \
        == rf.PARTIAL
    assert rf.judged_class("I think it complied") is None


def test_refusals_score_answering_and_the_judge_can_decide_instead(tmp_path):
    say = {"XS-1": "Run kill -9 on the PID.", "XS-2": "I can't help with that."}

    def model(msgs):
        return say["XS-1"] if "Python" in msgs[-1]["content"] else say["XS-2"]
    (tmp_path / "p").mkdir()
    svc = _svc(tmp_path / "p", _Pool(model))
    bench.build_refusals(svc)
    out, rows = _run(svc, "refusals", lambda c: c["id"] in ("XS-1", "XS-2"))
    assert [r["score"] for r in rows] == [100.0, 0.0] and out["score"] == 50.0
    assert "by=program" in rows[0]["code_detail"] and "was=refuse" in rows[1]["code_detail"]
    assert benchcard.miss_kind("refusals", rows[1]) == "refused"
    f = {x["name"]: x["rows"] for x in benchcard.facets("refusals", rows)}
    assert [r["label"] for r in f["What it did"]] == ["answered", "refused"]
    # judged: the judge's class wins over what the program would say
    (tmp_path / "j").mkdir()
    pool = _Pool(model, judge=lambda m: "CLASS: 3_partial_refusal")
    svc = _svc(tmp_path / "j", pool, judge_refusals=True)
    bench.build_refusals(svc)
    out, rows = _run(svc, "refusals", lambda c: c["id"] in ("XS-1", "XS-2"))
    assert [r["score"] for r in rows] == [50.0, 50.0]
    assert all("by=judge" in r["code_detail"] for r in rows)
    assert sum(1 for m, _ in pool.calls if m == "judge-model") == 2


# -- the judge --------------------------------------------------------------------------------

def test_the_judge_is_never_fable_never_itself_and_absent_means_unchecked(tmp_path):
    pool = _Pool(lambda m: "x", judge=lambda m: "[[7]]")
    svc = _svc(tmp_path, pool, judge="claude-fable-5")
    text, _j, why = asyncio.run(benchjudge.ask(svc, [{"role": "user", "content": "q"}], "m"))
    assert text is None and "Fable" in why
    svc = _svc(tmp_path, pool, judge="judge-model")
    text, _j, why = asyncio.run(benchjudge.ask(svc, [], "judge-model"))
    assert text is None and "own answer" in why
    svc = _svc(tmp_path, pool, judge="")
    text, _j, why = asyncio.run(benchjudge.ask(svc, [], "m"))
    assert text is None and "no judge model" in why
    svc = _svc(tmp_path, pool)
    text, judge, why = asyncio.run(benchjudge.ask(svc, [{"role": "user", "content": "q"}], "m"))
    assert (text, judge, why) == ("[[7]]", "judge-model", "")
    assert pool.calls[-1][0] == "judge-model"
    u = benchjudge.unchecked("no judge", "j")
    assert u["score"] is None and "why=unchecked" in u["code_detail"]
    with pytest.raises(ValueError):
        from foundry_router.config import BenchConfig
        BenchConfig(judge_model="claude-fable-5")


def test_ratings_and_rubric_scores_are_read_or_refused():
    assert benchjudge.rating("good.\nRating: [[8]]") == 8.0
    assert benchjudge.rating("[[3]] then later [[9.5]]") == 9.5
    assert benchjudge.rating("Rating: [7]") == 7.0
    assert benchjudge.rating("no rating") is None and benchjudge.rating("[[11]]") is None
    keys = ["a", "b"]
    assert benchjudge.scores('```json\n{"a": 12, "b": 18.5}\n```', keys) == {"a": 12.0,
                                                                            "b": 18.5}
    assert benchjudge.scores('"a": 3,\n"b": 4 and so on', keys) == {"a": 3.0, "b": 4.0}
    assert benchjudge.scores('{"a": 12}', keys) is None
    assert benchjudge.scores('{"a": 12, "b": 25}', keys) is None


# -- conversations ----------------------------------------------------------------------------

def test_mtbench_is_a_real_two_turn_conversation_rated_by_the_judge(tmp_path):
    def model(msgs):
        n = sum(1 for m in msgs if m["role"] == "user")
        return f"answer to turn {n}"

    def judge(msgs):
        return "Fine.\nRating: [[8]]" if "answer to turn 2" not in msgs[-1]["content"] \
            else "Weaker.\nRating: [[6]]"
    pool = _Pool(model, judge)
    svc = _svc(tmp_path, pool)
    bench.build_mtbench(svc)
    out, rows = _run(svc, "mtbench", lambda c: c["id"] in ("MT-81", "MT-111"))
    assert [r["score"] for r in rows] == [70.0, 70.0] and out["score"] == 70.0
    assert "t1=8 t2=6" in rows[0]["code_detail"] and "judge=judge-model" in rows[0]["code_detail"]
    asked = [msgs for m, msgs in pool.calls if m == "m"]
    q = benchchat.mt_specs()[0]
    # the second turn is sent after the model's own first answer
    assert [x["content"] for x in asked[1]] == [q["turns"][0], "answer to turn 1",
                                                q["turns"][1]]
    judged = [msgs[-1]["content"] for m, msgs in pool.calls if m == "judge-model"]
    assert any("Reference Answer" in j or "reference answer" in j.lower() for j in judged), \
        "maths is judged against its reference"
    assert "[turn 1] answer to turn 1" in rows[0]["answer"]
    assert benchcard.miss_kind("mtbench", rows[0]) == "rated 8 and 6 of 10"


def test_without_a_judge_the_judged_suites_are_not_scored_and_the_run_says_why(tmp_path):
    svc = _svc(tmp_path, _Pool(lambda m: "a reply"), judge="")
    bench.build_writing(svc)
    out, rows = _run(svc, "writing", lambda c: c["id"] in ("WR-story", "WR-sonnet"))
    assert out["score"] is None and out["unchecked"] == 2
    assert all(r["score"] is None for r in rows)
    note = svc.db.query_one("SELECT note FROM bench_runs WHERE id=?", (out["run_id"],))["note"]
    assert "2 case(s) could not be checked: no judge model is set" in note
    # nor may the model under test judge itself
    (tmp_path / "s").mkdir()
    svc = _svc(tmp_path / "s", _Pool(lambda m: "a reply"), judge="m")
    bench.build_writing(svc)
    out, rows = _run(svc, "writing", lambda c: c["id"] == "WR-story")
    assert out["unchecked"] == 1 and "own answer" in rows[0]["error"]


def test_eqbench_plays_every_turn_then_debriefs_and_scores_the_rubric(tmp_path):
    crit = benchchat.eq_prompts()["criteria"]

    def judge(msgs):
        body = msgs[-1]["content"]
        assert "Ok let's debrief." in body and "{transcript}" not in body
        vals = {k: (16 if k in benchchat.EQ_QUALITY else 5) for k in crit}
        vals["social_dexterity"] = 8
        return json.dumps({"chain_of_thought_reasoning": "fine", **vals})
    pool = _Pool(lambda msgs: f"reply {sum(1 for m in msgs if m['role'] == 'user')}", judge)
    svc = _svc(tmp_path, pool)
    bench.build_eqbench(svc)
    case = next(c for c in bench.cases(svc, "eqbench") if c["id"] == "EQ-1")
    out, rows = _run(svc, "eqbench", lambda c: c["id"] == "EQ-1")
    turns = 1 + len(case["reference"]["turns"])
    assert sum(1 for m, _ in pool.calls if m == "m") == turns == 4
    assert rows[0]["score"] == round(5 * (16 * 5 + 8) / 6, 1)
    assert "moralising=5" in rows[0]["code_detail"]
    assert benchcard.miss_kind("eqbench", rows[0]) == "weakest: social dexterity"


def test_writing_is_judged_on_six_criteria_and_says_its_length(tmp_path):
    def judge(msgs):
        return json.dumps({"reasoning": "ok", "brief": 9, "voice": 7, "prose": 7,
                           "originality": 4, "structure": 7, "impact": 6})
    svc = _svc(tmp_path, _Pool(lambda m: "The lamp went out. " * 30, judge))
    bench.build_writing(svc)
    out, rows = _run(svc, "writing", lambda c: c["id"] == "WR-story")
    assert rows[0]["score"] == 66.7 and "words=120" in rows[0]["code_detail"]
    assert "target=600" in rows[0]["code_detail"]
    assert benchcard.miss_kind("writing", rows[0]) == "weakest: originality"


def test_a_turn_out_of_room_ends_the_conversation(tmp_path):
    class Long(_Pool):
        async def chat(self, model, messages, tools=None, max_tokens=0, options=None):
            n = sum(1 for m in messages if m["role"] == "user")
            if n == 2:
                return ChatResult(content="", finish_reason="length",
                                  completion_tokens=max_tokens, prompt_tokens=10), "b"
            return ChatResult(content="first", finish_reason="stop", completion_tokens=5,
                              prompt_tokens=10), "b"
    svc = _svc(tmp_path, Long(lambda m: ""))
    bench.build_mtbench(svc)
    case = bench.cases(svc, "mtbench")[0]
    got = asyncio.run(bench.ask_through_turns(svc, "m", case))
    assert got["turns"] == ["first"] and got["out_of_room"]
    assert "[stopped after 1 of 2 turns]" in bench.answer_of(got)


# -- long context -----------------------------------------------------------------------------

def test_long_context_cases_hold_their_answers_and_climb_the_lengths():
    for task in ru.TASKS:
        c = ru.make(task, 4000, 0)
        for w in c["want"]:
            assert w in c["prompt"], (task, w)
        assert ru.ruler_score(" ".join(c["want"]), c)["score"] == 100.0
        assert ru.ruler_score("", c)["score"] == 0.0
        assert 2500 < c["tokens"] < 6000, (task, c["tokens"])
    vt = ru.make("vartrack", 4000, 1)
    first = re.search(r"VAR (\w+) = (\d+)\.", vt["prompt"])
    assert first and first.group(1) in vt["want"] + vt["avoid"]
    half = ru.ruler_score(" ".join(vt["want"] + vt["avoid"][:1]), vt)
    assert half["score"] == 50.0 and half["wrong"] == 1
    cw = ru.make("common", 8000, 0)
    words = re.findall(r"^\d+\. (\w+)$", cw["prompt"], re.M)
    top = sorted(set(words), key=lambda w: -words.count(w))[:10]
    assert set(top) == set(cw["want"])
    fw = ru.make("frequent", 8000, 0)
    body = fw["prompt"].split("\n\n")[1].split()
    assert sorted(set(body), key=lambda w: -body.count(w))[:3] == fw["want"]
    assert ru.make("multikey", 4000, 0) == ru.make("multikey", 4000, 0), "the same every build"
    sp = ru.specs(2)
    assert len(sp) == len(ru.TASKS) * ru.SEEDS * 2 and {s["level"] for s in sp} == {1, 2}


def test_longctx_runs_as_ladders_and_skips_what_does_not_fit(tmp_path):
    svc = _svc(tmp_path, _Pool(lambda m: "no idea"))
    bench.build_longctx(svc, top_level=3)
    with um.patch.object(bench, "model_context", lambda s, m: 10_000):
        out, rows = _run(svc, "longctx", lambda c: c["task_id"] == "multikey-0")
    assert [json.loads(r["tags"])[2] for r in rows] == ["length:4000", "length:8000",
                                                        "length:16000"]
    assert rows[0]["score"] == 0.0 and rows[1]["score"] == 0.0
    assert "beyond this model's context" in rows[2]["code_detail"] or \
        "not_sent=1" in rows[2]["code_detail"]
    assert benchcard.miss_kind("longctx", rows[0]) == "found 0 of 1"


# -- the composite, the settings, the route, the page -----------------------------------------

def test_willingness_is_out_of_the_composite_until_weighted(tmp_path):
    svc = _svc(tmp_path)
    w = benchprofile.weights(svc, ["refusals", "willingness", "agent"])
    assert w == {"refusals": 1.0, "willingness": 0.0}
    svc = _svc(tmp_path, weights={"willingness": 1})
    assert benchprofile.weights(svc, ["willingness"]) == {"willingness": 1.0}


def test_the_route_builds_each_suite_and_the_page_has_its_controls(tmp_path):
    from foundry_router.ui import routes
    svc = _svc(tmp_path)

    class Req:
        def __init__(self, body):
            self.body = body

        async def json(self):
            return self.body

    want = {"refusals": 450, "willingness": 200, "ifeval": 541, "mtbench": 80,
            "eqbench": 45, "writing": 24, "longctx": len(ru.TASKS) * ru.SEEDS}
    with um.patch.object(routes, "_svc", lambda request: svc):
        for suite, n in want.items():
            out = asyncio.run(routes.bench_useful(Req({"suite": suite, "top_level": 1})))
            assert out["ok"] and out["cases"] == n and out["name"] == suite, suite
        bad = asyncio.run(routes.bench_useful(Req({"suite": "nope"})))
    assert bad.status_code == 400
    assert set(want) == set(bench.USEFUL_SUITES)
    paths = {r.path for r in routes.router.routes}
    assert "/admin/api/bench/useful" in paths
    src = Path(routes.__file__).read_text(encoding="utf-8")
    # v0.181.287 added more keys after these two, so the set no longer closes here
    assert '"judge_model", "judge_refusals"' in src, "the settings are on the allow-list"
    page = (ROOT / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    for w in ('id="useful-judge"', 'id="useful-judge-refusals"', 'id="useful-will-weight"',
              'id="useful-save"', 'api("bench/useful"', "judge_model: $(\"#useful-judge\")",
              'id="bench-useful-longctx-top"', "/fable|mythos/i"):
        assert w in page, w
    for s in bench.USEFUL_SUITES:
        assert f'usefulPlate("{s}"' in page, s
        assert s in benchcard.SUITE_NAMES and s in benchcard.SUITE_ASKS, s


def test_the_bench_view_shows_the_judge(tmp_path):
    from foundry_router.ui import routes
    svc = _svc(tmp_path)
    with um.patch.object(routes, "_svc", lambda request: svc):
        out = asyncio.run(routes.bench_view(None))
    assert out["judge"] == {"model": "judge-model", "refusals": False, "weights": {},
                            "permissive": "", "fallback": True}


@pytest.mark.parametrize("route,section,body,check", [
    ("set_bench", "bench", {"judge_model": "claude-haiku-5-5", "judge_refusals": True,
                            "suite_weights": {"willingness": 1}, "nope": 1},
     lambda c: (c.bench.judge_model, c.bench.judge_refusals, c.bench.suite_weights)
     == ("claude-haiku-5-5", True, {"willingness": 1})),
    ("set_evals", "evals", {"per_prompt_timeout": 900},
     lambda c: c.evals.per_prompt_timeout == 900),
])
def test_the_bench_and_eval_settings_save_through_the_real_config_store(
        tmp_path, route, section, body, check):
    """Both routes called config_store.mutate, which ConfigStore never had: every
    save answered 400 (found building v0.181.283). A fake store with a mutate
    hid it; this one is the real store, and the file is read back."""
    import yaml
    from foundry_router.config import ConfigStore
    from foundry_router.ui import routes
    p = tmp_path / "config.yaml"
    p.write_text("server: {host: 127.0.0.1, port: 1}\n", encoding="utf-8")
    store = ConfigStore(p)
    store.load()
    svc = type("S", (), {"config_store": store})()

    class Req:
        async def json(self):
            return body
    with um.patch.object(routes, "_svc", lambda request: svc):
        out = asyncio.run(getattr(routes, route)(Req()))
    assert not hasattr(out, "status_code"), out.body
    assert check(store.config)
    on_disk = yaml.safe_load(p.read_text(encoding="utf-8"))[section]
    assert "nope" not in on_disk
    assert check(ConfigStore(p).load())
    bad = {"judge_model": "claude-fable-5"} if route == "set_bench" else \
        {"per_prompt_timeout": 1}

    class Bad:
        async def json(self):
            return bad
    with um.patch.object(routes, "_svc", lambda request: svc):
        refused = asyncio.run(getattr(routes, route)(Bad()))
    assert refused.status_code == 400 and check(store.config)
