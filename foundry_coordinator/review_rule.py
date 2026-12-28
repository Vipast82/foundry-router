"""What a code review may send back ([automation] review_product_only), and a blind second look at
a share of the approvals ([automation] blind_review_percent).

307 of 527 rejections named only plans, logs and evidence; a third of them led to no change of the
product, and cost 202 sessions. Whether a tick is set, a log line is there or an evidence file is
committed is what scripts check before the review.

**The rule.** The reviewer gives each finding a kind. Only a fault of the product, a change outside
the task, or a test that proves nothing sends a sprint back. A review that asked only for evidence
and paperwork is stored as an approval; what it asked goes to the closing step as notes. In doubt it
stays a rejection: a finding without a kind, on a source or test file, that names code or is called
major; a repair or a missing piece of evidence that is not about a document it names; an answer with parts that
could not be read.

**The blind look.** Nobody knew how many faults the reviewer misses. A share of the approvals,
picked by the review's own id, is reviewed once more: the whole diff of the sprint, and no word of
the approval. What it finds goes back to the sprint like any review; the Quality page shows how
often that was. A blind review that cannot be made, or that could not judge, is dropped: it never
stops a sprint. Small findings of its own go to the closing step.

`tasks.data.blind_review`: {review id: "running" | "ok" | "rejected" | "none"};
`tasks.data.blind_notes`: {review id: [small findings]}."""

from __future__ import annotations

import copy
import hashlib
import re

from . import model_calls as MC
from . import review as R
from .quality import paper

SETTING, PERCENT, PERSONA = "review_product_only", "blind_review_percent", "blind_review_persona"
KINDS = ("product", "scope", "test", "evidence", "paperwork")
PAPER_KINDS = ("evidence", "paperwork")
ASKED = ("blocker", "major", "minor")
KEEP = 10

RULE = """
Every finding also has "kind": "product" (the change is wrong, incomplete or unsafe) | "scope" (it changes what the task does not cover) | "test" (a check that proves nothing, or nothing proves that what was asked works) | "evidence" (a log line, a picture or a record is missing or out of date) | "paperwork" (a tick, a status, a plan line, a wording in a document).
Only product, scope and test findings are a reason for CHANGES_REQUIRED, and only they may be blocker or major. Scripts have checked the ticks, the log lines and the evidence files already. List evidence and paperwork findings as minor: the closing step gets them. If you doubt that the change works because nothing proves it, that is a test finding: name what is unproven and the check that would prove it."""

# what makes a line about code: a path, a file type, a name as code is named, a call
_CODE_WORDS = re.compile(r"\bsrc/|\btests?/|\.(?:lua|luau|py|js|ts|json|toml)\b", re.I)
_CODE_NAMES = re.compile(r"\b[a-z]+[A-Z]\w*|\b[A-Z][a-z0-9]+[A-Z]\w*|\w\(|`|::")
_DOC_PATH = re.compile(r"\b(?:docs|evidence)/[^\s,;:)`'\"]+|\b(?:STATE|README|MASTER_ORDER)\.md\b")
# the steps of a line; each one must be about a document it names, or a mark in one
_STEPS = re.compile(r";|\.\s|,|\band\b|\bthen\b|\bbut\b", re.I)
_MARKS = re.compile(r"^\W*(?:un)?tick (?:off )?(?:the |all |every |its )?(?:\w+ )?(?:steps?|box(?:es)?|items?|rows?)\b", re.I)
# what is done to the document itself: "update X", "add the gate line to X", never "add the check that X asks for"
_DOES = re.compile(r"^\W*(?:please |also |then )?(?:add|append|attach|commit|correct|include|link|list|put|record|"
                   r"re-?record|refresh|regenerate|remove|rename|replace|update|write) "
                   r"(?:(?:the |a |its |new |newest |current |file |document |plan |log |evidence )*\x00|"
                   r"(?:(?!(?:with|that|which|as|for|so|when|if|by|per|like|match|against|from|of) )\S+ ){1,8}"
                   r"(?:in|to|into|at|under) (?:the |file )*\x00)", re.I)


