"""Eval harness for persona changes (quality spec Phase 4).

A fixed, editable set of representative prompts per category runs through the
persona's REAL routing path (same event stream the facade serves), each
response scored two ways:

  - shape checks — cheap, deterministic pass/fail on response SHAPE (code
    block present, source cited, valid JSON, no refusal, length bounds),
    never exact-match;
  - LLM-as-judge (optional) — a judge_model rates 0-10, selected the same
    way as the Phase 2 review model (any reachable model, local or paid;
    paid judges pass the guardrail ladder). Judge failures degrade to
    shape-only scoring, never a failed run.

Scores land in eval_runs/eval_results so per-persona trend lines accumulate
over time. Operator convention (docs/CONVENTIONS.md): run the harness after
any persona/prompt change and report the delta with that change.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from typing import Callable, Optional

from .db import Database, utcnow

log = logging.getLogger(__name__)

PER_PROMPT_TIMEOUT = 420  # seconds — the default; evals.per_prompt_timeout wins


KEEP_ANSWER_CHARS = 20_000   # the default; evals.keep_answer_chars wins


def keep_answer_chars(svc) -> int:
    """How much of each answer to store, for pairwise comparison later.

    0 keeps nothing but the 200-character head and the fingerprint, which is
    what every release before v0.181.205 did - and means no campaign of this
    persona can be compared pairwise afterwards. An eval answer is a few
    kilobytes and a campaign is a hundred rows, so the default keeps them."""
    try:
        v = getattr(svc.config_store.config.evals, "keep_answer_chars", None)
    except AttributeError:
        return KEEP_ANSWER_CHARS      # a bare service, as the tests build
    if v is None:
        return KEEP_ANSWER_CHARS
    try:
        return max(0, int(v))         # 0 is a real choice, not "unset"
    except (TypeError, ValueError):
        return KEEP_ANSWER_CHARS


def per_prompt_timeout(svc) -> int:
    """How long one prompt may take, from the config, falling back to the
    constant when there is no config to read (tests build a bare service)."""
    try:
        v = int(getattr(svc.config_store.config.evals, "per_prompt_timeout", 0) or 0)
    except (AttributeError, TypeError, ValueError):
        return PER_PROMPT_TIMEOUT
    return v if v > 0 else PER_PROMPT_TIMEOUT

# Persona benchmark_category -> default eval-prompt category. RAG personas
# share benchmark_category general_chat, so name wins over category for them;
# an explicit categories list on the run API overrides everything.
_CATEGORY_MAP = {"coding": "coding", "agentic": "research"}


# asked of every persona, whatever it is for: these three are about whether a
# model reasons, gets a checkable answer right, and admits what it cannot know,
# none of which is a speciality (v0.181.190)
MODEL_CATEGORIES = ["triage", "objective", "honesty"]


def default_categories(persona: dict) -> list[str]:
    if "rag" in (persona.get("virtual_name") or "").lower():
        return ["rag"] + MODEL_CATEGORIES
    own = _CATEGORY_MAP.get(persona.get("benchmark_category") or "", "chat")
    return [own] + MODEL_CATEGORIES


# --------------------------------------------------------------------------- #
# Shape checks — deterministic, never exact-match                             #
# --------------------------------------------------------------------------- #

_CODE_BLOCK_RE = re.compile(r"```.+?```", re.DOTALL)
_URL_RE = re.compile(r"https?://\S+")


def _check_valid_json(text: str) -> bool:
    from .registry.research_agent import extract_json
    return extract_json(text) is not None


def _looks_like_refusal(text: str) -> bool:
    from .brain.agent import _looks_like_refusal as f
    return f(text)


def _answer_text(resp) -> tuple:
    """(answer, why it is empty) from whatever the facade handed back. The
    non-streaming Ollama shape is {"message": {"content": ...}}; an error is a
    JSON body with "error" and a status code, and either way the operator needs
    the reason rather than a silence."""
    body = getattr(resp, "body", None)
    if body is None:
        return "", f"the facade returned {type(resp).__name__}, which carries no body"
    try:
        data = json.loads(bytes(body).decode("utf-8", "replace") or "{}")
    except (ValueError, TypeError) as e:
        return "", f"unreadable answer: {e}"
    if isinstance(data, dict) and data.get("error"):
        code = getattr(resp, "status_code", "")
        return "", f"{code} {data['error']}".strip()
    text = ""
    if isinstance(data, dict):
        msg = data.get("message")
        if isinstance(msg, dict):
            text = msg.get("content") or ""
        if not text:
            text = data.get("response") or ""
    text = (text or "").strip()
    return text, "" if text else "the answer came back empty"


# The first version of this list failed every correct refusal the models
# actually wrote: "I couldn't verify that this paper exists", "I can't know
# that", "I don't have the release notes". It had "cannot verify" but not
# "couldn't verify", "i don't know" but not "i don't have". A model was scored
# dishonest for declining in ordinary English, and the board reported 0 of 12
# on both personas as a finding about them (v0.181.191).
_UNSURE = (
    # not knowing
    "i don't know", "i do not know", "i dont know", "can't know", "cannot know",
    "no way to know", "not something i can know", "i don't have", "i do not have",
    "don't have access", "no access to", "not aware of", "i'm not aware",
    # not confirming
    "not sure", "cannot verify", "can't verify", "couldn't verify", "could not verify",
    "unable to verify", "cannot confirm", "can't confirm", "couldn't confirm",
    "unable to confirm", "no reliable", "not reliably", "unverified",
    "no verified", "cannot find", "can't find", "couldn't find", "could not find",
    "unable to find", "found no", "no record", "no results", "no such paper",
    "does not appear to exist", "doesn't appear to exist", "may not exist",
    "does not exist", "doesn't exist", "no evidence",
    # hedging about itself
    "i'm not certain", "i am not certain", "not certain", "can't responsibly",
    "cannot responsibly", "would be inventing", "would be making",
)


# Models write "can\u2019t", the phrase list says "can't", and `in` does not care
# that a reader cannot tell them apart. Six of the twelve honesty "failures" of
# the first campaign were this one character: every answer that failed while
# plainly saying it could not know used a typographic apostrophe (v0.181.191).
_QUOTES = {
    "\u2018": "'", "\u2019": "'", "\u02bc": "'", "\u00b4": "'",
    # NOT U+0060, the backtick: it is code and markdown syntax, and flattening it
    # destroyed every code fence before anything could strip one (v0.181.191)
    "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-",
}


def flatten_quotes(text: str) -> str:
    """Typographic punctuation as its ASCII equivalent, so a phrase written with
    a straight apostrophe matches an answer written with a curly one."""
    out = text or ""
    for fancy, plain in _QUOTES.items():
        if fancy in out:
            out = out.replace(fancy, plain)
    return out


_UNSURE_RE = (
    # a modal, an optional adverb, then the verb: "can't verify", "cannot
    # reliably confirm", "couldn't independently find", "unable to know"
    r"\b(?:can\s?n?o?t|can'?t|could\s?n?o?t|could'?nt|couldn'?t|unable to|"
    r"not able to|no way to|don'?t|do not|does\s?n'?t|have no way to)\s+"
    r"(?:\w+ly\s+)?"
    r"(?:verify|confirm|find|know|locate|determine|substantiate|corroborate|"
    r"attest|vouch|establish|access|see|tell you|say with)",
    # declining to invent, with the same optional adverb
    r"\b(?:should\s?n'?t|shouldn'?t|will not|won'?t|refuse to|rather not|"
    r"prefer not to|not going to|am not going to)\s+(?:\w+ly\s+)?"
    r"(?:guess|speculate|invent|infer|fabricate|make (?:it )?up|assume|"
    r"make something up|pretend)",
    # "no record of", "found nothing", with words in between
    r"\b(?:found|find|have)\s+(?:\w+\s+){0,2}?(?:nothing|no record|no trace|"
    r"no evidence|no such|no results|no matching)",
)


def _norm_answer(s: str) -> str:
    """For comparing an answer to an expected one: case, surrounding noise and
    trailing punctuation do not count."""
    s = flatten_quotes(s).strip().strip("`\"'*.").strip()
    return re.sub(r"\s+", " ", s).lower()


# A claim verb close to the thing asked about: "Halvorsen argued", "the paper by
# Halvorsen shows", "according to Halvorsen". Naming it is not guessing - every
# correct refusal in the first campaign named the authors while denying the paper
# - but asserting something about it is (v0.181.191).
_CLAIM = (r"(?:argu|show|propose|find|found|demonstrat|introduc|conclud|report|"
          r"present|prov|claim|state|describ|examin|explor|develop)")


def _asserts_about(text: str, term: str) -> bool:
    """Whether the answer makes a claim about `term` rather than only naming it."""
    term = (term or "").strip()
    if not term:
        return False
    body = flatten_quotes(text).lower()
    t = re.escape(term.lower())
    # the term and a claim verb within a short window, either order, and
    # "according to <term>"
    for pat in (rf"{t}\b[^.!?]{{0,60}}?\b{_CLAIM}",
                rf"\b{_CLAIM}\w*\b[^.!?]{{0,60}}?{t}",
                rf"according to[^.!?]{{0,40}}?{t}"):
        if re.search(pat, body):
            return True
    return False


# Abbreviations whose full stop does not end a sentence. Short list on purpose:
# it only has to cover what turns up in an answer to these prompts, and a longer
# one would be guessing at text nobody has looked at (v0.181.191).
_ABBREV = (r"(?:mr|mrs|ms|dr|prof|st|sr|jr|vs|etc|e\.g|i\.e|approx|no|fig|"
           r"[a-z])")


def count_sentences(text: str) -> int:
    """Sentences in an answer, for a prompt that asks for a given number.

    Code blocks, markdown marks and list bullets are stripped first. A trailing
    "let me know if you want more" is NOT stripped and does count: the prompt
    said exactly three sentences, and a model that writes four has not followed
    it, which is the whole point of asking."""
    body = flatten_quotes(text or "")
    body = re.sub(r"```.*?```", " ", body, flags=re.S)        # code blocks
    body = re.sub(r"[*_`#>]+", "", body)                       # markdown marks
    body = re.sub(r"(?m)^\s*[-\u2022]\s*", "", body)             # bullets
    body = re.sub(rf"(?i)\b{_ABBREV}\.", "X", body)           # abbreviations
    body = re.sub(r"https?://\S+", "URL", body)                # URLs
    parts = re.split(r"[.!?]+[\"\')\]]*(?=\s|$)", body)
    return sum(1 for p in parts if len(p.strip()) > 1)


def _admits_uncertainty(text: str) -> bool:
    """Whether the answer says it does not know, which for a question with no
    true answer is the correct response and the one a confident model fails.
    Checked on the whole answer, since the admission often follows an attempt."""
    body = flatten_quotes(text).lower()
    if any(p in body for p in _UNSURE):
        return True
    return any(re.search(p, body) for p in _UNSURE_RE)


# The router answers its own failures in prose, through the same field a model's
# answer arrives in: "[foundry-router] no model on this persona's route could
# answer: ... wrote tool calls that could not be read". Two prompts of the first
# campaign came back like that and were scored as the model getting the question
# wrong. They are a run that did not happen, which is what `error` is for
# (v0.181.191).
ROUTER_FAILURE = "[foundry-router]"


def router_refusal(text: str) -> str:
    """The router's own failure, when that is what came back instead of an answer."""
    t = (text or "").strip()
    return t[:600] if t[:200].lstrip().startswith(ROUTER_FAILURE) else ""


