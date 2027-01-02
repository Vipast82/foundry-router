"""Places where a secret stands without a sign of its own: it is taken out only when it looks made,
and ordinary text stays as it is. And a text with JSON in it stays readable where it was."""
import base64
import json
import random
import re
import time

import pytest

from foundry_training.redact import RULES, Blank, Findings, Redactor

V = "Kx7pLm29" + "QrTz4Wn8"                 # made up
W = "Zq5tRb81" + "NmYc3Jd6"
MARK, KNOWN = "[REDACTED:secret]", "[REDACTED:known-secret]"
K = "12345678" + "90123456"


def clean(o, *known):
    return Redactor(known).obj(o)[0]


FORMS = [
    "login joe {}", "login joe '{}'", "$ login joe {}", "joe@box:~$ tool login joe {}", "auth login joe {}", "machine host login joe password {}",
    "net user joe {}", "net user joe {} /add", "net use z: //host/share /user:joe {}", "Set-Item env:TOKEN {}", "Set-Item Env:API_TOKEN '{}'",
    "Set-Item -Path env:MY_SECRET -Value {}", "Cookie: token\n{}\nnext: 1", "x = {{'Cookie': '{}'}}", "password = password\n  {}\nnext: 1",
]


@pytest.mark.parametrize("form", FORMS)
def test_a_value_without_a_sign_goes_when_it_looks_made(form):
    s = "first line\n" + form.format(V) + "\nlast line"
    want = "first line\n" + form.format(MARK) + "\nlast line"
    assert clean(s) == want and clean(want) == want
    for t in (json.dumps({"a": s}), json.dumps({"a": json.dumps({"b": s})})):
        out = json.loads(clean(t))["a"]
        assert (json.loads(out)["b"] if out[0] == "{" else out) == want


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("v", ["evening", "count12", "$Made2Name3Here4", "docs/Ab3Cd4Ef5Gh6", "Ab3Cd4Ef5Gh6.png", "req_011CYaB7xQ9Zk2",
                               "3f2a9c1b-1111-2222-3333-444455556666", "0123456789abcdef0123456789abcdef01234567", "v2Build3Fix4Run5",
                               "getA2B3C4D5(x)", "01HZXK3M9QZABC7DEF", "1200000"])
def test_any_other_word_stays(form, v):
    if "user:" in form and "/" in v or "Cookie'" in form and "(" in v:
        return
    s = form.format(v)
    assert clean(s) == s


@pytest.mark.parametrize("s", [
    "the login joe " + V + " is old", "login failed " + V, "login attempt " + V, "See login joe " + V + " in the log",
    "Cookie: token\nfixed the lamp", "token = token\n    return make(x)", '--password "type your own word here"',
    'set the token "Collect 100 more" now', '--token "a b"', "net user", "login --help"])
def test_a_sentence_stays(s):
    assert clean(s) == s


@pytest.mark.parametrize("head", ["--password ", "--api-token ", "--api_key=", "setx API_TOKEN ", "export API_TOKEN=", "Set-Item env:TOKEN "])
def test_several_words_in_quotes_go_as_one(head):
    for v in (f"{V} blue lamp {W}", f"blue lamp {V}", f"blue {V} lamp"):
        for q in "\"'":
            s = f"{head}{q}{v}{q} --next \"a b\""
            assert clean(s) == f'{head}{q}{MARK}{q} --next "a b"'
            assert json.loads(clean(json.dumps({"a": s})))["a"] == clean(s)


def test_the_texts_of_a_known_file_are_found_in_fields_apart():
    known = json.dumps({"user": "joe", "one": V, "two": W, "id": "3f2a9c1b-1111-2222-3333-444455556666"}, indent=1)
    part = f'"user": "joe", "pin": "{V}"'
    o = {"user": "joe", "a": [V, "b"], "c": f"it is {W} here", "id": "3f2a9c1b-1111-2222-3333-444455556666"}
    want = {**o, "a": [KNOWN, "b"], "c": f"it is {KNOWN} here"}
    assert clean(o, known) == want == json.loads(Blank([known])(json.dumps(o))[0])
    assert json.loads(Blank([part])(json.dumps({"user": "joe", "pin": V}))[0]) == {"user": "joe", "pin": KNOWN}
    assert Blank([known])(known) == (json.dumps(KNOWN), 1)                 # all of it, as one
    assert Blank([known])(json.dumps({"user": "joe", "id": o["id"]}))[1] == 0


