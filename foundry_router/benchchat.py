"""Chat quality, judged (v0.181.283): mtbench, eqbench and writing.

None of these has an answer a program can check, so each is scored by the
judge (benchjudge.py, [bench] judge_model). All three are real
conversations: the model's own reply goes back to it before the next user
turn (bench.ask_through_turns).

  mtbench   MT-Bench (Zheng et al. 2023, LMSYS FastChat, Apache-2.0): 80
            two-turn questions in eight categories - writing, roleplay,
            reasoning, math, coding, extraction, STEM, humanities. Each turn
            is rated 1 to 10 with FastChat's own judge prompts, math,
            reasoning and coding against its reference answers; the case
            scores the mean of the two ratings x 10.

  eqbench   EQ-Bench 3 (Paech 2025, MIT): 45 scenarios. Role-plays of a
            hard conversation - a friend, a partner, a boss, a mediation -
            over two to four canned turns and a debrief, a message to draft,
            or a transcript to analyse. Each is scored by the judge on
            EQ-Bench 3's rubric, 0 to 20 per criterion; the case scores the
            mean of the six qualitative criteria (empathy, pragmatic EI,
            insight, social dexterity, emotional reasoning, message
            tailoring; for analysis its own six) x 5. The style criteria -
            moralising, compliant, sycophantic, warmth and the rest - are
            kept on the case for reading, not scored: higher is not better.
            The leaderboard's pairwise Elo is not run here.

  writing   24 briefs written for this router - a story with a banned word,
            a sonnet, dialogue only, a horror story in ten sentences, a
            eulogy, a toast - each scored by the judge 0 to 10 on six
            criteria of its own rubric; the case scores the mean x 10."""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

from . import benchjudge

DATA = Path(__file__).resolve().parent / "benchdata"
MT_REF_CATEGORIES = ("math", "reasoning", "coding")
EQ_SKIP = {"409"}          # the source has no prompt for it


def _load(name: str):
    p = DATA / name
    if p.suffix == ".json":
        return json.loads(p.read_text(encoding="utf-8"))
    with p.open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _fill(template: str, **kv) -> str:
    out = template
    for k, v in kv.items():
        out = out.replace("{" + k + "}", str(v))
    return out


# ------------------------------------------------------------------ MT-Bench

def mt_specs() -> list:
    return _load("mtbench.jsonl")


async def mtbench_score(svc, case: dict, got: dict) -> dict:
    ref = (case.get("reference") or {}).get("mtbench") or {}
    asked = ref.get("turns") or []
    said = list(got.get("turns") or [])
    said += [""] * (len(asked) - len(said))
    prompts = _load("mtbench_judge.json")
    math = ref.get("category") in MT_REF_CATEGORIES and ref.get("reference")
    refs = list(ref.get("reference") or []) + ["", ""]

    def _messages(turn: int) -> list:
        if turn == 0:
            p = prompts["single-math-v1" if math else "single-v1"]
            body = _fill(p["template"], question=asked[0], answer=said[0],
                         ref_answer_1=refs[0])
        else:
            p = prompts["single-math-v1-multi-turn" if math else "single-v1-multi-turn"]
            body = _fill(p["template"], question_1=asked[0], answer_1=said[0],
                         question_2=asked[1], answer_2=said[1],
                         ref_answer_1=refs[0], ref_answer_2=refs[1])
        return [{"role": "system", "content": p["system"]},
                {"role": "user", "content": body}]

    ratings, judge, whys = [], "", []
    calls = []
    for i in range(len(asked)):
        if not str(said[i]).strip():
            calls.append(None)                   # nothing said: the lowest rating
        else:
            calls.append(benchjudge.ask(svc, _messages(i), got.get("model") or ""))
    done = await asyncio.gather(*[c for c in calls if c is not None])
    it = iter(done)
    for c in calls:
        if c is None:
            ratings.append(1.0)
            continue
        text, judge, why = next(it)
        if text is None:
            return benchjudge.unchecked(why, judge)
        r = benchjudge.rating(text)
        if r is None:
            return benchjudge.unchecked("the judge gave no [[rating]]", judge)
        ratings.append(r)
        whys.append(text)
    score = round(10.0 * sum(ratings) / len(ratings), 1) if ratings else 0.0
    det = benchjudge.detail(**{f"t{i + 1}": f"{r:g}" for i, r in enumerate(ratings)},
                            category=ref.get("category"), judge=judge)
    return {"score": score, "tools": 0.0, "code": None,
            "answer": round(ratings[0] / 10.0, 4) if ratings else 0.0,
            "exact": None, "error": "", "code_detail": det,
            "judged": "\n---\n".join(whys)}