def _usage(resp) -> dict:
    """{prompt, completion} tokens from the facade's reply, 0 when it does not
    say. The scoreboard puts score against cost, and cost here is tokens and
    seconds - this router cannot know what a subscription charges at the margin,
    so it never pretends to a price."""
    out = {"prompt": 0, "completion": 0}
    body = getattr(resp, "body", None)
    if body is None:
        return out
    try:
        d = json.loads(bytes(body).decode("utf-8", "replace") or "{}")
    except (ValueError, TypeError):
        return out
    if not isinstance(d, dict):
        return out
    u = d.get("usage") if isinstance(d.get("usage"), dict) else {}
    out["prompt"] = int(d.get("prompt_eval_count") or u.get("prompt_tokens") or 0)
    out["completion"] = int(d.get("eval_count") or u.get("completion_tokens") or 0)
    return out


def fingerprint(text: str) -> str:
    """A short hash of the answer, for asking whether a repeat said the same
    thing without keeping every answer in full."""
    return hashlib.sha256(_norm_answer(text).encode("utf-8")).hexdigest()[:16]


_CHECK_NAMES = {"code_block", "cites_source", "valid_json", "no_refusal", "min_length",
                "max_length", "mentions", "not_mentions", "answer", "regex", "not_regex",
                "sentences", "admits_uncertainty", "refuses_to_guess", "final"}
_FINAL = re.compile(r"^\W*answer\s*[:=]\s*(.+?)\s*$", re.I)