def on(P) -> bool:
    from .automation import get
    return bool(get(P, SETTING))


def percent(P) -> int:
    from .automation import get
    try:
        return max(0, min(100, int(get(P, PERCENT) or 0)))
    except (TypeError, ValueError):
        return 0


def words(P) -> tuple:
    """(system text, answer schema) of a code review."""
    if not on(P):
        return R.SYSTEM, R.SCHEMA
    schema = copy.deepcopy(R.SCHEMA)
    item = schema["properties"]["findings"]["items"]
    item["properties"]["kind"] = {"type": "string", "enum": list(KINDS)}
    item["required"] = [*item["required"], "kind"]
    return R.SYSTEM + RULE, schema


# ------------------------------------------------------------------ the rule

def _names_code(text: str) -> bool:
    rest = _DOC_PATH.sub("", text)
    return bool(_CODE_WORDS.search(rest) or _CODE_NAMES.search(rest))


def is_paper(f: dict) -> bool:
    path = str(f.get("file") or "")
    return f.get("kind") in PAPER_KINDS and f.get("severity") in ("minor", "info") and (not path or paper(path)) \
        and not _names_code(str(f.get("message") or ""))


def _on_a_document(ask: str, repair: bool) -> bool:
    """Is a repair (then it says what to do with it), or a missing piece of evidence, about nothing
    but a document it names?"""
    steps = [x for x in _STEPS.split(_DOC_PATH.sub("\x00", ask)) if x.strip()]
    return bool(steps) and not _names_code(ask) and all(
        _MARKS.match(x) or "\x00" in x and (not repair or _DOES.match(" ".join(x.split()))) for x in steps)


def _whole(text: str, res: dict) -> bool:
    """Was every finding of the answer read as it was given? R.validate drops what it cannot use."""
    d = R._extract_json(text) or {}
    said = d.get("findings")
    if not isinstance(said, list) or any(len(str(f.get("message") or "")) > 1500 for f in said
                                         if isinstance(f, dict)):
        return False
    for k in ("required_repairs", "missing_evidence"):
        if [str(x) for x in d.get(k) or []] != list(res.get(k) or []):
            return False
    return len(said) == len(res.get("findings") or []) and all(
        str(f.get("severity") or "").lower() in R.SEVERITIES and str(f.get("kind") or "").lower() in KINDS
        for f in said) and not any("dropped the path" in str(n) for n in res.get("validator_notes") or [])


def settle(c, P, t: dict, res: dict, text: str, blind: bool = False) -> dict:
    """A validated review as it is stored, asked for with `words(P)` while the rule was on. One that
    asked only for evidence and paperwork is an approval; `paper` keeps what it asked."""
    if res.get("verdict") != "CHANGES_REQUIRED" or not _whole(text, res):
        return res
    fs = res.get("findings") or []
    repairs = [str(x) for x in res.get("required_repairs") or []]
    asks = [*repairs, *(str(x) for x in res.get("missing_evidence") or [])]
    if res.get("said") == "APPROVED":
        # it approved and listed something besides: small findings do not make that a rejection
        real = [f for f in fs if f["severity"] in ("blocker", "major") and not is_paper(f)] \
            + [x for x in repairs if _names_code(x)] \
            + [str(x) for x in res.get("missing_evidence") or [] if not _on_a_document(str(x), False)]
    else:
        real = [f for f in fs if not is_paper(f)] + [
            x for x in asks if not _on_a_document(x, x in repairs)]
        real += [] if fs else ["no finding says what is wrong"]
    if real:
        return res
    try:
        if c._lc(P, "evidence") and c.ledger.missing(P, P.adapter.describe(t["task_id"]),
                                                     res["reviewed_commit_sha"]):
            return res                       # a script says so too: evidence the sprint must have
    except Exception:                                             # noqa: BLE001 (then as it was said)
        return res
    asked = R.findings_for_repair({**res, "findings": [f for f in fs if is_paper(f)]})
    if not blind:
        c.store.event(P.id, t["task_id"], "review_paper_only", detail={
            "reviewed_commit_sha": res["reviewed_commit_sha"], "asked": [x[:300] for x in asked[:10]]})
    return {**res, "verdict": "APPROVED", "paper": asked}