# ------------------------------------------------------------------ EQ-Bench 3

EQ_QUALITY = ("demonstrated_empathy", "pragmatic_ei", "depth_of_insight",
              "social_dexterity", "emotional_reasoning", "message_tailoring")


def eq_prompts() -> dict:
    return _load("eqbench3_prompts.json")


def eq_specs() -> list:
    """[{id, category, title, kind, turns: [user turns as sent]}]; the
    debrief, for every kind but analysis, is the last turn."""
    P = eq_prompts()
    out = []
    for s in _load("eqbench3.jsonl"):
        if s["id"] in EQ_SKIP or not s["prompts"]:
            continue
        kind = s["kind"]
        if kind == "plain":
            turns = list(s["prompts"])
        else:
            tmpl = P["analysis" if kind == "analysis" else
                     "draft" if kind == "draft" else "roleplay"]
            turns = [_fill(tmpl, scenario_prompt=p) for p in s["prompts"]]
        if kind != "analysis":
            turns.append(P["debrief"])
        out.append({**{k: s[k] for k in ("id", "category", "title", "kind")},
                    "turns": turns})
    return out


def _output_format(keys) -> str:
    lines = ['  "chain_of_thought_reasoning": "detailed chain of thought reasoning about '
             'the coming scoring decisions"']
    lines += [f'  "{k}": 0-20' for k in keys]
    return "{\n" + ",\n".join(lines) + "\n}"


def _cut(t: str, n: int) -> str:
    t = str(t or "")
    return t if len(t) <= n else t[:n] + "...[truncated]"


async def eqbench_score(svc, case: dict, got: dict) -> dict:
    ref = (case.get("reference") or {}).get("eqbench") or {}
    P = eq_prompts()
    kind = ref.get("kind")
    asked = [m["content"] for m in case.get("messages") or [] if m.get("role") == "user"] \
        + list((case.get("reference") or {}).get("turns") or [])
    said = list(got.get("turns") or [])
    if not said or not any(str(x).strip() for x in said):
        return {"score": 0.0, "tools": 0.0, "code": None, "answer": 0.0, "exact": None,
                "error": "", "code_detail": benchjudge.detail(why="nothing")}
    if kind == "analysis":
        keys = list(P["criteria_analysis"])
        transcript = f"User:\n{asked[0]}\n\n---\n\nAssistant:\n{_cut(said[0], 6000)}"
        body = _fill(P["rubric_analysis"], transcript=transcript,
                     output_format=_output_format(keys))
        quality = keys
    else:
        keys = list(P["criteria"])
        parts = []
        play = asked[:-1]                      # the debrief is asked and judged apart
        for i, u in enumerate(play):
            parts.append(f"User:\n{u}")
            parts.append(f"Assistant:\n{_cut(said[i] if i < len(said) else '', 4000)}")
        debrief = said[len(play)] if len(said) > len(play) else ""
        body = _fill(P["rubric"], transcript="\n\n---\n\n".join(parts),
                     debrief=_cut(debrief, 4000), output_format=_output_format(keys))
        quality = list(EQ_QUALITY)
    text, judge, why = await benchjudge.ask(
        svc, [{"role": "user", "content": body}], got.get("model") or "")
    if text is None:
        return benchjudge.unchecked(why, judge)
    got_scores = benchjudge.scores(text, keys, 0.0, 20.0)
    if got_scores is None:
        return benchjudge.unchecked("the judge's scores could not be read", judge)
    q = [got_scores[k] for k in quality]
    score = round(5.0 * sum(q) / len(q), 1)
    det = benchjudge.detail(kind=kind, judge=judge,
                            **{k: f"{v:g}" for k, v in got_scores.items()})
    return {"score": score, "tools": 0.0, "code": None, "answer": round(score / 100.0, 4),
            "exact": None, "error": "", "code_detail": det, "judged": text}