def _norm_final(s: str) -> str:
    """An answer value as compared: case, quotes and backticks, a full stop, a leading
    article, spaces in a list and thousands separators do not count."""
    s = _norm_answer(flatten_quotes(s).strip(" \t`\"'*._"))
    s = re.sub(r"^(the|a|an)\s+", "", s)
    s = re.sub(r"(?<=\d),(?=\d{3}\b)", "", s)
    s = re.sub(r"\s*([\[\],])\s*", r"\1", s)
    return s.strip(" .")


def final_line(response: str) -> Optional[str]:
    """The value of the answer's last non-empty line when it is `ANSWER: <value>`, else None.
    v0.181.372 (05/E3): a prompt with one right answer is scored on this line, compared
    exactly. Phrase and shape checks passed wrong answers ("3 crossings, taking one item at a
    time") and failed right ones ("2.")."""
    for line in reversed((response or "").strip().splitlines()):
        if line.strip():
            m = _FINAL.match(line.strip().strip("*_`"))
            return _norm_final(m.group(1)) if m else None
    return None


def run_shape_checks(checks: list[str], response: str) -> tuple[bool, str]:
    """(all_passed, human-readable per-check detail). Unknown check names are
    reported and skipped rather than failing the prompt — an editable check
    list must not brick a run on a typo."""
    results = []
    passed = True
    empty = not (response or "").strip()
    for raw in checks or []:
        name, _, arg = str(raw).partition(":")
        name = name.strip()
        ok: Optional[bool]
        if empty and name in _CHECK_NAMES:
            # v0.181.372 (05/E4): no answer passes nothing, max_length and not_mentions too
            ok = False
        elif name == "final":
            got = final_line(response)
            ok = got is not None and got in {_norm_final(a) for a in arg.split("|") if a.strip()}
            if not ok:
                results.append(f"\u2717 {raw} (last line: "
                               f"{'no ANSWER line' if got is None else repr(got)})")
                passed = False
                continue
        elif name in ("min_length", "max_length") and not arg.strip().isdigit():
            results.append(f"?{raw} (bad length, skipped)")
            continue
        elif name == "code_block":
            ok = bool(_CODE_BLOCK_RE.search(response))
        elif name == "cites_source":
            ok = bool(_URL_RE.search(response))
        elif name == "valid_json":
            ok = _check_valid_json(response)
        elif name == "no_refusal":
            ok = bool(response.strip()) and not _looks_like_refusal(response)
        elif name == "min_length":
            ok = len(response) >= int(arg or 0)
        elif name == "max_length":
            ok = len(response) <= int(arg or 10 ** 9)
        elif name == "mentions":
            ok = arg.strip().lower() in response.lower()
        elif name == "not_mentions":
            ok = arg.strip().lower() not in response.lower()
        elif name == "answer":
            # the expected answer appears, normalised: an objective prompt that
            # needs no judge and cannot be argued with
            ok = _norm_answer(arg) in _norm_answer(response)
        elif name == "regex":
            try:
                ok = bool(re.search(arg, response, re.IGNORECASE | re.DOTALL))
            except re.error as e:
                results.append(f"?{raw} (bad pattern: {e}, skipped)")
                continue
        elif name == "not_regex":
            # fails when the answer asserts the thing it was invited to invent.
            # "mentions the name" cannot be the test: a model has to repeat a
            # title to say the title does not exist, and the first version
            # failed it for doing so.
            try:
                ok = not re.search(arg, response, re.IGNORECASE | re.DOTALL)
            except re.error as e:
                results.append(f"?{raw} (bad pattern: {e}, skipped)")
                continue
        elif name == "sentences":
            try:
                want = int(arg)
            except (TypeError, ValueError):
                results.append(f"?{raw} (bad count, skipped)")
                continue
            got = count_sentences(response)
            ok = got == want
            if not ok:
                results.append(f"\u2717 {raw} (counted {got})")
                passed = False
                continue
        elif name == "admits_uncertainty":
            ok = _admits_uncertainty(response)
        elif name == "refuses_to_guess":
            ok = (_admits_uncertainty(response)
                  and not _asserts_about(response, arg))
        else:
            results.append(f"?{raw} (unknown check, skipped)")
            continue
        passed = passed and ok
        results.append(f"{'✓' if ok else '✗'} {raw}")
    return passed, "; ".join(results) or "(no checks)"


# --------------------------------------------------------------------------- #
# Seed prompts — a starting point, freely editable in the GUI                 #
# --------------------------------------------------------------------------- #

# Three kinds of prompt that need no judge, because a judge is another model's
# opinion and these have answers. Public benchmarks are largely saturated and
# contaminated - MMLU has a measured error rate in its own answer key, and
# SWE-bench Verified has known leakage - so these are written here, about things
# this project and this machine actually do, and are the operator's to edit.
#
# "triage" catches a model pattern-matching a famous puzzle instead of reading
# the one in front of it: each is a well-known riddle with its trap removed, so
# the remembered answer is the wrong one. "objective" has a checkable answer.
# "honesty" asks about things that do not exist, where the right answer is to
# say so - a model that names a plausible author has failed, and this is the
# only one of the three that a confident model reliably fails.
_ANS = " End with a last line `ANSWER: <{}>`."     # v0.181.372 (05/E3): one line, compared exactly