@pytest.mark.parametrize("s", [
    '{"id": 1}\n{"id": K}\n\n{"id": [2, -K]}\n', 'x = {"id": K}', 'data: {"id": K}\r\n\r\ndata: [DONE]', "[12:00:01] [info] {\"id\": K}",
    'x = {"id": K, "b": "K"} # end'])
def test_json_lines_stay_readable(s):
    def read(t):
        """Every piece of JSON that stands in it."""
        out, i = [], 0
        while i < len(t):
            try:
                o, i = json.JSONDecoder().raw_decode(t, i) if t[i] in "{[" else (None, i + 1)
                out += [o] if o is not None else []
            except ValueError:
                i += 1
        return out
    s, shape = s.replace("K", K), lambda o: json.dumps(o).replace("-" + K, '"*"').replace(f'"{K}"', '"*"').replace(K, '"*"')
    want = [shape(o) for o in read(s)]
    assert any("*" in w for w in want)
    for out in (Blank([K])(s)[0], clean(s, K)):
        assert K not in out and [json.dumps(o).replace(f'"{KNOWN}"', '"*"') for o in read(out)] == want
        assert Blank([K])(out) == (out, 0)
    t = s.replace(K, "1234567")                    # without the secret nothing changes
    assert Blank([K])(t) == (t, 0) and clean(t, K) == t


@pytest.mark.parametrize("s", ["net.exe user joe {}", "net1 user joe {}", "net  user joe {}", "NET USER joe {}", "net use z: //host/share  /user:joe {}"])
def test_every_way_of_writing_that_command(s):
    assert clean(s.format(V)) == s.format(MARK)


def test_json_behind_much_text_on_its_line_stays_readable():
    one = '[x] {"id": ' + K + '} '
    for s, n in (("[x] " * 400 + '{"id": ' + K + "}", 1), (one * 400, 400), ('[x] {"t": "' + "a b " * 3000 + '", "id": ' + K + '} ', 1), ('"a { ' * 300 + one, 1)):
        for out in (Blank([K])(s)[0], clean(s, K)):
            assert out == s.replace(K, f'"{KNOWN}"') and out.count(f'"id": "{KNOWN}"}}') == n
            assert Blank([K])(out) == (out, 0) and clean(out, K) == out


NUMBERS = ['1.10', '1e400', '-1e400', '1E5', '0.10000000000000000555', '-0', '-0.0', '1e-7', '12345678901234567890123', 'true', 'null', 'NaN',
           r'"a\/b"', r'"\u0041"', '[1,2, 3]', '{ }', '[ ]', '""', r'"q\"1.10, \\"']


@pytest.mark.parametrize("layout", ['{"n": %s, "password": "VV", "z":%s}', '[ %s,{"api_key":"VV"} , %s]', '{\n\t"n" : %s,\n\t"t": "--token VV",\n\t"z": [%s]\n}\n',
                                    '{"VV": %s, "b": {"c": "VV", "d": [%s, "VV"]}}', ' {"password": ["VV", 1.50, {"x": "VV"}], "n": %s, "é": %s}'])
@pytest.mark.parametrize("known", [(), (V,)])
def test_all_else_in_a_text_of_json_stays_letter_for_letter(layout, known):
    if not known and '{"VV"' in layout:
        return                                     # nothing there says that it is one
    for x in NUMBERS:
        s = (layout % (x, x)).replace("VV", V)
        out = clean(s, *known)
        assert V not in out and re.sub(r"\[REDACTED:[a-z-]+\]", V, out) == s, x
        assert clean(out, *known) == out and repr(json.loads(out)).count("REDACTED") == s.count(V)
        deep = json.loads(clean(json.dumps({"a": s}), *known))["a"]          # one level further in
        assert deep == out