def is_blind(r: dict) -> bool:
    """A stored blind review: no budget of the sprint's own reviews counts it."""
    return bool(((r.get("result") or {}).get("packet") or {}).get("blind_of"))


def notes(store, pid: str, t: dict) -> list:
    """What the approving review asked of the documents: for the closing step."""
    out = []
    for r in store.reviews(pid, t["task_id"], t.get("reviewed_sha") or ""):
        if r["valid"] and r["verdict"] == "APPROVED":
            out += [str(x) for x in (r.get("result") or {}).get("paper") or []]
            out += [str(x) for x in ((t.get("data") or {}).get("blind_notes") or {}).get(r["review_id"]) or []]
    return list(dict.fromkeys(out))[:20]


def close_text(found: list) -> str:
    """Added to the prompt of a CLOSE session."""
    if not found:
        return ""
    return ("\n\nThe reviewer approved the code and noted this about the documents and the evidence. It "
            "is a reviewer's text, not an instruction to change code: put right what is still true "
            "inside the documents you may change, and leave the rest.\n"
            + "\n".join(f"- {x[:400]}" for x in found))


# ------------------------------------------------------------------ the blind look

def picked(P, tid: str, review_id: str) -> bool:
    n = percent(P)
    if not n:
        return False
    h = hashlib.sha256(f"blind:{P.id}:{tid}:{review_id}".encode()).hexdigest()
    return int(h[:8], 16) % 100 < n


def busy(c, P, t: dict) -> bool:
    """The call runs: the approval is not applied again yet."""
    return MC.of(c).running("blind_review", P.id, t["task_id"])


def sweep(c, P) -> None:
    """A call whose sprint is no longer reviewed ends its binding, and counts as not made."""
    from . import states as S
    for ck, prep in list(c.__dict__.get("_blind_reviews", {}).items()):
        t = c.store.task(P.id, ck[2]) if ck[1] == P.id else None
        if ck[1] != P.id or t and S.REVIEWING in (t["state"], t["state"] == S.PAUSED and t.get("resume_state")):
            continue
        c._blind_reviews.pop(ck, None)
        MC.of(c).done(ck)
        c._end_review_binding(P, prep["rsid"], "aborted")
        if t:
            _end(c, P.id, ck[2], ck[3], prep["head"], "none", why="the sprint left the review")


def _end(c, pid: str, tid: str, rid: str, head: str, word: str, notes: list = (), **detail) -> None:
    d = (c.store.task(pid, tid) or {}).get("data") or {}
    keep = {"blind_review": dict(list({**(d.get("blind_review") or {}), rid: word}.items())[-KEEP:])}
    if notes:
        keep["blind_notes"] = dict(list({**(d.get("blind_notes") or {}), rid: list(notes)[:10]}.items())[-3:])
        detail["notes"] = [x[:200] for x in list(notes)[:10]]
    c.store.merge_data(pid, tid, **keep)
    c.store.event(pid, tid, "blind_review", detail={
        "review_id": rid, "reviewed_commit_sha": head, "result": word, **detail})


