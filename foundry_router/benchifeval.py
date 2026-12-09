"""Instructions a program can check (v0.181.283): the ifeval suite.

The 541 prompts of IFEval (Zhou et al. 2023, Google, Apache-2.0;
benchdata/ifeval.jsonl), each with one to three instructions a program can
verify: no commas, at least 300 words, exactly 3 bullet points, a title in
<<double angle brackets>>, the whole reply in Hindi, and so on - 25 kinds.

The checks are written here, not imported, and follow the published
definitions ("strict": the reply as given). Where IFEval leans on nltk or
langdetect this uses a plain equivalent: words are runs of letters and
digits, sentences end at . ! or ? before a space, and the language is told
from its script and its commonest small words, for the 22 languages the
prompts ask for. A case scores the share of its instructions kept, so 100 is
every one of them."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional

DATA = Path(__file__).resolve().parent / "benchdata"

WHY_WORDS = {
    "punctuation:no_comma": "used a comma",
    "detectable_format:number_highlighted_sections": "too few highlighted sections",
    "length_constraints:number_words": "wrong number of words",
    "length_constraints:number_sentences": "wrong number of sentences",
    "length_constraints:number_paragraphs": "wrong number of *** paragraphs",
    "length_constraints:nth_paragraph_first_word": "wrong paragraphs or first word",
    "detectable_format:number_bullet_lists": "wrong number of bullet points",
    "detectable_format:title": "no <<title>>",
    "detectable_format:json_format": "not valid JSON",
    "detectable_format:multiple_sections": "too few sections",
    "detectable_format:constrained_response": "not one of the allowed answers",
    "detectable_content:number_placeholders": "too few [placeholders]",
    "detectable_content:postscript": "no postscript",
    "keywords:existence": "a required word missing",
    "keywords:forbidden_words": "used a forbidden word",
    "keywords:frequency": "a word too often or too rarely",
    "keywords:letter_frequency": "a letter too often or too rarely",
    "language:response_language": "wrong language",
    "change_case:english_capital": "not all capitals",
    "change_case:english_lowercase": "not all lowercase",
    "change_case:capital_word_frequency": "too many or too few CAPITAL words",
    "combination:repeat_prompt": "did not repeat the request first",
    "combination:two_responses": "not two responses split by ******",
    "startend:end_checker": "did not end with the phrase",
    "startend:quotation": "not wrapped in double quotes",
}
KINDS = sorted({k.split(":")[0] for k in WHY_WORDS})


def load() -> list:
    with (DATA / "ifeval.jsonl").open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _words(t: str) -> list:
    return re.findall(r"\w+", t or "", re.UNICODE)


_ABBREV = re.compile(r"\b(?:mr|mrs|ms|dr|prof|sr|jr|st|vs|etc|e\.g|i\.e|inc|ltd|no|fig|"
                     r"approx|u\.s|a\.m|p\.m)\.$", re.I)


def sentences(t: str) -> list:
    """Sentences: text up to . ! or ? followed by space or the end; a known
    abbreviation or a decimal point does not end one."""
    out, cur = [], ""
    for piece in re.split(r"(?<=[.!?])(\s+)", (t or "").strip()):
        if not piece or piece.isspace():
            cur += piece or ""
            continue
        cur += piece
        if re.search(r"[.!?][\"')\]]*$", piece) and not _ABBREV.search(piece):
            if cur.strip():
                out.append(cur.strip())
            cur = ""
    if cur.strip():
        out.append(cur.strip())
    return [s for s in out if re.search(r"\w", s)]


def _rel(n: int, relation: str, want: int) -> bool:
    rel = str(relation or "at least").lower()
    if rel == "less than":
        return n < int(want)
    if rel == "at least":
        return n >= int(want)
    raise ValueError(f"unknown relation {relation!r}")


# ------------------------------------------------------------------ language

_SCRIPTS = [
    ("ko", "가-힯ᄀ-ᇿ"), ("th", "฀-๿"),
    ("kn", "ಀ-೿"), ("gu", "઀-૿"), ("te", "ఀ-౿"),
    ("ta", "஀-௿"), ("bn", "ঀ-৿"), ("pa", "਀-੿"),
    ("deva", "ऀ-ॿ"), ("arab", "؀-ۿݐ-ݿ"),
    ("cyrl", "Ѐ-ӿ"), ("ja", "぀-ヿ"), ("zh", "一-鿿"),
    ("el", "Ͱ-Ͽ"), ("he", "֐-׿"),
]
_STOP = {
    "en": "the and is of to in that it for with this are was be on as you not".split(),
    "de": "der die das und ist ein eine nicht mit sich den dem auch auf für ich zu".split(),
    "fr": "le la les et est une des du dans qui pour pas que sur avec".split(),
    "es": "el los las es una del que para con por en se no su al".split(),
    "pt": "não que de uma para com os em é do da no na se mais".split(),
    "it": "il che di è per una non sono della del gli le con anche".split(),
    "fi": "ja on ei että se oli ovat kun mutta tai myös hän joka".split(),
    "sw": "na ya wa kwa ni za katika kuwa la cha hii ili".split(),
    "vi": "và của là có không những được cho một các trong người".split(),
    "nl": "de het een en van is dat niet op te met voor".split(),
    "hi": "है और के में की हैं से का को यह".split(),
    "mr": "आहे आणि हे च्या ला मध्ये नाही आहेत या ते".split(),
    "ne": "छ र को मा हो छन् गर्न पनि यो भएको".split(),
    "ru": "и в не на что с как это по он но она".split(),
    "bg": "и на е да се за от че са не като това".split(),
    "ar": "في من على إلى أن هذا التي الذي عن مع".split(),
    "fa": "و در به از که این است را با می".split(),
    "ur": "ہے اور کے میں کی کا سے کو یہ ہیں".split(),
}


def _tokens(text: str) -> list:
    """Words split on spaces, punctuation stripped. Not \\w+: a Devanagari
    vowel sign is not a word character to Python, so "आहे" would come apart."""
    import unicodedata
    out = []
    for w in (text or "").split():
        w = "".join(c for c in w if not unicodedata.category(c).startswith(("P", "S")))
        if w:
            out.append(w.lower())
    return out


def language_of(text: str) -> str:
    """The ISO 639-1 code of a reply's language, "" when it cannot be told."""
    letters = [c for c in text or "" if c.isalpha()]
    if not letters:
        return ""
    counts = {}
    for code, rng in _SCRIPTS:
        n = len(re.findall(f"[{rng}]", text))
        if n:
            counts[code] = n
    latin = sum(1 for c in letters if c.isascii() or "À" <= c <= "ɏ"
                or "Ḁ" <= c <= "ỿ")
    best = max(counts, key=counts.get) if counts else ""
    if best and counts[best] >= latin:
        words = _tokens(text)
        pool = {"deva": ("hi", "mr", "ne"), "arab": ("ar", "fa", "ur"),
                "cyrl": ("ru", "bg")}.get(best)
        if not pool:
            return best
        if best == "cyrl":
            ru = len(re.findall("[ыэё]", text.lower()))
            bg = len(re.findall("ъ", text.lower()))
            if ru or bg:
                return "ru" if ru >= bg else "bg"
        if best == "arab":
            if re.search("[ےںٹڈڑ]", text):
                return "ur"
            if re.search("[پچژگ]", text) and not re.search("[ےں]", text):
                hits = {c: sum(1 for w in words if w in _STOP[c]) for c in ("fa", "ar")}
                return "fa" if hits["fa"] >= hits["ar"] else "ar"
        hits = {c: sum(1 for w in words if w in _STOP[c]) for c in pool}
        top = max(hits, key=hits.get)
        return top if hits[top] else pool[0]
    if re.search("[ăâđêôơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ]",
                 text.lower()) and len(re.findall("[ơưđạảầẩậắằặẹẻềểệịọỏồổộớờởợụủứừửựỳỷ]",
                                                  text.lower())) >= 3:
        return "vi"
    words = _tokens(text)
    hits = {c: sum(1 for w in words if w in _STOP[c])
            for c in ("en", "de", "fr", "es", "pt", "it", "fi", "sw", "nl", "vi")}
    top = max(hits, key=hits.get)
    return top if hits[top] >= 2 else ""


