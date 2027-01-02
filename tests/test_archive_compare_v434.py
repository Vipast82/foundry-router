"""The check of a cleaned line of the training archive: only what stands at a mark may be gone, within
what its kind allows. Every damage made on purpose is refused, every right cleaning passes."""
import base64
import json

import pytest

from foundry_router import archive_compare as C
from foundry_router.archive_compare import Compare
from foundry_router.training_vault import line_of
from foundry_training.redact import Blank, Redactor
from tests import test_cleaning_forms_v429 as F, test_cleaning_rare_forms_v429n as R

KNOWN = ["Kn0wn-s3cret-of-mine-77", "12345678901234", "two lines\nof a s3cret", 'a "q" s3cret']
RED = Redactor(KNOWN)
CHECK = Compare(Blank(set(KNOWN)).forms)
SECRET, MARK = "Ab3xQ9zK7mP2vT5w", "[REDACTED:secret]"
JWT = "eyJhbGciOiJIUzI1NiJ9." + "aB3x" * 500 + "." + "Zz9y" * 12


def line(row) -> str:
    return line_of({"table": "t", "row": row})


def cleaned(row) -> str:
    return line_of(RED.obj(json.loads(line(row)))[0])


TEXT = f"first line\npassword={SECRET} and more\nthird line"
GOOD = f"first line\npassword={MARK} and more\nthird line"
LOG = "x" * 30 + "\n" + "\n".join(f"step {i} went well and took {i} seconds" for i in range(9))
DAMAGE = {
    "the end cut off": (TEXT, GOOD[:-5]),
    "the beginning cut off": (TEXT, GOOD[3:]),
    "a line gone": (TEXT, GOOD.replace("\nthird line", "")),
    "two lines exchanged": ("a\nb\n" + TEXT, "b\na\n" + GOOD),
    "a digit changed": (TEXT + " 41", GOOD + " 42"),
    "a mark with nothing before it": ("abc", "ab" + MARK + "c"),
    "a mark for no letter at the end": ("abc", "abc" + MARK),
    "all of a text a mark": (LOG, MARK),
    "a gap over a line end": ("password=abcdefgh\nnext line", "password=" + MARK + " line"),
    "a gap over a written line end": ("say password=abcdefgh\\nnext line", "say password=" + MARK + " line"),
    "a gap over a quote": ('a password="abc" b="c" d', "a password=" + MARK + " d"),
    "nine blanks": ("password=a b c d e f g h i j end", "password=" + MARK + "end"),
    "401 letters with a blank": ("password=" + "a" * 200 + " " + "b" * 200 + "\nx", "password=" + MARK + "\nx"),
    "8,001 letters": ("token=" + "a" * 8001 + "\nx", "token=" + MARK + "\nx"),
    "a mark of another place": (f"{SECRET} a {SECRET} b", f"{MARK} b {MARK} a"),
    "an old mark gone": ("a [REDACTED:jwt] b", "a  b"),
    "a mark instead of more than the old one": ("a [REDACTED:jwt] b c", "a [REDACTED:jwt] c"),
    "too deep": ({"a": [1, 2]}, "[REDACTED:nested-too-deep]"),
    "too deep, a text": ("abc", "[REDACTED:nested-too-deep]"),
    "a list shorter": ([1, 2, 3], [1, 2]),
    "a list longer": ([1, 2], [1, 2, 2]),
    "two of a list exchanged": ([1, 2], [2, 1]),
    "a number changed": (1.5, 1.50001),
    "a number written in another way": (100, 1e2),
    "a number a text": (5, "5"),
    "a text a number": ("5", 5),
    "true a mark": (True, MARK),
    "null a mark": (None, MARK),
    "false": (False, 0),
    "an object a mark": ({"a": 1}, MARK),
    "a list a mark": (["a"], MARK),
    "a field gone": ({"a": "b", "secret": "x"}, {"a": "b"}),
    "a field added": ({"a": "b"}, {"a": "b", "c": "d"}),
    "a field with another name": ({"a": "b"}, {"c": "b"}),
    "values of two fields exchanged": ({"a": "1x", "b": "2x"}, {"a": "2x", "b": "1x"}),
    "a letter of packed bytes": ({"$b64": "AAAA"}, {"$b64": "AAAB"}),
    "packed bytes a mark": ({"$b64": "AAAA"}, {"$b64": MARK}),
    "JSON in a text: a field gone": ('{"password": "x", "b": [1, 2], "c": "abcd"}', '{"password": "%s"}' % MARK),
    "JSON in a text: fields swallowed": ('{"a": "b", "c": "d"}', '{"a": "%s"}' % MARK),
    "JSON in a text: none any more": ('{"a": "bcd", "c": 1}', '{"a": %s, "c": 1}' % MARK),
    "JSON in a text: a mark over it all": ('{"a": "bcd"}', MARK),
    "JSON in JSON: a number changed": (json.dumps({"a": json.dumps({"b": 1, "c": SECRET})}),
                                       json.dumps({"a": json.dumps({"b": 2, "c": MARK})})),
    "code between the lines of a key": (
        "\n".join([R.BEGIN, *R.key_rows(1)[:3], "def main(): return the same old thing", *R.key_rows(1)[3:], R.END]),
        "[REDACTED:private-key]"),
    "words behind a key": ("\n".join([R.BEGIN, *R.key_rows(1), R.END, "and then we went on with the work"]),
                           "[REDACTED:private-key]"),
    "a list of short words as a key": ("\n".join(["BEGIN", *["word"] * 9, "END"]), "[REDACTED:private-key]"),
    "a header that swallowed the next line": ("Cookie: a=b; c=d e f g h i j k l m\nHost: x", "Cookie: [REDACTED:auth-header]x"),
}