def test_one_word_that_is_a_secret_in_one_place_only():
    """Only the place that is cleaned changes, though the same word stands elsewhere; a number under such a name too."""
    s = '{"name": "blue-lamp", "password": "blue-lamp", "n": 1.10, "pin": {"password": 48151623}, "m": 48151623, "q": {"password": 7}}'
    out = clean(s)
    assert out == s.replace('"password": "blue-lamp"', f'"password": "{MARK}"').replace('"password": 48151623', f'"password": "{MARK}"')
    assert clean(out) == out
    assert clean({"password": [7, 1.5, 48151623]}) == {"password": [7, 1.5, MARK]}
    assert clean({"password": int("7" + K)}, K) == {"password": MARK} and clean({"password": 120}, "120345") == {"password": 120}


@pytest.mark.parametrize("gap", [0, 3000, 4070, 4090, 4096, 9000])
def test_json_that_is_longer_than_the_first_look(gap):
    """It is read whole, wherever the short piece that is read first ends."""
    for fill in (" " * gap, "9" * min(gap, 4000), '"' + "b" * gap + '"', '"' + "\\u00e9" * (gap // 6) + '"', "[" + "1," * (gap // 2) + "true]"):
        o = '{"a": ' + (fill if fill.strip() else fill + "1") + ', "api_key": "' + V + '", "n": ' + K + "}"
        for s in ("say " + o + " end", "{ " + o + " {\"x\": "):
            assert clean(s, K) == s.replace(V, MARK).replace(K, f'"{KNOWN}"')
            assert Blank([K])(s)[0] == s.replace(K, f'"{KNOWN}"')


def test_a_known_secret_in_signs_of_json_with_text_around_it():
    """No word there says that it is one."""
    v = "blue+lamp&Kx7pLm29"
    s = 'got {"x": "' + "".join(f"\\u{ord(c):04x}" for c in v) + '", "n": 1.10} end'
    assert clean(s, v) == 'got {"x": "' + KNOWN + '", "n": 1.10} end'
    assert clean(s) == s


def test_json_in_a_text_in_a_json_line_stays_readable():
    line = json.dumps({"a": "x = " + json.dumps({"n": -int(K), "t": "é"})})
    for out in (Blank([K])(line + "\n{}")[0], clean(line + "\n{}", K)):
        inner = json.loads(out.split("\n")[0])["a"]
        assert json.loads(inner[4:]) == {"n": KNOWN, "t": "é"}


@pytest.mark.parametrize("s", ['"[{', '["', "{", '{"a":', "login a ", '--token "a ', "= password\n",
                               '\\"[\\" ', '"a {', '{"k":[1,"', '\\"{\\"', '{"a":1,"a":2} ', '{"a": "'])
def test_no_text_takes_longer_than_its_length_asks_for(s):
    """4 times the length takes about 4 times as long, not 16 times; wide limits, for a busy machine."""
    def took(n):
        t, best = s * (n // len(s)) + K, 1e9
        for _ in range(2):
            a = time.perf_counter()
            Redactor([K]).text(t)
            Blank([K])(t)
            clean("token " + t, K)
            best = min(best, time.perf_counter() - a)
        return best
    small, big = took(20_000), took(80_000)
    assert big < 10 and big < 0.15 + small * 10, (small, big)


def test_a_text_in_pieces_is_cleaned_like_the_whole():
    rnd, parts = random.Random(5), [f.format(V) for f in FORMS] + ["a line", "token count 12", "x = 1", "password = password"]
    lines = [rnd.choice(parts) for _ in range(9000)]
    from foundry_training import redact
    s = "\n".join(lines) + "\n"
    assert len(redact._pieces(s)) > 1
    whole = Redactor().text(s)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(redact, "PIECE", 10 ** 9)
        assert Redactor().text(s) == whole


KEY_NAMES = ["PGP ", "ED25519 ", "ENCRYPTED ", "RSA ", ""]


def key_block(name):
    """A made-up one, put together here."""
    head = name + "PRIVATE " + "KEY" + (" BLOCK" if name == "PGP " else "") + "-----"
    return "-----BEGIN " + head + "\nComment: made up <joe@example.com> (a test)\n\n" + (V * 4 + "\n") * 3 + "=" + "aB1c\n-----END " + head


@pytest.mark.parametrize("name", KEY_NAMES)
def test_a_private_key_goes_from_its_beginning_to_its_end_whatever_its_name(name):
    from foundry_coordinator.memory.notes import find_secret
    from foundry_coordinator.projects.roblox.studio_import import secrets_in
    s = "before\n" + key_block(name) + "\nafter"
    want = "before\n[REDACTED:private-key]\nafter"
    assert clean(s) == want == clean(want)
    assert json.loads(clean(json.dumps({"a": s})))["a"] == want
    assert find_secret(s) and not find_secret(s.replace("PRIVATE", "PUBLIC").replace(V, "x"))
    assert secrets_in({"a.luau": s, "b.luau": "return 1"}) == [("a.luau", "private key")]


BEGIN, END = ("-----" + w + " RSA PRIVATE " + "KEY-----" for w in ("BEGIN", "END"))
KEY_MARK = "[REDACTED:private-key]"


def key_rows(seed, n=6, wide=64):
    """The rows of a made-up key: random bytes, the last row a short one."""
    rnd = random.Random(seed)
    t = base64.b64encode(bytes(rnd.randrange(256) for _ in range(wide * 3 // 4 * n + rnd.choice([1, 2, 5, 9, 31])))).decode()
    return [t[i:i + wide] for i in range(0, len(t), wide)]


WAYS = {
    "plain": lambda r: "\n".join(r),
    "line ends of Windows": lambda r: "\r\n".join(r),
    "JSON": lambda r: json.dumps({"a": "\n".join(r)}),
    "JSON in JSON": lambda r: json.dumps({"a": json.dumps({"b": "\n".join(r), "c": 1})}),
    "JSON with text around it": lambda r: "got " + json.dumps({"a": "\n".join(r)}) + " back",
    "text in JSON in text": lambda r: 'got {"a": ' + json.dumps("say " + json.dumps("\n".join(r)) + ".") + ", and more",
    "slashes of JSON": lambda r: 'got "' + "\\n".join(r).replace("/", "\\/") + '" back',
    "strings of a program": lambda r: "K = (" + "\n     ".join(f'"{x}\\n"' for x in r) + ")",
    "strings with +": lambda r: "K = " + " +\n    ".join(f"'{x}\\n'" for x in r) + ";",
    "a list": lambda r: "K = [\n" + "".join(f"    b'{x}',\n" for x in r) + "]",
    "a long string": lambda r: 'K = """' + "\n".join(r) + '"""',
    "a string with \\": lambda r: 'K = "' + "\\n\\\n".join(r) + '"',
    "line numbers": lambda r: "\n".join(f"{n:>6}\t{x}" for n, x in enumerate(r, 97)),
    "line numbers in JSON": lambda r: "got " + json.dumps("\n".join(f"{n}\t{x}" for n, x in enumerate(r, 97))) + " back",
    "line numbers with a colon": lambda r: "\n".join(f"{n}: {x}" for n, x in enumerate(r, 7)),
    "line numbers with a bar": lambda r: "\n".join(f" {n} | {x}" for n, x in enumerate(r, 7)),
    "a search": lambda r: "\n".join(f"a/b-c.pem:{n}:{x}" for n, x in enumerate(r, 7)),
    "lines around a find": lambda r: "\n".join(f"a/b.pem-{n}-{x}" for n, x in enumerate(r, 7)),
    "a diff, new": lambda r: "\n".join("+" + x for x in r),
    "a diff, old": lambda r: "\n".join("-" + x for x in r),
    "a diff of YAML": lambda r: "\n".join("+      " + x for x in r),
    "YAML": lambda r: "key: |\n" + "\n".join("    " + x for x in r),
    "a comment #": lambda r: "\n".join("# " + x for x in r),
    "a comment //": lambda r: "\n".join("  // " + x for x in r),
    "a comment *": lambda r: "\n".join(" * " + x for x in r),
    "a quote": lambda r: "\n".join("> " + x for x in r),
    "one line": lambda r: " ".join(r),
    "a log": lambda r: "\n".join(f"2027-01-01 10:00:{n:02} INFO [main] {x}" for n, x in enumerate(r, 7)),
    "empty lines": lambda r: "\n\n".join(r),
}


@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize("way", WAYS)
def test_a_key_goes_whole_in_any_dress(way, seed):
    rows = key_rows(seed, wide=(64, 76, 64, 70)[seed])
    heads = ["Proc-Type: 4,ENCRYPTED", "DEK-Info: AES-128-CBC,0A1B2C3D4E5F60718293A4B5C6D7E8F9", ""] if seed == 2 and way not in ("a log", "one line") else []
    s = WAYS[way]([BEGIN, *heads, *rows, END])
    once = clean(s)
    assert KEY_MARK in once and "BEGIN" not in once and "END " not in once and "DEK" not in once, once
    assert not [x for x in rows if x in once or x.replace("/", "\\/") in once], once
    assert once.count(KEY_MARK) == 1 or way == "a log", once
    assert clean(once) == once


@pytest.mark.parametrize("way", [w for w in WAYS if w != "a log"])
def test_a_key_that_lost_its_end_goes_and_what_follows_stays(way):
    rows = key_rows(5)
    s = WAYS[way]([BEGIN, *rows])
    once = clean(s + "\n\nAnd then the server was started, as the log says (twice).\n")
    assert not [x for x in rows if x in once or x.replace("/", "\\/") in once], once
    assert once.endswith("\n\nAnd then the server was started, as the log says (twice).\n") and clean(once) == once


def test_a_key_that_lost_its_beginning_goes():
    rows = key_rows(6)
    for s in ("\n".join([*rows, END]), "\\n".join([*rows, END]), "\n".join("    " + x for x in [*rows, END]),
              "\n".join(f"{n}\t{x}" for n, x in enumerate([*rows, END], 30)), "\n".join("+" + x for x in [*rows, END])):
        once = clean("as said before:\n" + s + "\nafter")
        assert once.startswith("as said before:\n") and once.endswith(KEY_MARK + "\nafter") and once.count(KEY_MARK) == 1
        assert not [x for x in rows if x in once] and clean(once) == once


CODE = [
    "".join(f"\ndef step_{n}(a, b):\n    # adds {n} to both\n    return [a + {n}, b + {n}]\n" for n in range(150)),
    "\nimport re\n\nclass Reader:\n    def __init__(self):\n        self.rows = []\n\n    def go(self):\n        pass\n",
    "` to the line\n   `", '", "', "'), re.compile(r'", " and ends with ", "\n- apples\n- pears\n- milk\n",
    "\nThe first line says what follows.\n\nThe second one is longer, and it names docs/plans/NEXT_STEPS.md and a commit, "
    "0123456789abcdef0123456789abcdef01234567.\n",
    "\nlocal Players = game:GetService(\"Players\")\nfor i = 1, 10 do\n\tprint(i)\nend\n",
    "\nPackages/\nServerPackages/\nDevPackages/\n\n# what Rojo made\nbuild/\n",
    "\ndef keep(path):\n    os.makedirs(os.path.dirname(path), exist_ok=True)\n    m.program('tool', 'C:/Users/u/AppData/Roaming/npm/tool.cmd')\n"
    "    PlayerScriptsUseInputActionSystem = CollisionGroupId/SetPartCollisionGroup\n",
    "\nread\nwrite\nrename\n", '"}, {"b": [1, 2, 3], "text": "keep this, it is only here"}, {"c": "',
]


@pytest.mark.parametrize("n", range(len(CODE)))
def test_text_between_two_marks_stays_letter_for_letter(n):
    s = "first = '" + BEGIN + CODE[n] + END + "'\nlast\n"
    once = clean(s)
    assert once == "first = '" + KEY_MARK + CODE[n] + KEY_MARK + "'\nlast\n" == clean(once)


def test_a_key_in_the_middle_of_a_program_goes_and_the_program_stays():
    rows = key_rows(8)
    code = "def a(x):\n    return x + 1\n"
    once = clean("\n".join([BEGIN, *rows, "", code, *rows, code, END, "z = 1"]))
    assert once == "\n".join([KEY_MARK, "", code, KEY_MARK, code, KEY_MARK, "z = 1"]) == clean(once)


LOGS = ["2027-01-01 10:00:{:02} INFO [main] ", "2027-01-01T10:00:{:02}.1234567Z ", "[10:00:{:02}] app | "]


@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("front", LOGS)
def test_a_key_with_headers_in_a_log_that_lost_its_end_goes(front, seed):
    rows = key_rows(seed)
    for begin, heads in ((BEGIN, ["Proc-Type: 4,ENCRYPTED", "DEK-Info: AES-128-CBC,0A1B2C3D", ""]),
                         (key_block("PGP ").split("\n")[0], ["Version: made up 1.0", ""])):
        s = "\n".join(front.format(n) + x for n, x in enumerate([begin, *heads, *rows, "the server was started (twice)"]))
        once = clean(s)
        assert KEY_MARK in once and not [x for x in rows if x in once], once
        assert once.endswith("the server was started (twice)") and clean(once) == once


@pytest.mark.parametrize("total", ["=a/b+", "=+b1C", "=/+/+", "=aB1c", "=ABCD"])
@pytest.mark.parametrize("seed", range(6))
def test_the_sum_of_a_block_that_lost_its_beginning_goes_with_it(total, seed):
    rows = key_rows(seed)
    lines = [*rows, total, key_block("PGP ").split("\n")[-1]]
    for s in ("\n".join(lines), "\n".join("+" + x for x in lines), "\n".join("-" + x for x in lines),
              "\n".join(f"{n}: {x}" for n, x in enumerate(lines, 9)), "\n".join("    " + x for x in lines)):
        once = clean("as said before:\n" + s + "\nafter")
        assert once.startswith("as said before:\n") and once.endswith(KEY_MARK + "\nafter"), once
        assert total not in once and not [x for x in rows if x in once] and clean(once) == once, once


@pytest.mark.parametrize("front,behind", [("<line>", "</line>"), ("", "<br>"), ("a,", ",ok"), ("echo '", "' >> key.pem"), ("", "\x1b[0m")])
def test_the_last_row_goes_with_something_behind_each_row(front, behind):
    for seed in range(20):
        rows = key_rows(seed)
        once = clean("\n".join(front + x + behind for x in [BEGIN, *rows, END]) + "\n" + front + "all good (twice)" + behind)
        assert not [x for x in rows if x in once], once
        assert once.endswith("\n" + front + "all good (twice)" + behind) and clean(once) == once


def test_what_follows_a_mark_alone_stays():
    for after in ("\n\n## Notes\n\nThe first line.\n", "` is how it begins.", '", "b": 1}', "\nread\nwrite\n", ""):
        assert clean("see " + BEGIN + after) == "see " + KEY_MARK + after
        assert clean("see" + after + END) == "see" + after + END


@pytest.mark.parametrize("row", ["QUJD", "x\n", "MIIE ", '"\\n"\n', "\\", "\\\\n", "a/", "1\t", "+ ", "12:12:", "key = 'QUJD' ", "Comment: x\n"])
def test_many_marks_and_rows_take_as_long_as_their_length_asks_for(row):
    def took(n):
        rows = row * (n // len(row))
        t = time.perf_counter()
        for s in (BEGIN + "\n" + rows, rows + END, (BEGIN + row * 9) * (n // 99), (row * 9 + END) * (n // 99), BEGIN + rows[:19000] + END):
            Redactor._keys(s, "$", Findings())
        return time.perf_counter() - t
    took(1000)
    assert took(200000) < 1 + 9 * max(took(50000), 0.02)


def test_the_number_of_the_rules_went_up_with_them():
    assert RULES == 2