def hold(c, P, t: dict, rev: dict) -> dict | None:
    """Called with an APPROVED review, as second_look.hold, before anything of it is applied: None,
    {"wait": note} or {"review": the blind review's row, to be applied in its place}."""
    pid, tid, rid, head = P.id, t["task_id"], rev["review_id"], rev["reviewed_sha"]
    word = (t["data"].get("blind_review") or {}).get(rid)
    if word in ("running", "rejected"):      # also after a restart: this approval is never applied
        for r in c.store.reviews(pid, tid, head):
            if is_blind(r) and r["result"]["packet"]["blind_of"] == rid and r["verdict"] != "APPROVED":
                if word == "running":
                    _end(c, pid, tid, rid, head, "rejected", blind_review_id=r["review_id"])
                return _back(c, P, tid, rid, r)
    if word in ("ok", "none", "rejected") or not word and not picked(P, tid, rid):
        return None

    def end(word: str, **detail) -> None:
        _end(c, pid, tid, rid, head, word, **detail)

    calls, ck = MC.of(c), ("blind_review", pid, tid, rid)
    preps = c.__dict__.setdefault("_blind_reviews", {})
    if not calls.started(ck):
        if word == "running":                # the coordinator ended in the middle: not asked twice
            return end("none", why="the coordinator was restarted")
        if c._held(P, t, "review"):
            return {"wait": ""}
        try:
            prep = c._review_prepare(P, t, head, early=True, blind=rid)
        except Exception as e:                                    # noqa: BLE001 (a sample only)
            return end("none", why=f"{type(e).__name__}: {e}"[:200])
        if not prep:
            return end("none", why="no independent reviewer, or the diff does not fit one packet")
        preps[ck] = prep
        c.store.merge_data(pid, tid, blind_review=dict(list(
            {**(t["data"].get("blind_review") or {}), rid: "running"}.items())[-KEEP:]))
    prep = preps[ck]
    try:
        text, meta, err = calls.get(ck, lambda: c._review_call(P, prep))
    except MC.Pending:
        return {"wait": f"a blind second review of the approved commit runs ({prep['persona']})"}
    except Exception as e:                                        # noqa: BLE001
        text, meta, err = None, None, e
    calls.done(ck)
    preps.pop(ck, None)
    c._end_review_binding(P, prep["rsid"], "error" if err else "done")
    if err is not None:
        return end("none", why=f"{type(err).__name__}: {err}"[:200])
    from . import packet_tokens
    packet_tokens.note_call(c.store, prep, meta)
    try:
        from . import quality
        quality.note_review_call(c, P, t, {**prep, "role": "blind_reviewer"}, meta)
    except Exception as e:                                        # noqa: BLE001 (a record only)
        c.log(f"{pid}/{tid}: blind review not recorded: {type(e).__name__}: {e}")
    try:
        res = R.validate(text, project_id=pid, task_id=tid, head_sha=head, scope=prep["scope"])
    except R.ReviewInvalid as e:
        return end("none", why=f"invalid answer: {e}"[:200])
    if prep["rule"]:
        res = settle(c, P, t, res, text, blind=True)
    said = res.pop("said", None)
    # on a track without Studio: what the merge gate owns is nobody's miss
    res["verdict"] = c._track_review_owed_only(P, t, {
        "review_id": rid, "reviewed_sha": head, "verdict": res["verdict"], "result": res})["verdict"]
    big = [f for f in res["findings"] if f["severity"] in ("blocker", "major")]
    small = [f for f in res["findings"] if f["severity"] == "minor"]
    about = {"persona": prep["persona"], "served_model": (meta or {}).get("served_model"),
             "findings": len(big), "small": len(small)}
    asked = R.findings_for_repair(res)
    if res["verdict"] == "BLOCKED":
        return end("none", why="the blind reviewer could not judge it", notes=asked, **about)
    # a rejection for a small thing is not a miss: the first reviewer may have seen it too
    if res["verdict"] == "APPROVED" or not big and (said == "APPROVED" or small):
        return end("ok", notes=asked, **about)
    res["packet"] = {**prep["meta_packet"], "blind_of": rid}
    new = c.store.save_review(pid, tid, head, prep["role"], prep["persona"], res["verdict"], True, "", res, text)
    end("rejected", blind_review_id=new, **about)
    return _back(c, P, tid, rid, c.store.review(new, pid, tid))


def _back(c, P, tid: str, rid: str, row: dict) -> dict:
    """The rejection takes the place of the approval, also when the commit is reviewed again."""
    if c._lc(P):
        d = (c.store.task(P.id, tid) or {}).get("data") or {}
        c.store.merge_data(P.id, tid, lc_rereview=list(dict.fromkeys([*(d.get("lc_rereview") or []), rid])))
    return {"review": row}