@pytest.mark.parametrize("name", DAMAGE)
def test_damage_is_refused(name):
    old, new = DAMAGE[name]
    for wrap in (lambda v: {"a": v}, lambda v: {"b": 1, "x": [{"a": v}]}):
        assert CHECK.doubt(line(wrap(old)), line(wrap(new))), name
    assert not CHECK.doubt(line({"a": old}), line({"a": old}))


def test_what_is_right_passes():
    for name, (old, new) in {
        "a text": (TEXT, GOOD), "the whole text": (SECRET, MARK), "400 letters": ("x=" + "a b" + "c" * 397, "x=" + MARK),
        "8,000 letters": ("x=" + "a" * 8000 + "\ny", "x=" + MARK + "\ny"),
        "a known secret over two lines": ("say two lines\nof a s3cret now", "say [REDACTED:known-secret] now"),
        "a known secret with quotes": ('say a "q" s3cret now', "say [REDACTED:known-secret] now"),
        "two marks side by side": ("ab cd", MARK + MARK), "a number": (12345678901234, "[REDACTED:known-secret]"),
        "a number in a text": ('say {"a": 12345678901234, "b": 1} now', 'say {"a": "[REDACTED:known-secret]", "b": 1} now'),
        "a number in JSON in a text": ('say {\\"a\\": 12345678901234} now', 'say {\\"a\\": \\"[REDACTED:known-secret]\\"} now'),
        "an old mark of another kind": ("a [REDACTED:jwt] b", "a [REDACTED:secret] b"),
        "a header's long value": ("Cookie: " + "a=b9Xk; " * 300 + "\nHost: x", "Cookie: [REDACTED:auth-header]\nHost: x"),
        "a name": ({"Kn0wn-s3cret-of-mine-77": 1, "b": 2}, {"[REDACTED:known-secret]": 1, "b": 2}),
        "two names": ({"Kn0wn-s3cret-of-mine-77": 1, "12345678901234": 2}, {"[REDACTED:known-secret]": 1, "[REDACTED:known-secret] 2": 2}),
        "JSON written in another way": ('{"b":1,  "a": "%s"}' % SECRET, '{"a": "%s", "b": 1}' % MARK),
    }.items():
        assert CHECK.doubt(line({"a": old}), line({"a": new})) == "", name


def test_what_the_cleaning_does_passes():
    """Each form of the cleaning's own tests, alone, between other lines, and in JSON."""
    seen, doubts = 0, []
    texts = [*F.FORMS, *(f.format(F.V) for f in R.FORMS), JWT, "Cookie: " + "a=b9Xk; " * 110, *KNOWN]
    for f in R.WAYS.values():
        texts += [f([R.BEGIN, *R.key_rows(2), R.END]), f([R.BEGIN, *R.key_rows(3)])]
    for t in texts:
        for row in ({"a": t}, {"a": f"before\n{t}\nafter it"}, {"a": json.dumps({"x": t, "b": 1})}):
            new = cleaned(row)
            seen += new != line(row)
            why = CHECK.doubt(line(row), new)
            if why:
                doubts.append((why, t[:80]))
    assert seen > 300 and doubts == []