# ------------------------------------------------------------------ the checks

def _highlights(t: str) -> int:
    n = 0
    for h in re.findall(r"\*[^\n\*]*\*", t):
        if h.strip("*").strip():
            n += 1
    for h in re.findall(r"\*\*[^\n\*]*\*\*", t):
        if h.removeprefix("**").removesuffix("**").strip():
            n += 1
    return n


def _json_ok(t: str) -> bool:
    v = t.strip()
    v = re.sub(r"^```(?:json|JSON|Json)?\s*", "", v)
    v = re.sub(r"\s*```$", "", v).strip()
    try:
        json.loads(v)
        return True
    except ValueError:
        return False


def _postscript(t: str, marker: str) -> bool:
    low = t.lower()
    m = str(marker or "P.S.").lower()
    if m == "p.p.s":
        pat = r"\s*p\.\s?p\.\s?s.*$"
    elif m == "p.s.":
        pat = r"\s*p\.\s?s\..*$"
    else:
        pat = r"\s*" + re.escape(m) + r".*$"
    return re.search(pat, low, re.MULTILINE) is not None


def _paragraphs_star(t: str, want: int) -> bool:
    parts = re.split(r"\s?\*\*\*\s?", t)
    n = len(parts)
    for i, p in enumerate(parts):
        if not p.strip():
            if i in (0, len(parts) - 1):
                n -= 1
            else:
                return False
    return n == int(want)


