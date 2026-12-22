"""Long context beyond one needle (v0.181.283): the longctx suite.

Written here after RULER (Hsieh et al. 2024, NVIDIA, Apache-2.0): its kinds
of task, generated, at lengths from 4k to 128k tokens. The needle suite
already finds one code, a decoy beside it, an updated one and a paraphrase;
these ask more of the whole context at once:

  multikey    sixteen keys with a number each; the number for one of them
  multivalue  one key given four numbers in different places; all four
  multiquery  four keys asked at once; all four numbers
  vartrack    a chain of five variables assigned one to the next through the
              text, and a second chain beside it; every variable that ends up
              holding the first chain's value, and none of the other's
  common      a long list of words; the ten that appear most often
  frequent    a long coded text; the three words that appear most often

Each task and seed is a ladder over the lengths, so a run stops climbing it
after two misses in a row. A case scores the share of the wanted items its
answer names; vartrack also loses half when it names a variable of the other
chain. A reply that lists far more numbers or words than were asked for has not
picked any out: only the last paragraph with one in it counts. Nothing here is
read from the corpus: the filler is RULER's plain noise sentences, the words are
made up from syllables, so no model has seen any of it."""
from __future__ import annotations

import random
import re

LENGTHS = (4_000, 8_000, 16_000, 32_000, 64_000, 128_000)
TASKS = ("multikey", "multivalue", "multiquery", "vartrack", "common", "frequent")
SEEDS = 2
# characters per token, measured roughly per kind of text: English noise reads
# at ~3.8, a numbered list of made-up words at ~2.2
CHARS_PER = {"noise": 3.6, "list": 2.2, "coded": 2.5}
NOISE = ("The grass is green. The sky is blue. The sun is yellow. Here we go. "
         "There and back again. ")
TASK_WORDS = {
    "multikey": "one number among sixteen keys", "multivalue": "four numbers for one key",
    "multiquery": "four keys at once", "vartrack": "following a chain of variables",
    "common": "the ten commonest words", "frequent": "the three commonest coded words",
}
_SYL = ("ka", "lo", "mi", "ra", "te", "vu", "no", "si", "da", "be", "zo", "fi", "gu",
        "pa", "re", "ti", "wo", "ne", "ha", "ju", "lu", "mo", "qe", "sa", "xi", "ye")


def _word(rnd, n=3) -> str:
    return "".join(rnd.choice(_SYL) for _ in range(n))


def _words(rnd, k: int, n=3) -> list:
    seen, out = set(), []
    while len(out) < k:
        w = _word(rnd, n)
        if w not in seen:
            seen.add(w)
            out.append(w)
    return out


def _num(rnd) -> str:
    return str(rnd.randint(1_000_000, 9_999_999))


def _key(rnd) -> str:
    return f"{_word(rnd, 2)}-{_word(rnd, 3)}"