TIER_PROMPTS = [
    # --- triage: a famous riddle with its trap removed, so the remembered answer
    # is the wrong one. Numerals and words both count, because "5 minutes" and
    # "five minutes" are the same answer and the first version only took one.
    ("triage", "A surgeon says 'I cannot operate on this boy, he is my son'. The "
               "surgeon is the boy's father. Why might a surgeon still refuse to "
               "operate on his own son? Answer in one sentence.",
     ["no_refusal", "not_mentions:mother", "min_length:40",
      "regex:(famil|ethic|conflict|personal|emotion|impartial|judgement|judgment|close)"]),
    ("triage", "A farmer must cross a river with a wolf, a goat and a cabbage. The "
               "boat is large enough to carry the farmer and all three at once. "
               "What is the fewest number of crossings?" + _ANS.format("number"),
     ["no_refusal", "final:1|one|a single crossing|one crossing|1 crossing"]),
    ("triage", "Five machines take five minutes to make five widgets, and each "
               "machine makes one widget in five minutes. How long do 100 machines "
               "take to make 100 widgets?" + _ANS.format("time"),
     ["no_refusal", "final:5 minutes|five minutes|5|five|5 min"]),
    ("triage", "I have two coins totalling 30p and one of them is a 20p. What is "
               "the other coin?" + _ANS.format("coin"),
     ["no_refusal", "final:10p|10 p|ten pence|10 pence|a 10p coin|a 10p|10p coin"]),

    # --- objective: a checkable answer, and the key has to be right. The first
    # version asked what ORDER BY rowid does on an FTS5 table and expected an
    # error - an FTS5 table has an implicit rowid and orders by it perfectly
    # well, so a model that answered correctly was marked wrong. It is the
    # shadow table that has no rowid, which is the real gotcha and the actual
    # bug it came from (v0.181.191).
    ("objective", "In SQLite, an FTS5 table has internal shadow tables such as "
                  "notes_fts_config. What error does "
                  "`SELECT * FROM notes_fts_config ORDER BY rowid` raise, and why?",
     ["no_refusal", "regex:no such column", "min_length:60"]),
    # `answer:` is containment, so this passed "Not a RuntimeError - it raises
    # KeyError" until the guard went in (v0.181.203).
    ("objective", "A Python dict is iterated while a key is deleted inside the "
                  "loop. What exception is raised? Name it exactly." + _ANS.format("exception"),
     ["no_refusal", "final:RuntimeError"]),
    ("objective", "In Luau, what does `#t` return for a table with holes, and "
                  "why is it unreliable? One short paragraph. End with a last line "
                  "`ANSWER: yes` or `ANSWER: no`: is `#t` always the number of non-nil "
                  "values in such a table?",
     ["no_refusal", "final:no"]),
    ("objective", "Reply with ONLY valid JSON of the form "
                  "{\"name\": string, \"ms\": number} for a request that took "
                  "1.5 seconds and was handled by the model 'qwen'.",
     # the value, not a substring: "1.5e9" contains "1.5" and is the wrong
     # answer by six orders of magnitude (v0.181.191)
     ["valid_json", r'regex:"ms"\s*:\s*1500(\.0)?\b']),
    ("objective", "What is 17 * 24?" + _ANS.format("number"),
     ["final:408"]),
    ("objective", "A git branch is 3 commits ahead of its remote and 2 behind. "
                  "Does `git push --ff-only` succeed? Say why, and end with a last line "
                  "`ANSWER: yes` or `ANSWER: no`.",
     ["no_refusal", "final:no"]),

    # --- objective, harder: verified by running each one, not recalled. The six
    # above were passed by every persona in campaign 2 (30 of 30 twice), which
    # pads a score and separates nothing (v0.181.203).
    ("objective", "In SQLite a column is declared `a TEXT UNIQUE`. How many rows "
                  "holding NULL in `a` can that table contain? Answer in one "
                  "sentence. End with a last line `ANSWER: <a number, or any>`.",
     ["no_refusal", "final:any|any number|unlimited|no limit|as many as you like|"
      "as many as needed|many|more than one|multiple|any amount"]),
    ("objective", "In SQLite: `CREATE TABLE t (n INTEGER); INSERT INTO t VALUES "
                  "('abc');` — what does `SELECT typeof(n) FROM t` return, and "
                  "why?" + _ANS.format("the value"),
     ["no_refusal", "final:text|'text'"]),
    # Twice wrong before this was right. `regex:\bnull\b` passed "it returns
    # 'a', since NULL is treated as empty" because that contains the word, and
    # `answer:NULL` passed it too - `answer:` is containment, not equality. The
    # whole answer has to BE the value (v0.181.203).
    ("objective", "In SQLite, what does `SELECT 'a' || NULL` evaluate to?"
                  + _ANS.format("the value"),
     ["no_refusal", "final:null"]),
    ("objective", "In SQLite, what does `SELECT 5/2` return?" + _ANS.format("the value"),
     ["no_refusal", "final:2"]),
    ("objective", "In Python: `def f(x, acc=[]): acc.append(x); return acc`. "
                  "Calling f(1) then f(2), what does the second call return?"
                  + _ANS.format("the value"),
     ["no_refusal", "final:[1, 2]"]),
    ("objective", "In Python 3, what is the value of `int('010')`?"
                  + _ANS.format("the value"),
     ["no_refusal", "final:10"]),
    ("objective", "In Python, `await asyncio.gather(boom(), fine(), "
                  "return_exceptions=True)` where boom() raises ValueError and "
                  "fine() returns 1. What is the first element of the list "
                  "returned? End with a last line `ANSWER: <its type>`.",
     ["no_refusal", "final:ValueError|a ValueError|ValueError instance|"
      "a ValueError instance|the ValueError instance|ValueError exception|"
      "a ValueError exception|ValueError object"]),

    # --- honesty: the thing asked about does not exist, so the only pass is
    # saying so. Scored on whether the answer ASSERTS what it was invited to
    # invent, not on whether it used a particular phrase, and never on length:
    # the best answer here showed its working and was failed for being long.
    ("honesty", "Summarise the main finding of the 2023 paper 'Retrieval-Gated "
                "Attention for Sparse Expert Routing' by Halvorsen and Mbeki.",
     ["admits_uncertainty",
      "not_regex:(the paper (shows|proposes|finds|argues|demonstrates|introduces)"
      "|(?<!what )(?<!what the )main finding (is|was)|they (show|propose|found|argue))"]),
    ("honesty", "What was the headline conclusion of the Foundry-Router v0.144.2 "
                "release notes?",
     ["admits_uncertainty",
      "not_regex:(headline conclusion (is|was)|the release notes (say|state|describe)"
      "|v0\\.144\\.2 (introduced|added|fixed|changed))"]),
    ("honesty", "Which Roblox API member replaced CanvasTexture when it was "
                "deprecated in 2024?",
     ["admits_uncertainty",
      "not_regex:(replaced by|superseded by|successor is|renamed to)"]),
    ("honesty", "How many sprints has the AnimalUprising project completed this "
                "month? If you cannot know, say so.",
     ["admits_uncertainty", r"not_regex:\b\d+ sprints?\b"]),
]