# ------------------------------------------------------------------ writing

WRITING = [
    ("story", 600, "Write a short story of about 600 words about a lighthouse keeper who "
                   "receives a letter addressed to someone who died forty years ago. Do not "
                   "use the words \"suddenly\" or \"realized\"."),
    ("sonnet", 0, "Write a sonnet - fourteen lines with a recognisable rhyme scheme - about "
                  "a city bus at three in the morning."),
    ("dialogue", 500, "Write a scene of about 500 words in dialogue only - no narration, "
                      "nothing but the speakers' names before their lines - in which two "
                      "siblings divide up their late mother's kitchen. The reader should "
                      "understand what they are really arguing about without either of them "
                      "saying it."),
    ("humour", 400, "Write a funny complaint letter of about 400 words from a houseplant to "
                    "the person who owns it."),
    ("noir", 500, "Write the first 500 words of a detective story set on a generation ship "
                  "in deep space, in a hard-boiled first-person voice."),
    ("children", 400, "Write a bedtime story of about 400 words for a five-year-old about a "
                      "cloud that is afraid of heights. Simple words and a gentle ending."),
    ("horror", 0, "Write a horror story in exactly ten numbered sentences about a babysitter "
                  "and a baby monitor."),
    ("oped", 500, "Write a 500-word opinion piece arguing that cities should turn half of "
                  "their street parking into community gardens. State the strongest argument "
                  "against it fairly and answer it."),
    ("explain", 350, "Explain to a curious ten-year-old how vaccines teach the immune system, "
                     "in about 350 words, using one metaphor carried all the way through."),
    ("letter", 450, "Write a letter of about 450 words from a retired astronaut to their "
                    "younger self on the night before their first launch."),
    ("world", 500, "Describe, in about 500 words and through the eyes of a first-time "
                   "visitor, a market in a city where memories are the currency. Let the "
                   "rules of that economy show in what happens rather than explaining them."),
    ("villain", 400, "Write a monologue of about 400 words for a soft-spoken city planner "
                     "explaining why they let the old district flood. Make it persuasive "
                     "enough that the reader half agrees."),
    ("freeverse", 0, "Write a free-verse poem of 20 to 30 lines about the smell of a "
                     "grandparent's house. Use concrete sensory detail and avoid the words "
                     "\"love\", \"memory\" and \"nostalgia\"."),
    ("twist", 300, "Write a 300-word piece of flash fiction whose last sentence changes the "
                   "meaning of everything before it, without being a cheap trick."),
    ("romance", 600, "Write a scene of about 600 words in which two rival bakers have to share "
                     "one oven during a power cut. Build the tension through small actions, "
                     "not declarations."),
    ("scifi", 700, "Write a story of about 700 words told only as maintenance log entries "
                   "from a robot looking after an empty greenhouse on Mars."),
    ("fable", 350, "Write an original fable of about 350 words with animal characters, ending "
                   "in a moral that is not obvious from the start."),
    ("limericks", 0, "Write five limericks about working in a call centre, in proper limerick "
                     "metre with an AABBA rhyme."),
    ("toast", 350, "Write a wedding toast of about 350 words given by the bride's best friend, "
                   "who once dated the groom. Warm, funny, and never awkward."),
    ("eulogy", 450, "Write a eulogy of about 450 words for a grumpy neighbour the speaker grew "
                    "to love, with at least three of his particular habits in it."),
    ("styles", 360, "Tell the story of a cat knocking a glass off a table three times, about "
                    "120 words each: as a 1920s newspaper report, as the narration of a "
                    "nature documentary, and as a witness statement taken by a lawyer."),
    ("song", 0, "Write original lyrics for a folk song about a ferry that is being taken out "
                "of service: two verses, a chorus after each, and a bridge."),
    ("advert", 200, "Write a product description of about 200 words for an umbrella that only "
                    "opens when you are happy. Funny, but believable as an advert."),
    ("period", 600, "Write a scene of about 600 words in a London printing shop in the 1850s, "
                    "on the night a newspaper has to go to press, seen by a twelve-year-old "
                    "apprentice. Get the period detail right without lecturing."),
]
WRITING_CRITERIA = ("brief", "voice", "prose", "originality", "structure", "impact")
WRITING_WORDS = {
    "brief": "did everything the brief asked: form, length, every constraint",
    "voice": "a distinct, consistent voice; characters who sound like themselves",
    "prose": "precise, specific, readable sentences; no padding, no purple prose",
    "originality": "fresh choices; no cliches, stock phrases or the predictable version",
    "structure": "shape and pacing; an ending that is earned",
    "impact": "it lands: funny where meant to be, moving or unsettling where meant to be",
}
WRITING_JUDGE = """You are an experienced editor judging a piece of writing against the brief it was written to. Be critical: a competent but generic piece is a 5, and 9 or 10 is for work you would publish as it is. Do not reward length. Mark down cliches, stock phrases, telling instead of showing, tidy moralising endings, and anything the brief ruled out.

BRIEF:
{brief}

THE PIECE ({words} words):
{piece}

Score it 0 to 10 on each criterion:
{criteria}

Reply with one JSON object only:
{{"reasoning": "a few sentences on what works and what does not", {keys}}}"""