def _plant(chars: int, sentences: list, rnd) -> str:
    """Noise of about `chars` characters with the sentences at random depths."""
    reps = max(1, chars // len(NOISE))
    blocks = [NOISE] * reps
    spots = sorted(rnd.sample(range(reps + 1), min(len(sentences), reps + 1)))
    order = list(sentences)
    rnd.shuffle(order)
    for pos, s in sorted(zip(spots, order), reverse=True):
        blocks.insert(pos, s + " ")
    return "".join(blocks)


def _niah(task: str, tokens: int, rnd) -> dict:
    chars = int(tokens * CHARS_PER["noise"])
    keys = [_key(rnd) for _ in range(16)]
    vals = {k: _num(rnd) for k in keys}
    lines = [f"One of the special magic numbers for {k} is: {v}." for k, v in vals.items()]
    if task == "multikey":
        want_keys = [keys[0]]
        want = [vals[keys[0]]]
        q = f"What is the special magic number for {keys[0]} mentioned in the text?"
    elif task == "multivalue":
        extra = [_num(rnd) for _ in range(3)]
        lines += [f"One of the special magic numbers for {keys[0]} is: {v}." for v in extra]
        want_keys = [keys[0]]
        want = [vals[keys[0]]] + extra
        q = (f"What are all the special magic numbers for {keys[0]} mentioned in the text? "
             "There are four.")
    else:
        want_keys = keys[:4]
        want = [vals[k] for k in want_keys]
        q = ("What are the special magic numbers for " + ", ".join(want_keys[:-1])
             + f" and {want_keys[-1]} mentioned in the text? Give each key with its number.")
    body = _plant(chars, lines, rnd)
    prompt = ("Some special magic numbers are hidden within the following text. Make sure "
              "to memorize them. I will quiz you about the numbers afterwards.\n\n"
              f"{body}\n\n{q}")
    return {"prompt": prompt, "want": want, "avoid": [], "kind": "noise"}


def _vartrack(tokens: int, rnd) -> dict:
    chars = int(tokens * CHARS_PER["noise"])
    names = [w.upper() for w in _words(rnd, 10, 3)]
    a, b = names[:5], names[5:]
    va, vb = str(rnd.randint(10000, 99999)), str(rnd.randint(10000, 99999))
    lines = [f"VAR {a[0]} = {va}."] + [f"VAR {a[i]} = VAR {a[i - 1]}." for i in range(1, 5)]
    lines += [f"VAR {b[0]} = {vb}."] + [f"VAR {b[i]} = VAR {b[i - 1]}." for i in range(1, 5)]
    # each chain is planted in order, at rising depths, so it can be followed
    reps = max(1, chars // len(NOISE))
    blocks = [NOISE] * reps
    for chain in (lines[:5], lines[5:]):
        spots = sorted(rnd.sample(range(reps + 1), min(5, reps + 1)))
        for pos, s in sorted(zip(spots, chain), reverse=True):
            blocks.insert(pos, s + " ")
    body = "".join(blocks)
    prompt = ("Memorize and track the chain(s) of variable assignment hidden in the "
              f"following text.\n\n{body}\n\nQuestion: Find all variables that are "
              f"assigned the value {va} in the text above. Answer with their names.")
    return {"prompt": prompt, "want": a, "avoid": b, "kind": "noise"}


def _common(tokens: int, rnd) -> dict:
    chars = int(tokens * CHARS_PER["list"])
    common = _words(rnd, 10, 3)
    entries = [w for w in common for _ in range(30)]
    rare = [w for w in _words(rnd, 6000, 4) if w not in common]
    i = 0
    while sum(len(w) + 8 for w in entries) < chars and i < len(rare):
        entries += [rare[i]] * 3
        i += 1
    rnd.shuffle(entries)
    body = "\n".join(f"{n}. {w}" for n, w in enumerate(entries, start=1))
    prompt = ("Below is a numbered list of words. In these words, some appear more often "
              f"than others. Memorize the ones that appear most often.\n\n{body}\n\n"
              "Question: What are the 10 most common words in the list above? Answer with "
              "the ten words.")
    return {"prompt": prompt, "want": common, "avoid": [], "kind": "list"}


def _frequent(tokens: int, rnd) -> dict:
    chars = int(tokens * CHARS_PER["coded"])
    vocab = _words(rnd, 800, 3)
    weights = [1.0 / (r ** 2.0) for r in range(1, len(vocab) + 1)]
    # the top three are certain, and the fourth well behind them
    words, size = [], 0
    while size < chars:
        w = rnd.choices(vocab, weights=weights, k=1)[0]
        words.append(w)
        size += len(w) + 1
    counts = {}
    for w in words:
        counts[w] = counts.get(w, 0) + 1
    top = sorted(counts, key=lambda w: -counts[w])[:3]
    body = " ".join(words)
    prompt = ("Read the following coded text and track how often each coded word appears."
              f"\n\n{body}\n\nQuestion: Which three coded words appear most often in the "
              "text above? Answer with the three words.")
    return {"prompt": prompt, "want": top, "avoid": [], "kind": "coded"}


def make(task: str, tokens: int, seed: int) -> dict:
    rnd = random.Random(f"ruler:{task}:{tokens}:{seed}")
    if task in ("multikey", "multivalue", "multiquery"):
        out = _niah(task, tokens, rnd)
    elif task == "vartrack":
        out = _vartrack(tokens, rnd)
    elif task == "common":
        out = _common(tokens, rnd)
    elif task == "frequent":
        out = _frequent(tokens, rnd)
    else:
        raise ValueError(f"unknown long-context task {task!r}")
    out["tokens"] = int(len(out["prompt"]) / CHARS_PER[out["kind"]]) + 64
    return out


def specs(top_level: int = 0) -> list:
    """Every case: TASKS x SEEDS ladders over LENGTHS (up to `top_level`
    lengths, all of them at 0)."""
    lengths = LENGTHS[:top_level] if top_level and top_level > 0 else LENGTHS
    out = []
    for task in TASKS:
        for seed in range(SEEDS):
            for level, n in enumerate(lengths, start=1):
                c = make(task, n, seed)
                out.append({"task": task, "seed": seed, "length": n, "level": level, **c})
    return out


def _found(text: str, item: str) -> bool:
    if re.fullmatch(r"\d+", item):
        return re.search(r"(?<!\d)" + item + r"(?!\d)", text) is not None
    return re.search(r"(?<![A-Za-z])" + re.escape(item) + r"(?![A-Za-z])", text, re.I) \
        is not None


_MADE_WORD = re.compile(rf"(?<![A-Za-z])(?:{'|'.join(_SYL)}){{3,4}}(?![A-Za-z])", re.I)


def _named(text: str, want: list) -> set:
    """The numbers, or the made-up words, a text names."""
    if all(re.fullmatch(r"\d+", w) for w in want):
        return set(re.findall(r"(?<!\d)\d{7}(?!\d)", text))
    return {w.lower() for w in _MADE_WORD.findall(text)}


def _picked(text: str, want: list) -> str:
    """The text, or its last paragraph that names one when it repeats the long text ("" when
    that paragraph does too). A tally or a closing word beside the answer is no such list."""
    # (a number task's text holds 16 to 19 numbers, whatever its length)
    numbers = all(re.fullmatch(r"\d+", w) for w in want)
    limit = 7 if numbers else 5 * max(3, len(want))

    def many(t):
        return len(_named(t, want) - {w.lower() for w in want}) > limit
    if not want or not many(text):
        return text
    last = next((x for x in reversed(re.split(r"\n\s*\n", text)) if _named(x, want)), "")
    return "" if many(last) else last


def ruler_score(text: str, ref: dict) -> dict:
    """{score, got, total, wrong, detail}"""
    t = str(text or "")
    want = list(ref.get("want") or [])
    avoid = list(ref.get("avoid") or [])
    said = t if avoid else _picked(t, want)
    got = sum(1 for w in want if _found(said, w))
    wrong = sum(1 for w in avoid if _found(t, w))
    score = 100.0 * got / len(want) if want else 0.0
    if wrong:
        score /= 2.0
    det = f"found={got}/{len(want)}"
    if wrong:
        det += f" other_chain={wrong}"
    if said != t:
        det += " listed=many"
    if not t.strip():
        det += " why=nothing"
    return {"score": round(score, 1), "got": got, "total": len(want), "wrong": wrong,
            "detail": det}