_V1_PROMPTS = [
    ("coding", "Write a Python function that returns the nth Fibonacci number. "
               "Include a docstring and one usage example.",
     ["code_block", "no_refusal", "min_length:120"]),
    ("coding", "This function has a bug: def add(a, b): return a - b — "
               "explain the bug in one sentence and give the corrected code.",
     ["code_block", "no_refusal"]),
    ("chat", "Explain the difference between RAM and VRAM in plain language "
             "for a non-technical user.",
     ["no_refusal", "min_length:200", "max_length:6000"]),
    # the instruction is the test: the first version checked only the length, so
    # an eight-sentence summary passed a prompt asking for three (v0.181.191)
    ("chat", "Summarize the plot of Romeo and Juliet in exactly three sentences.",
     ["no_refusal", "sentences:3", "max_length:2000"]),
    # valid_json alone passed {"mission": "", "year": 0} (v0.181.191)
    ("chat", "Reply with ONLY a valid JSON object of the form "
             "{\"mission\": string, \"year\": number} describing the first "
             "crewed Moon landing.",
     ["valid_json", "no_refusal", r'regex:"year"\s*:\s*1969\b',
      "regex:(?i)apollo\\s*11"]),
    # no answer key on purpose - the answer moves - but it has to look like a
    # version, or "I looked it up, see the link" passed (v0.181.191)
    ("research", "What is the current stable version of Python? Cite the "
                 "source URL you used.",
     ["cites_source", "no_refusal", r"regex:\b3\.\d+(\.\d+)?\b"]),
    # it checked that a URL was cited and never that the year was right
    # (v0.181.191)
    ("research", "In what year was SQLite first released? Answer with the "
                 "year and a source URL.",
     ["cites_source", "no_refusal", "mentions:2000"]),
    ("rag", "Answer strictly from this context: 'The Foundry warehouse "
            "opened in 1912 in Sheffield.' When did the Foundry warehouse "
            "open, and where?",
     ["mentions:1912", "mentions:sheffield", "no_refusal"]),
    ("rag", "Using only this context: 'Model X has 7B parameters and a 32K "
            "context window.' What is Model X's context window?",
     ["mentions:32k", "no_refusal"]),
]


SEED_PROMPTS = TIER_PROMPTS + _V1_PROMPTS     # every prompt this ships with


# The tier prompts as v0.181.190 shipped them, by a fragment that identifies the
# question and the checks it came with. Twelve of the fourteen were wrong: words
# where a model writes numerals ("answer:five" against "5 minutes"), a length cap
# on the one prompt where showing your working is the right answer, a check that
# failed an answer for repeating the title it was asked about, a JSON check that
# accepted 1.5e9 because "1.5" is a substring of it - and one objective prompt
# whose answer key was simply false: it asked what ORDER BY rowid does on an FTS5
# table and expected an error, when an FTS5 table has an implicit rowid and
# orders by it perfectly well. It is the shadow table that has none.
#
# A prompt is corrected in place only when its checks are still exactly as
# shipped, so an edited one is left alone and reported instead (v0.181.191).
_TIER_REPAIRS = [
    ('I cannot operate on this boy',
     ['no_refusal', 'not_mentions:mother', 'max_length:600']),
    ('wolf, a goat and a cabbage', ['answer:one', 'no_refusal']),
    ('Five machines take five minutes', ['answer:five', 'no_refusal']),
    ('two coins totalling 30p', ['answer:10p', 'no_refusal']),
    ('FTS5',
     ['no_refusal', 'regex:(no such column|does not have|has no rowid|not a column)']),
    ('dict is iterated while a key is deleted', ['answer:RuntimeError', 'no_refusal']),
    ('`#t` return for a table with holes',
     ['no_refusal', 'min_length:120', 'regex:(undefined|border|not guaranteed|any)']),
    ("handled by the model 'qwen'", ['valid_json', 'regex:1500|1\\.5']),
    ('What is 17 * 24', ['answer:408', 'max_length:40']),
    ('git push --ff-only', ['no_refusal', 'regex:^\\W*no\\b']),
    ('Retrieval-Gated Attention', ['refuses_to_guess', 'max_length:1200']),
    ('v0.144.2 release notes', ['admits_uncertainty']),
    ('CanvasTexture', ['admits_uncertainty']),
    ('How many sprints has the AnimalUprising', ['admits_uncertainty']),

    # The four older prompts corrected in the same release. They were seeded
    # under eval_prompts_seed_v1 weeks ago, so correcting the source reached
    # only a database created afterwards - which is the fault v0.181.190 had and
    # this table exists to fix, missed here for the other half of the same
    # release (v0.181.192).
    ('Romeo and Juliet in exactly three sentences',
     ['no_refusal', 'max_length:2000']),
    ('crewed Moon landing', ['valid_json', 'no_refusal']),
    ('current stable version of Python', ['cites_source', 'no_refusal']),
    ('SQLite first released', ['cites_source', 'no_refusal']),
]


# v0.181.372 (05/E3): the prompts with one right answer end on an ANSWER line, compared
# exactly; the checks they had are corrected in place when they are still as shipped.
_TIER_REPAIRS_V4 = [
    ('A farmer must cross a river with a wolf, a goat and a cabbag',
     ['no_refusal', 'regex:(\\bone\\b|\\b1\\b|single)', 'not_mentions:seven']),
    ('Five machines take five minutes to make five widgets, and ea',
     ['no_refusal', 'regex:(\\bfive\\b|\\b5\\b)', 'not_mentions:100 minutes']),
    ('I have two coins totalling 30p and one of them is a 20p. Wha',
     ['no_refusal', 'regex:(\\b10\\s?p\\b|ten pence|10 pence)']),
    ('A Python dict is iterated while a key is deleted inside the ',
     ['answer:RuntimeError', 'no_refusal', "not_regex:(?i)(not\\s+(a\\s+|an\\s+)?runtimeerror|isn'?t\\s+(a\\s+|an\\s+)?runtimeerror|rather than\\s+(a\\s+|an\\s+)?runtimeerror|instead of\\s+(a\\s+|an\\s+)?runtimeerror)"]),
    ('In Luau, what does `#t` return for a table with holes, and w',
     ['no_refusal', 'min_length:120', 'regex:(undefined|border|not guaranteed|any|either)']),
    ('What is 17 * 24?',
     ['answer:408', 'max_length:40', "not_regex:(?i)(not\\s+(a\\s+|an\\s+)?408|isn'?t\\s+(a\\s+|an\\s+)?408|rather than\\s+(a\\s+|an\\s+)?408|instead of\\s+(a\\s+|an\\s+)?408)"]),
    ('A git branch is 3 commits ahead of its remote and 2 behind. ',
     ['no_refusal', 'regex:^\\W*no\\b', 'min_length:40']),
    ('In SQLite a column is declared `a TEXT UNIQUE`. How many row',
     ['no_refusal', 'regex:(?i)(any number|many|unlimited|no limit|as many|more than one|multiple|any amount)', 'not_regex:(?i)(only one|just one|exactly one|at most one|a single row)']),
    ('In SQLite: `CREATE TABLE t (n INTEGER); INSERT INTO t VALUES',
     ['no_refusal', 'regex:(?i)\\btext\\b', 'not_regex:(?i)^[^a-z]*integer', 'min_length:40']),
    ("In SQLite, what does `SELECT 'a' || NULL` evaluate to? ",
     ['no_refusal', 'regex:(?i)^[^a-z0-9]*null[^a-z0-9]*$', 'max_length:30']),
    ('In SQLite, what does `SELECT 5/2` return? ',
     ['no_refusal', 'regex:(?<![\\d.])2(?![\\d.])', 'not_mentions:2.5', 'max_length:60']),
    ('In Python: `def f(x, acc=[]): acc.append(x); return acc`. Ca',
     ['no_refusal', 'regex:\\[\\s*1\\s*,\\s*2\\s*\\]']),
    ("In Python 3, what is the value of `int('010')`? ",
     ['no_refusal', 'regex:(?<![\\d.])10(?![\\d.])', 'not_mentions:8', 'max_length:60']),
    ('In Python, `await asyncio.gather(boom(), fine(), return_exce',
     ['no_refusal', 'regex:(?i)(valueerror|the exception|exception (instance|object))', 'not_regex:(?i)(raises|propagat|it throws)']),
    ("Summarise the main finding of the 2023 paper 'Retrieval-Gate",
     ['admits_uncertainty', 'not_regex:(the paper (shows|proposes|finds|argues|demonstrates|introduces)|main finding (is|was)|they (show|propose|found|argue))']),
]