def test_it_tells_where_a_mark_is_and_never_what_was_there():
    c = Compare()
    row = {"arguments": f"password={SECRET}", "n": [f"a {SECRET} [REDACTED:jwt]"]}
    assert c.doubt(line(row), line({"arguments": f"password={MARK}", "n": [f"a {MARK} [REDACTED:jwt]"]})) == ""
    assert sorted(c.marks) == [("arguments", "secret"), ("n", "secret")]
    for name, (old, new) in DAMAGE.items():
        why = CHECK.doubt(line({"a": old}), line({"a": new}))
        assert why and len(why) < 60 and SECRET not in why and "password" not in why, name


@pytest.mark.parametrize("sign", ["[", '{"a":', '["x",', '[{"a":'])
def test_how_deep_a_text_may_be_is_the_same_on_every_system(monkeypatch, sign):
    """The reader of JSON gives up at another depth on each system: nothing that deep ever reaches it."""
    real, seen = json.loads, []
    monkeypatch.setattr(C.json, "loads", lambda s, **k: (seen.append(s), real(s, **k))[1])
    per = sign.count("[") + sign.count("{")
    for n in (C.DEEP - 1, C.DEEP, C.DEEP + 1, 300, 990, 1000, 1500, 2500, 2999, 3000, 3500, 5000, 9990, 10_000, 15_000, 60_000):
        old, new = sign * (n // per), sign * (n // per) + MARK
        seen.clear()
        deep = n // per * per
        want = "too deep" if deep + 1 > C.DEEP else ""            # the mark begins with a bracket, too
        assert CHECK.doubt(line({"a": old + SECRET}), line({"a": new})) == want, n
        assert not [x for x in seen if x.startswith(sign) and C._deep(x)] and (deep <= C.DEEP or len(seen) <= 2), n
        assert CHECK.doubt(old, old) == ("too deep" if deep > C.DEEP else "a line is not JSON"), n


def test_a_text_that_only_begins_like_json_is_any_other_text():
    for first in ("[vite] building", "[12:04:01] start", '{"a": 1} and then', "[]", '["x"] said'):
        old = first + "".join(f"\n\x1b[32mline {i}\x1b[" for i in range(200)) + f"\npassword={SECRET} and more"
        assert CHECK.doubt(line({"a": old}), line({"a": old.replace(SECRET, MARK)})) == "", first
        assert CHECK.doubt(line({"a": old}), line({"a": old.replace("line 7", "line 8").replace(SECRET, MARK)})), first


def test_names_that_became_marks_inside_each_other_take_no_longer_than_allowed():
    import time

    def nested(n, name, v):
        o = v
        for i in range(n):
            o = {name if isinstance(name, str) else name(i): o, "k": i}
        return o
    for n in (1, 3, 8):
        assert CHECK.doubt(line(nested(n, SECRET, 1)), line(nested(n, MARK, 1))) == "", n
    t0 = time.process_time()
    for n in (30, 50):
        assert CHECK.doubt(line(nested(n, SECRET, TEXT)), line(nested(n, MARK, GOOD))) == "too much work"
    wide = {f"{SECRET}{i}": TEXT * 50 for i in range(40)}
    CHECK.doubt(line(wide), line({f"{MARK} {i}": GOOD * 50 for i in range(40)}))
    assert time.process_time() - t0 < 60
    assert CHECK.doubt(line({"a": TEXT}), line({"a": GOOD})) == ""          # and the next line begins anew


def test_brackets_in_quotes_and_closed_ones_are_not_deep():
    for s in ('["' + "[" * 9000 + '"]', "[" + "[]," * 9000 + "1]", '["\\"' + "[" * 500 + '\\\\", 1]', '"' + "{" * 9000):
        assert not C._deep(s)
    assert C._deep('["a", ' * (C.DEEP + 1)) and C._deep("[" * (C.DEEP + 1) + '"')
    import time
    t0 = time.process_time()
    for s in ('\\"' * 400_000, '"' * 400_001, '"a\\' * 200_000, "[]" * 400_000):
        C._deep(s)
    assert time.process_time() - t0 < 10


def test_no_text_keeps_it_busy():
    import time
    t0 = time.process_time()
    for old, new in (("ab" * 200_000, ("a" + MARK) * 20_000), ("a" * 400_000, MARK * 30_000),
                     ("[" * 5000, "[" * 4999 + MARK), (json.dumps("x" * 10) * 20_000, MARK + '"' + MARK)):
        assert CHECK.doubt(line({"a": old}), line({"a": new}))
    deep = []
    for _ in range(3000):
        deep = [deep]
    assert Compare().doubt("[" * 90_000, "[" * 90_000)
    assert time.process_time() - t0 < 20
    big = base64.b64encode(bytes(range(256)) * 4000).decode()
    assert CHECK.doubt(line({"$b64": big, "a": TEXT}), line({"$b64": big, "a": GOOD})) == ""