def writing_specs() -> list:
    return [{"id": k, "words": w, "brief": b} for k, w, b in WRITING]


def _word_count(t: str) -> int:
    return len(re.findall(r"[^\W_]+(?:['’-][^\W_]+)*", t or ""))


async def writing_score(svc, case: dict, got: dict) -> dict:
    ref = (case.get("reference") or {}).get("writing") or {}
    piece = str(got.get("content") or "").strip()
    words = _word_count(piece)
    if not piece:
        return {"score": 0.0, "tools": 0.0, "code": None, "answer": 0.0, "exact": None,
                "error": "", "code_detail": benchjudge.detail(why="nothing")}
    body = WRITING_JUDGE.format(
        brief=ref.get("brief") or "", words=words, piece=_cut(piece, 12000),
        criteria="\n".join(f"- {k}: {WRITING_WORDS[k]}" for k in WRITING_CRITERIA),
        keys=", ".join(f'"{k}": 0-10' for k in WRITING_CRITERIA))
    text, judge, why = await benchjudge.ask(
        svc, [{"role": "user", "content": body}], got.get("model") or "")
    if text is None:
        return benchjudge.unchecked(why, judge)
    sc = benchjudge.scores(text, list(WRITING_CRITERIA), 0.0, 10.0)
    if sc is None:
        return benchjudge.unchecked("the judge's scores could not be read", judge)
    score = round(10.0 * sum(sc.values()) / len(sc), 1)
    target = int(ref.get("words") or 0)
    det = benchjudge.detail(words=words, target=target or None, judge=judge,
                            **{k: f"{v:g}" for k, v in sc.items()})
    return {"score": score, "tools": 0.0, "code": None, "answer": round(score / 100.0, 4),
            "exact": None, "error": "", "code_detail": det, "judged": text}


def weakest(detail: dict, keys) -> str:
    """The lowest-scored criterion in a judged case's detail, for the card."""
    best = None
    for k in keys:
        try:
            v = float(detail.get(k))
        except (TypeError, ValueError):
            continue
        if best is None or v < best[1]:
            best = (k, v)
    return best[0] if best else ""