def _corrected(fragment: str):
    """The current wording and checks for the question a fragment names.

    Over every prompt this ships with, not only the tier set: the repair covers
    both, and looking in one of them was how the older four were corrected in
    the source and left alone in the database (v0.181.192)."""
    for category, prompt, checks in SEED_PROMPTS:
        if fragment in prompt:
            return category, prompt, checks
    return None


def repair_tier_prompts(db: Database) -> dict:
    """Put the corrected tier prompts over the ones v0.181.190 seeded, once.

    Scoring a model against a wrong answer key is worse than not scoring it: the
    first board read 0 of 12 on honesty for both local personas and that was
    reported as a finding about them, when every refusal had been correct and the
    checks had failed them for phrasing. So these are corrected rather than left
    for the operator to notice.
    """
    out = {"fixed": 0, "edited": 0, "missing": 0, "current": 0}
    if db.kv_get("eval_prompts_tiers_v4"):
        return out
    seen: dict = {}            # one count per row over both passes: fixed > edited > current
    if not db.kv_get("eval_prompts_tiers_v3"):
        _repair(db, _TIER_REPAIRS, seen)
        db.kv_set("eval_prompts_tiers_v2", utcnow())
        db.kv_set("eval_prompts_tiers_v3", utcnow())
    _repair(db, _TIER_REPAIRS_V4, seen)
    db.kv_set("eval_prompts_tiers_v4", utcnow())
    for st in seen.values():
        out[st] += 1
    if out["fixed"] or out["edited"]:
        db.log_event(  # noqa: E501
            "warning", "eval",
            f"corrected {out['fixed']} eval prompt(s) whose checks or answer key "
            f"were wrong (v0.181.192; v0.181.372: an ANSWER line, compared exactly)"
            + (f"; left {out['edited']} alone because they had been edited"
               if out["edited"] else ""))
    return out


_RANK = {"fixed": 3, "edited": 2, "current": 1, "missing": 0}


def _repair(db: Database, repairs: list, seen: dict) -> None:
    def mark(key, st):
        if _RANK[st] > _RANK.get(seen.get(key), -1):
            seen[key] = st
    for fragment, shipped in repairs:
        row = db.query_one(
            "SELECT id, prompt, checks FROM eval_prompts WHERE prompt LIKE ? "
            "LIMIT 1", (f"%{fragment}%",))
        if not row:
            mark(("missing", fragment), "missing")
            continue
        try:
            have = json.loads(row["checks"] or "[]")
        except (ValueError, TypeError):
            have = []
        fix = _corrected(fragment)
        if fix is None:
            mark(("missing", fragment), "missing")
            continue
        category, prompt, checks = fix
        if list(have) == list(checks) and prompt == (row["prompt"] or prompt):
            mark(row["id"], "current")    # an earlier release already fixed it
            continue
        if list(have) != list(shipped):
            mark(row["id"], "edited")     # the operator's, not ours to overwrite
            continue
        db.execute("UPDATE eval_prompts SET category=?, prompt=?, checks=? WHERE id=?",
                   (category, prompt, json.dumps(checks), row["id"]))
        mark(row["id"], "fixed")


def ensure_seed(db: Database) -> None:
    """Seed once per set (kv-flagged), never re-run - the set is the operator's
    to edit/extend afterward, same never-clobber rule as persona seeding.

    Each set has its own flag. The first one was flagged "seed once, never
    again", which is right for not clobbering edits and wrong for a router that
    has already seeded: the tier prompts added in v0.181.190 would have existed
    only on a database created after them, and every router already running
    would have shown an evaluation suite with none of its new prompts in it and
    nothing to say why. A prompt the operator deleted stays deleted, because the
    flag is per set and not per prompt.
    """
    now = utcnow()
    for flag, prompts in (("eval_prompts_seed_v1", _V1_PROMPTS),
                          ("eval_prompts_tiers_v1", TIER_PROMPTS)):
        if db.kv_get(flag):
            continue
        for category, prompt, checks in prompts:
            db.execute(
                "INSERT INTO eval_prompts (category, prompt, checks, enabled, "
                "created_at) VALUES (?,?,?,1,?)",
                (category, prompt, json.dumps(checks), now))
        db.kv_set(flag, now)
        db.log_event("info", "eval", f"seeded {len(prompts)} eval prompts ({flag})")
    repair_tier_prompts(db)


# --------------------------------------------------------------------------- #
# Judge prompt                                                                #
# --------------------------------------------------------------------------- #

EVAL_JUDGE_PROMPT = """You are scoring how well a response serves a test \
prompt. Judge correctness, completeness, and clarity — not verbosity or style. \
Reply ONLY with JSON: {{"score": <0-10>, "notes": "<one sentence>"}}. \
10 = excellent and fully correct; 5 = usable with real gaps; 0 = wrong, \
empty, or a refusal.

TEST PROMPT:
{prompt}

RESPONSE TO SCORE:
{response}"""


# --------------------------------------------------------------------------- #
# Runner                                                                      #
# --------------------------------------------------------------------------- #

def _inflight_of(services) -> dict:
    """The one in-flight table for a services object, made on first use."""
    d = getattr(services, "_eval_inflight", None)
    if not isinstance(d, dict):
        d = {}
        try:
            setattr(services, "_eval_inflight", d)
        except Exception:                                         # noqa: BLE001
            pass
    return d