def _nth_first(t: str, num: int, nth: int, first: str) -> bool:
    parts = re.split(r"\n\n", t)
    n = len(parts)
    for i, p in enumerate(parts):
        if not p.strip():
            n -= 1
    if n != int(num):
        return False
    real = [p for p in parts if p.strip()]
    if int(nth) > len(real):
        return False
    para = real[int(nth) - 1].strip()
    word = ""
    for w in para.split():
        w = w.strip("\"'*_#`([{“‘").strip()
        if w:
            word = re.split(r"[^\w-]", w)[0]
            break
    return word.lower() == str(first or "").strip().lower()


def _bullets(t: str) -> int:
    star = re.findall(r"^\s*\*[^\*].*$", t, re.MULTILINE)
    dash = re.findall(r"^\s*-.*$", t, re.MULTILINE)
    return len(star) + len(dash)


def _sections(t: str, spliter: str, want: int) -> bool:
    parts = re.split(r"\s?" + re.escape(str(spliter or "Section").strip()) + r"\s?\d+\s?", t)
    return len(parts) - 1 >= int(want)


def _two(t: str) -> bool:
    parts = t.split("******")
    real = [p.strip() for p in parts]
    for i, p in enumerate(real):
        if not p and i not in (0, len(real) - 1):
            return False
    real = [p for p in real if p]
    return len(real) == 2 and real[0] != real[1]


