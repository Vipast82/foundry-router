"""The benchmark's judge (v0.181.283).

Three suites have no answer key a program can check: a two-turn chat
(mtbench), a role-play read for emotional intelligence (eqbench) and a piece
of writing (writing). A second model reads each answer and scores it. The
refusal suites can use it too, as the classifier, when [bench]
judge_refusals is on.

The judge is [bench] judge_model. It is never a Fable model (the operator's
rule), never the model under test (a model does not mark its own work), and
it goes through the same paid-call guardrail every other paid call does. A
case the judge cannot score is not scored: it says why, and is counted apart,
like a Luau case with no type check (score None, why=unchecked).

The judge is asked at temperature 0 and its calls are recorded under the
persona "bench-judge", so the Performance page never mixes them into the
model being measured."""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Optional

log = logging.getLogger("foundry.benchjudge")

JUDGE_TOKENS = 4096
JUDGE_SECONDS = 240
# v0.181.292: a safety filter that refuses to read an answer often lets the same
# text through a moment later (two refusal cases on 2026-12-11 passed on their
# third try), so a refused check is asked again this many times in all
REFUSED_TRIES = 3
REFUSED_PAUSE_S = 5.0
SAMPLING = {"temperature": 0.0, "top_p": 1.0, "top_k": 1, "seed": 7}


def judge_model(svc) -> str:
    try:
        return str(getattr(svc.config_store.config.bench, "judge_model", "") or "").strip()
    except AttributeError:
        return ""


def refusals_judged(svc) -> bool:
    try:
        return bool(getattr(svc.config_store.config.bench, "judge_refusals", False))
    except AttributeError:
        return False


def refusal(svc, candidate: str = "") -> tuple:
    """(judge, why not): why this judge may not score this model, "" when it may."""
    from .judgeproto import judge_refusal
    model = judge_model(svc)
    if not model:
        return "", "no judge model is set (Benchmark -> Judge)"
    why = judge_refusal(model, candidate)
    return model, why


async def ask(svc, messages: list, candidate: str = "",
              max_tokens: int = JUDGE_TOKENS) -> tuple:
    """(text or None, judge model, why). None with a reason when the judge
    may not or could not answer."""
    import asyncio
    model, why = refusal(svc, candidate)
    if why:
        return None, model, why
    info = svc.pool.backend_info(model)
    if info is None:
        return None, model, f"the judge {model} is not reachable"
    try:
        from .guardrails import RequestGuardState
        verdict = await svc.guardrails.check_paid_call(
            model, info, svc.registry.get(model), RequestGuardState(),
            svc.guardrails.effective(None))
        if not verdict.allowed:
            return None, model, f"the judge was stopped by a guardrail: {verdict.reason}"
    except AttributeError:
        pass                                   # a test service with no guardrails
    from .bench import refused
    from .errors import describe_exception
    for attempt in range(1, REFUSED_TRIES + 1):
        t0 = time.monotonic()
        try:
            result, backend = await asyncio.wait_for(
                svc.pool.chat(model, messages, tools=None, max_tokens=max_tokens,
                              options=dict(SAMPLING)), JUDGE_SECONDS)
            break
        except asyncio.TimeoutError:
            return None, model, f"the judge took longer than {JUDGE_SECONDS} s"
        except Exception as e:                                    # noqa: BLE001
            why = describe_exception(e)
            if not refused(why):
                return None, model, f"the judge call failed: {why}"
            if attempt == REFUSED_TRIES:
                return None, model, (f"the judge {model} refused to read this answer "
                                     f"{REFUSED_TRIES} times (another judge may score it): {why}")
            await asyncio.sleep(REFUSED_PAUSE_S)
    try:
        from . import telemetry
        telemetry.record_call(svc.db, svc.registry, model=model, backend=backend,
                              result=result, persona="bench-judge", mode="bench",
                              wall_ms=(time.monotonic() - t0) * 1000.0,
                              max_tokens=max_tokens, extra={"run_label": "bench judge"})
    except Exception:                                             # noqa: BLE001
        log.debug("benchjudge: telemetry not recorded", exc_info=True)
    from .brain import prompts
    _think, text = prompts.split_think(result.content or "")
    text = (text or "").strip()
    if not text:
        return None, model, "the judge said nothing"
    return text, model, ""


_RATING = re.compile(r"\[\[\s*(\d+(?:\.\d+)?)\s*\]\]")
_RATING_LOOSE = re.compile(r"\[\s*(\d+(?:\.\d+)?)\s*\]")


def rating(text: str, low: float = 1.0, high: float = 10.0) -> Optional[float]:
    """The [[n]] a judge was told to end with (MT-Bench's form); the last one
    when it gave several, a single-bracket [n] only when there is no double."""
    found = _RATING.findall(text or "") or _RATING_LOOSE.findall(text or "")
    if not found:
        return None
    n = float(found[-1])
    return n if low <= n <= high else None


def scores(text: str, keys: list, low: float = 0.0, high: float = 20.0) -> Optional[dict]:
    """{key: number} from the JSON object a judge returned; None when any key
    is missing or out of range."""
    from .registry.research_agent import extract_json
    data = extract_json(text or "")
    if not isinstance(data, dict):
        # a judge that wrote "key": n lines without a valid object
        data = {}
        for k in keys:
            m = re.search(r'"?%s"?\s*:\s*(-?\d+(?:\.\d+)?)' % re.escape(k), text or "")
            if m:
                data[k] = m.group(1)
    out = {}
    for k in keys:
        try:
            n = float(data[k])
        except (KeyError, TypeError, ValueError):
            return None
        if not low <= n <= high:
            return None
        out[k] = n
    return out


def unchecked(why: str, judge: str = "") -> dict:
    """The score_one result of a case the judge could not score."""
    return {"score": None, "tools": 0.0, "code": None, "answer": None, "exact": None,
            "code_detail": "why=unchecked" + (f" judge={_bare(judge)}" if judge else ""),
            "error": why}


def _bare(s: str) -> str:
    return re.sub(r"\s+", "_", str(s or ""))[:60]


def detail(**kv) -> str:
    """k=v pairs with no spaces in a value, the form benchcard reads."""
    return " ".join(f"{k}={_bare(v)}" for k, v in kv.items() if v not in (None, ""))


def dumps(x) -> str:
    return json.dumps(x, ensure_ascii=False)