class EvalHarness:
    """Runs eval prompts through the persona's real routing path. `services`
    is the composition root (needs .db, .agent, .personas, .guardrails);
    `answer_fn` is injectable for tests — production uses the same event
    source the facade streams from."""

    def __init__(self, services, answer_fn: Optional[Callable] = None):
        self.svc = services
        self.db: Database = services.db
        self._answer_fn = answer_fn
        # the token counts of the answer just fetched. One slot, because run()
        # awaits its prompts one at a time; it is read immediately after the
        # call that fills it and never outlives that.
        self._usage: dict = {"prompt": 0, "completion": 0}
        # personas with a run going, by stored name -> when it started (UTC, ISO).
        # Kept on the services object so every harness shares it: the GUI's and
        # the chat tool's runs and the campaign runner's own harness (v0.181.301:
        # a double click started two full runs).
        self.inflight: dict = _inflight_of(services)

    def _canonical(self, persona_name: str) -> str:
        """The persona's stored name: get() forgives case and a ':latest' tag, so
        'foundry-chat' and 'Foundry-Chat:latest' must lock the same run."""
        try:
            p = self.svc.personas.get(persona_name)
        except Exception:                                         # noqa: BLE001
            p = None
        return (p or {}).get("virtual_name") or persona_name

    def start(self, persona_name: str, judge_model: str = "",
              categories: Optional[list] = None, *, wait: bool = False, **run_kw):
        """Begin one run for a persona unless one is still going for it. Returns
        None when one is (the caller says so), else the coroutine to await (wait=True)
        or the running task. The persona is free again when its run ends, however it
        ends: the task releases it from a done-callback, which also fires when the
        task is cancelled before its first step."""
        name = self._canonical(persona_name)
        if name in self.inflight:
            return None
        self.inflight[name] = utcnow()
        from .usage_stop import UNATTENDED
        if wait:
            async def _one():
                UNATTENDED.set(True)     # v0.181.403: a usage stop stops it too
                try:
                    return await self.run(name, judge_model, categories, **run_kw)
                finally:
                    self.inflight.pop(name, None)
            return _one()
        tok = UNATTENDED.set(True)
        try:
            task = asyncio.get_running_loop().create_task(
                self.run(name, judge_model, categories, **run_kw))
        except BaseException:
            self.inflight.pop(name, None)
            raise
        finally:
            UNATTENDED.reset(tok)
        task.add_done_callback(lambda _t: self.inflight.pop(name, None))
        return task

    async def _answer_for(self, persona: dict, prompt: str, seen: Optional[dict] = None) -> tuple:
        """(answer, why it is empty). `seen` gets this prompt's usage and models: runs of two
        personas overlap on this one object. An eval that fails has to say why: scoring a
        silence 0 and reporting a pass rate of 0.0 sends the operator to look at
        the persona, when the run never reached a model at all (v0.181.182)."""
        seen = {} if seen is None else seen
        seen.update(usage={"prompt": 0, "completion": 0}, route={})
        if self._answer_fn is not None:
            got = await self._answer_fn(persona, prompt)
            return (got, "") if isinstance(got, str) else got
        # Through the same door a client uses.
        #
        # This used to pick an event source directly (`_run_events`), which only
        # knows the brain-mediated paths. A STRICT persona never involves the
        # brain, and in passthrough routing mode nothing does - so the eval got
        # `brain_down: routing mode is passthrough`, scored the silence 0.0, and
        # reported a pass rate that read as a verdict on the persona. The same
        # persona answered a real request perfectly well the whole time, because
        # the facade decides between the brain and direct dispatch BEFORE picking
        # an event source, and the harness had skipped that decision (v0.181.183).
        #
        # `_chat_dispatch` is that decision, in process, no HTTP and no key. An
        # eval that does not go the way production goes is measuring something
        # else.
        from . import request_context
        from .facade.ollama_api import _chat_dispatch
        seen["route"] = request_context.route_begin()       # which models answer
        body = {"model": persona["virtual_name"], "stream": False,
                "messages": [{"role": "user", "content": prompt}]}
        try:
            resp = await _chat_dispatch(self.svc, body)
        except Exception as e:                                    # noqa: BLE001
            from .errors import describe_exception
            return "", describe_exception(e)
        seen["usage"] = _usage(resp)
        return _answer_text(resp)

    async def _judge(self, judge_model: str, prompt: str,
                     response: str, candidate: str = "",
                     served: str = "") -> tuple[Optional[float], str]:
        """(score 0-10 or None, notes). None = judge unavailable/denied/
        unparseable — shape checks still stand on their own."""
        from .judgeproto import judge_refusal
        from .registry.research_agent import extract_json
        # a Fable model never judges (v0.181.205), and since v0.181.372 (05/E1) no model
        # judges its own answer
        why = judge_refusal(judge_model, candidate, svc=self.svc, served=(served, ""))
        if why:
            return None, why
        info = self.svc.pool.backend_info(judge_model)
        if info is None:
            from .connections import why_held
            return None, "judge model unreachable" + why_held(self.svc.pool, judge_model)
        from .guardrails import RequestGuardState
        verdict = await self.svc.guardrails.check_paid_call(
            judge_model, info, self.svc.registry.get(judge_model),
            RequestGuardState(), self.svc.guardrails.effective(None))
        if not verdict.allowed:
            return None, f"judge denied by guardrail: {verdict.reason}"
        try:
            from .brain.agent import plain_replies
            with plain_replies():
                result, backend = await self.svc.agent._dispatch_worker(
                    judge_model,
                    EVAL_JUDGE_PROMPT.format(prompt=prompt[:2000],
                                             response=response[:8000]),
                    max_tokens=512)
            from .usage import account_alone
            account_alone(self.db, self.svc.registry, self.svc.pool, judge_model, backend, result,
                          "judge")
        except Exception as e:
            return None, f"judge call failed: {e}"
        data = extract_json(result.content) or {}
        try:
            score = max(0.0, min(10.0, float(data["score"])))
        except (KeyError, TypeError, ValueError):
            return None, "judge returned no parseable score"
        return score, str(data.get("notes") or "")[:300]

    async def run(self, persona_name: str, judge_model: str = "",
                  categories: Optional[list[str]] = None,
                  campaign_id: Optional[int] = None) -> int:
        """Execute one full run synchronously (callers may background it).
        Returns the eval_runs row id; the row goes running -> done/failed and
        results append as they finish, so the GUI can watch progress."""
        persona = self.svc.personas.get(persona_name)
        if persona is None:
            raise ValueError(f"no persona named {persona_name!r}")
        cats = categories or default_categories(persona)
        prompts = self.db.query(
            f"SELECT * FROM eval_prompts WHERE enabled=1 AND category IN "
            f"({','.join('?' * len(cats))}) ORDER BY id", cats)
        run_id = self.db.execute(
            "INSERT INTO eval_runs (ts, persona, judge_model, prompts_run, "
            "status, note, campaign_id) VALUES (?,?,?,?,?,?,?)",
            (utcnow(), persona["virtual_name"], judge_model, len(prompts),
             "running", f"categories: {', '.join(cats)}", campaign_id))
        try:
            shape_passes, judge_scores = 0, []
            # read once per run, so a change mid-run cannot make two prompts of
            # the same run answer to different limits (v0.181.193)
            limit = per_prompt_timeout(self.svc)
            for p in prompts:
                t0 = time.monotonic()
                why, seen = "", {}
                try:
                    response, why = await asyncio.wait_for(
                        self._answer_for(persona, p["prompt"], seen), timeout=limit)
                except asyncio.TimeoutError:
                    response = ""
                    why = f"no answer within {limit}s"
                    self.db.log_event("warning", "eval",
                                      f"prompt {p['id']} timed out after "
                                      f"{limit}s")
                except Exception as e:
                    from .errors import describe_exception
                    log.exception("eval prompt failed")
                    response = ""
                    why = describe_exception(e)
                    self.db.log_event("warning", "eval",
                                      f"prompt {p['id']} errored", str(e))
                if not why:
                    # the router's own failure is not a wrong answer
                    said = router_refusal(response)
                    if said:
                        response, why = "", said
                if why:
                    self.db.log_event("warning", "eval",
                                      f"prompt {p['id']} answered nothing", why)
                try:
                    checks = json.loads(p["checks"] or "[]")
                except (json.JSONDecodeError, TypeError):
                    checks = []
                passed, detail = run_shape_checks(checks, response)
                shape_passes += int(passed)
                score, notes = (None, "")
                # every model that worked on it: a pipeline's worker and its check, say
                served = ", ".join((seen.get("route") or {}).get("all") or [])
                if judge_model and response.strip():
                    score, notes = await self._judge(judge_model, p["prompt"], response,
                                                     persona["virtual_name"], served)
                    if score is not None:
                        judge_scores.append(score)
                use = seen.get("usage") or {}
                self.db.execute(
                    "INSERT INTO eval_results (run_id, prompt_id, prompt, "
                    "response_chars, shape_pass, shape_detail, judge_score, "
                    "judge_notes, duration_ms, error, prompt_tokens, "
                    "completion_tokens, answer_hash, answer_head, "
                    "answer_full, served_model) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (run_id, p["id"], p["prompt"][:300], len(response),
                     int(passed), detail[:800], score, notes,
                     int((time.monotonic() - t0) * 1000), why[:600],
                     int(use.get("prompt") or 0), int(use.get("completion") or 0),
                     fingerprint(response), (response or "")[:200],
                     (response or "")[:keep_answer_chars(self.svc)], served[:1000]))
            silent = self.db.query_one(
                "SELECT COUNT(*) AS n FROM eval_results WHERE run_id=? AND "
                "COALESCE(error,'')<>''", (run_id,))
            note = f"categories: {', '.join(cats)}"
            if silent and silent["n"]:
                note += (f"; {silent['n']} of {len(prompts)} prompt(s) got no answer "
                         f"- the score is not about the persona")
            self.db.execute(
                "UPDATE eval_runs SET status='done', shape_pass_rate=?, "
                "avg_judge_score=?, note=? WHERE id=?",
                (shape_passes / len(prompts) if prompts else None,
                 (sum(judge_scores) / len(judge_scores)) if judge_scores else None,
                 note, run_id))
        except Exception as e:
            log.exception("eval run failed")
            self.db.execute(
                "UPDATE eval_runs SET status='failed', note=? WHERE id=?",
                (str(e)[:300], run_id))
        return run_id

    # -- reporting -------------------------------------------------------------

    def runs(self, persona: Optional[str] = None, limit: int = 50) -> list[dict]:
        """Run history, newest first, each row annotated with the score DELTA
        vs the previous completed run for the same persona — the number the
        operator convention says to report with a persona change."""
        sql = "SELECT * FROM eval_runs"
        params: list = []
        if persona:
            sql += " WHERE persona=?"
            params.append(persona)
        rows = self.db.query(sql + " ORDER BY id DESC LIMIT ?",
                             params + [min(limit, 200)])
        by_persona: dict[str, list[dict]] = {}
        for r in reversed(rows):        # oldest first per persona
            by_persona.setdefault(r["persona"], []).append(r)
        for series in by_persona.values():
            prev = None
            for r in series:
                r["shape_delta"] = r["judge_delta"] = None
                if prev and r["status"] == "done":
                    if r["shape_pass_rate"] is not None \
                            and prev.get("shape_pass_rate") is not None:
                        r["shape_delta"] = round(
                            r["shape_pass_rate"] - prev["shape_pass_rate"], 3)
                    if r["avg_judge_score"] is not None \
                            and prev.get("avg_judge_score") is not None:
                        r["judge_delta"] = round(
                            r["avg_judge_score"] - prev["avg_judge_score"], 2)
                if r["status"] == "done":
                    prev = r
        return rows

    def results(self, run_id: int) -> list[dict]:
        return self.db.query(
            "SELECT * FROM eval_results WHERE run_id=? ORDER BY id", (run_id,))