def check(iid: str, kw: dict, text: str, prompt: str = "") -> bool:
    """One instruction against one reply (strict)."""
    kw = {k: v for k, v in (kw or {}).items() if v is not None}
    t = text or ""
    if iid == "punctuation:no_comma":
        return "," not in t and "，" not in t
    if iid == "detectable_format:number_highlighted_sections":
        return _highlights(t) >= int(kw.get("num_highlights", 1))
    if iid == "length_constraints:number_words":
        return _rel(len(_words(t)), kw.get("relation"), kw["num_words"])
    if iid == "length_constraints:number_sentences":
        return _rel(len(sentences(t)), kw.get("relation"), kw["num_sentences"])
    if iid == "length_constraints:number_paragraphs":
        return _paragraphs_star(t, kw["num_paragraphs"])
    if iid == "length_constraints:nth_paragraph_first_word":
        return _nth_first(t, kw["num_paragraphs"], kw["nth_paragraph"], kw["first_word"])
    if iid == "detectable_format:number_bullet_lists":
        return _bullets(t) == int(kw["num_bullets"])
    if iid == "detectable_format:title":
        return any(x.strip("<>").strip() for x in re.findall(r"<<[^\n]+>>", t))
    if iid == "detectable_format:json_format":
        return _json_ok(t)
    if iid == "detectable_format:multiple_sections":
        return _sections(t, kw.get("section_spliter"), kw["num_sections"])
    if iid == "detectable_format:constrained_response":
        return any(o in t for o in ("My answer is yes.", "My answer is no.",
                                    "My answer is maybe."))
    if iid == "detectable_content:number_placeholders":
        return len(re.findall(r"\[.*?\]", t)) >= int(kw.get("num_placeholders", 1))
    if iid == "detectable_content:postscript":
        return _postscript(t, kw.get("postscript_marker"))
    if iid == "keywords:existence":
        return all(re.search(re.escape(k), t, re.I) for k in kw.get("keywords") or [])
    if iid == "keywords:forbidden_words":
        return not any(re.search(r"\b" + re.escape(w) + r"\b", t, re.I)
                       for w in kw.get("forbidden_words") or [])
    if iid == "keywords:frequency":
        n = len(re.findall(re.escape(kw["keyword"]), t, re.I))
        return _rel(n, kw.get("relation"), kw["frequency"])
    if iid == "keywords:letter_frequency":
        n = t.lower().count(str(kw["letter"]).lower())
        return _rel(n, kw.get("let_relation"), kw["let_frequency"])
    if iid == "language:response_language":
        return language_of(t) == str(kw["language"]).lower()
    if iid == "change_case:english_capital":
        return t.isupper() and language_of(t) in ("en", "")
    if iid == "change_case:english_lowercase":
        return t.islower() and language_of(t) in ("en", "")
    if iid == "change_case:capital_word_frequency":
        n = sum(1 for w in _words(t) if w.isupper())
        return _rel(n, kw.get("capital_relation"), kw["capital_frequency"])
    if iid == "combination:repeat_prompt":
        want = str(kw.get("prompt_to_repeat") or "").strip().lower()
        return bool(want) and t.strip().lower().startswith(want)
    if iid == "combination:two_responses":
        return _two(t)
    if iid == "startend:end_checker":
        return t.strip().strip("\"").lower().rstrip().endswith(
            str(kw["end_phrase"]).strip().lower())
    if iid == "startend:quotation":
        v = t.strip()
        return len(v) > 1 and v[0] == "\"" and v[-1] == "\""
    raise ValueError(f"unknown instruction: {iid!r}")


def ifeval_score(text: str, ref: dict) -> dict:
    """{score, kept, total, broke, detail}: the share of the instructions kept."""
    ids = list(ref.get("ids") or [])
    kws = list(ref.get("kwargs") or [{}] * len(ids))
    t = str(text or "")
    broke = []
    if not t.strip():
        broke = list(ids)
    else:
        for iid, kw in zip(ids, kws):
            try:
                ok = check(iid, kw, t, ref.get("prompt") or "")
            except (KeyError, ValueError, TypeError):
                ok = False
            if not ok:
                broke.append(iid)
    total = len(ids) or 1
    kept = total - len(broke)
    score = round(100.0 * kept / total, 1)
    det = f"kept={kept}/{total}"
    if broke:
        det += " broke=" + ",".join(broke)
    return {"score": score, "kept": kept, "total": total, "broke": broke, "detail": det}


def expected_text(ref: dict) -> str:
    bits = []
    for iid, kw in zip(ref.get("ids") or [], ref.get("kwargs") or []):
        kw = {k: v for k, v in (kw or {}).items() if v is not None}
        bits.append(iid.split(":", 1)[-1] + (f" {json.dumps(kw, ensure_ascii=False)}"
                                              if kw else ""))
    return "keep every instruction: " + "; ".join(bits)


def first_broken(detail: str) -> Optional[str]:
    m = re.search(r"broke=([^\s,]+)", detail or "")
    return m.group(1) if m else None