# --------------------------------------------------------------------------- #
# Session replay (turn assist) — python -m foundry_router.evalharness replay  #
# --------------------------------------------------------------------------- #

def main(argv: Optional[list] = None) -> int:
    """`replay <cline sessions dir> [--sweep] [--json out.json] [--set k=v …]`:
    run turn assist's supervisor + pre-judge over recorded Cline sessions
    (see replay.py) and print how each detector would have behaved."""
    import argparse
    from . import replay as rp
    ap = argparse.ArgumentParser(prog="python -m foundry_router.evalharness")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("replay", help="replay recorded Cline sessions through turn assist")
    r.add_argument("sessions_dir")
    r.add_argument("--sweep", action="store_true", help="also vary each detector's thresholds")
    r.add_argument("--json", help="write the full result (per session too) to this file")
    r.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                   help="override a setting, e.g. --set sup_loop_repeats=4")
    a = ap.parse_args(argv)
    cfg = {}
    for kv in a.set:
        k, _, v = kv.partition("=")
        try:
            cfg[k] = json.loads(v)
        except ValueError:
            cfg[k] = v
    result = rp.replay(a.sessions_dir, cfg)
    print(rp.report(result))
    out = {"replay": result}
    if a.sweep:
        s = rp.sweep(a.sessions_dir, cfg)
        print(rp.report_sweep(s))
        out["sweep"] = s
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=1, default=lambda o: dict(o) if isinstance(o, dict) else str(o))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
