"""What the cleaning takes out of a text and what it leaves: a cleaned text stays valid at every
depth of JSON inside JSON, a second pass changes nothing, ordinary data and code stay readable, and
no text takes longer than its length asks for. Every secret here is made up."""
import json
import random
import time

import pytest

from foundry_training.redact import Redactor, scan

V = "Ab3xQ9zK7mP2" + "vT5w"           # made up, in two pieces
W = "q7" + "Rz"                        # a short one
K = "test-" + "key-1"
ODD = ('pa"ss\\wo' + ',rd "7x', 'a"b' + '\\"c\\\\', "ends with " + "\\")
PAGE = "a1b2c3" + "d4e5"


def deep(o, n):
    for _ in range(n):
        o = json.dumps(o)
    return o


def clean(s, *known):
    return Redactor(known).obj({"x": s})[0]["x"]


NESTED = [
    {"api_key": K}, {"api_key": ODD[0]}, {"password": ODD[1]}, {"password": ODD[2]},
    {"body": '{"api_key": "' + K + '"}'}, {"code": 'body = "{\\"api_key\\": \\"' + V + '\\"}"\nprint(body)'},
    {"t": f"GAME_TOKEN={V}\nnext = 1"}, {"t": f"password: '{V} x' # \"why\""}, {"t": f'x = {{"token": "{V}"}}, "b"'},
    {"h": {"Authorization": "Bearer " + V}}, {"t": f"curl -H 'X-Api-Key: {V}' \"https://example.com\""},
    {"t": f'_|WARNING:-DO-NOT-SHARE-THIS.--{V}" and more'}, {"t": "password=\\n" + V},
    {"t": "password =\\", "n": {"password": 48151623, "fnd_key": "fnd_" + V * 2}}, {"t": f"a\nfnd_{V}{V}\nnpm_{V * 3}\nnina" + "@fruit.zz"},
]


@pytest.mark.parametrize("o", NESTED, ids=range(len(NESTED)))
@pytest.mark.parametrize("text", [False, True])
def test_a_cleaned_text_stays_valid_at_every_depth_and_a_second_pass_changes_nothing(o, text):
    for n in range(1, 5):
        s = deep(o, n)
        s = "the call was " + s + " and more" if text else s
        once = clean(s)
        assert clean(once) == once and clean(clean(once)) == once and scan(once).items == [], (n, once)
        assert V not in once and "test-key-1" not in once and "REDACTED" in once, (n, once)
        t = once[len("the call was "):-len(" and more")] if text else once
        for _ in range(n):
            t = json.loads(t)
        assert isinstance(t, dict) and t.keys() == o.keys()
        if "code" in t:                                     # the program inside is whole as well
            assert json.loads(json.loads(t["code"].split("\n")[0][7:])) == {"api_key": "[REDACTED:secret]"}


LINES = [
    'x = {"passwords": ["%s", "%s"]}' % (V, V), 'HTTP 200\n{"tokens": "%s"}' % V,
    '{"a": 1}\n{"credentials": {"u": "%s"}}\n{"b": 2}' % V, deep({"passwords": [V, V]}, 2), "say " + deep({"tokens": V}, 2) + " end",
    "tokens: [%s]" % V, "passwords: '%s'" % V, "password := %s" % V, "'password' => '%s'" % V, "curl -ujoe:%s https://example.com" % V]


@pytest.mark.parametrize("s", LINES, ids=range(len(LINES)))
def test_json_inside_another_text_and_names_of_more_than_one(s):
    once = clean(s)
    assert V not in once and "REDACTED" in once and clean(once) == once
    assert clean(s.replace("\n", "\r\n")) == once.replace("\n", "\r\n")


def test_the_text_around_json_keeps_its_lines_and_ordinary_names_of_more_than_one_stay():
    code = 'k = {"name": "x",\n     "api_key": "%s",  # why\n     "n": 1}\n' % V
    assert clean(code) == code.replace(V, "[REDACTED:secret]")
    data = 'k = {"name": "x",\n     "secrets": ["%s"],\n     "n": 1}\nend' % V
    assert clean(data) == data.replace(V, "[REDACTED:secret]")
    for s in ("secrets: inherit", "tokens: 12k/200k used", "max_tokens: 4096, tokens = tokenizer.encode(text1)",
              'x {"usage": {"tokens": 12345}} tokens=abc', "const tokens = theme.colors2", "password => validate(password)"):
        assert clean(s) == s


def test_nesting_of_any_depth_raises_nothing():
    o = {}
    for _ in range(4000):
        o = {"password": o}
    assert Redactor().obj(o)[0] == "[REDACTED:nested-too-deep]"
    s = '{"a":' * 3000 + '{"password": "%s"}' % V + "}" * 3000
    assert V not in clean(s) and V not in clean("x " + s)


def test_many_texts_of_any_make_stay_valid():
    rnd = random.Random(7)
    bits = ["password", "token", '"api_key"', "secret", ": ", "=", "= '", '"', "'", "\\", "\n", " ", ",", "{", "}", V, W,
            "Cookie: a=" + V, "--token ", "GAME_KEY=", "Bearer ", "https://joe:", "@example.com", "x", "| ", "<password>",
            "</password>", 'f("token", "', "- ", "tokens:\n", "password: |\n  ", "-----BEGIN PRIVATE " + "KEY-----\n"]
    for i in range(1500):
        o = {"a": "".join(rnd.choice(bits) for _ in range(rnd.randint(2, 14))), "b": "it's"}
        for n in (1, 2, 3):
            s = "say " + deep(o, n)
            once = clean(s)
            t = once[4:]
            try:
                for _ in range(n):
                    t = json.loads(t)
            except ValueError as e:
                raise AssertionError((i, n, str(e), s, once)) from None
            assert t.keys() == o.keys() and t["b"] == "it's", (i, n, s)
            assert clean(once) == once, (i, n, s, once)


FORMS = [
    f"X-Foundry-Key: {V}", f"curl -H 'x-foundry-key: {V}' https://example.com", f"curl -H 'Cookie: session={V}' u",
    f"curl -b 'sid={V}' u", f'x {{"Cookie": "sid={V}"}} y', f"< set-cookie: sid={V}; Path=/", f"curl -H 'Authorization: {V}' u",
    f'os.environ["DB_PASSWORD"] = "{V}"', f'setenv("API_TOKEN", "{V}")', f'store:SetAsync("token", "{V}")',
    f'h = {{["x-api-key"] = "{V}"}}', f'setx API_KEY "{V}"', f"X_KEY={V}", f"setx api_key {V}", f"set -x API_TOKEN {V}",
    f"db_pass={V}", f"tool --pass {V}", f"mysql -u joe -p{V} db", f"sshpass -p {V} ssh joe", f"docker login -u joe -p {V}",
    f"ConvertTo-SecureString '{V}' -AsPlainText", f"New-Object PSCredential('joe','{V}')", f"Name=a;AccountKey={V}",
    f"password = one two {V}", f"DB_PASSWORD={W}'{V};ef", f"https://joe:p@{V}@example.com/x", f"ssh://joe:ab/{V}@example.com",
    f"password: |\n  {V}\nnext: 1", f"credentials: {V}", f"passcode: {V}", f"tokens:\n  - {V}\n  - {V}x\nnext: 1",
    "glpat-" + V + V, "hf_" + V + V, "npm_" + V + V + V, "sk_" + "live_" + V + V, "AGE-SECRET-" + "KEY-1" + V.upper() * 3,
    "ya29." + V + V, "https://discord.com/api/webhooks/123456789/" + V + V, "https://hooks.slack.com/services/T0/B0/" + V + V,
    "-----BEGIN PGP PRIVATE " + f"KEY BLOCK-----\nVersion: x\n\n{V}{V}\n=ab\n-----END PGP PRIVATE " + "KEY BLOCK-----",
    f"lost\n{V}{V}{V}{V}\n{V}{V}{V}{V}\n{V}==\n-----END RSA PRIVATE " + "KEY-----", f"<password>{V}</password>",
    f"**Password:** {V}", f"| password | {V} |", f"Passwort: {V}", f"The password:\n  {V}",
]


@pytest.mark.parametrize("s", FORMS, ids=range(len(FORMS)))
def test_a_secret_in_a_plain_text_is_taken_out(s):
    for t in (s, "before\n" + s + "\nafter words"):
        once = clean(t)
        assert V not in once and V.upper() not in once and "REDACTED" in once, once
        assert clean(once) == once
        assert "after words" in once or t is s


@pytest.mark.parametrize("o", [
    {"element": "Password", "text": V}, {"name": "DB_PASSWORD", "value": V}, {"credentials": {"x": V}}, {"passwords": [V]},
    {"password": [V]}, {"user": "joe", "pass": V}, {"passcode": V}, ["--token", V], {"Cookie": "sid=" + V}, {"x-api-key": V},
    {"credentials": {"password": "plain-words"}}, {"dbpassword": "plain-words"}, {"a": {"apiKey": V}}, {"fnd_" + V * 2: 1},
], ids=str)
def test_a_call_kept_as_a_text_is_cleaned_like_the_call(o):
    for x in (o, json.dumps(o), json.dumps(o, indent=2), json.dumps({"arguments": json.dumps(o)})):
        s = json.dumps(clean(x))
        assert V not in s and "plain-words" not in s, s
    t = clean(json.dumps(o, indent=2))
    assert "\n" in t and json.loads(t) is not None


NAMES = [
    "x-api-key : token:\n@", "x-api-key : aaaaaaaaaaaa token:\n   @", "x-api-key : aaaaaaaaaaaa api_key\n = '@'",
    "Cookie: a=bbbbbbbb; c=cccccccc password:\n  @", "x-api-key : aaaaaaaaaaaa Authorization:\n Basic @",
    "x-api-key: aaaaaaaaaaaa token: |\n  @", 'x-api-key: aaaaaaaaaaaa "token":\n  "@"', "Bearer\nAuthorization: Basic @",
    "bearer foundry-internal = @", ".ROBLOSECURITY =\n  x-api-key : @", ".ROBLOSECURITY =\n token:\n   @",
    ".ROBLOSECURITY =\npassword: @", "token: password: @", "token: api_key = @", "api_key:\n  password: @",
    "token: |\n  password: @", "API_TOKEN: DB_PASSWORD: @", "--token password: @", "setx API_TOKEN password: @",
    "curl -u me:password: @", "cookie: token=password: @", "go: cookie: token=password: @", "Authorization: Basic\n @", "x-api-key: aaaaaaaaaaaa\r\ntoken:\r\n @",
    "tokens:\n - @\n - @x;\n - @y # the third", "x-api-key : aaaaaaaaaaaa Authorization: Basic\n @", "adminpass: @", "Cookie: @",
    "Cookie:\n  @", "a\nset-cookie:\r\n@; Path=/", "tool --api_key @", "tool --client_secret @ -x"]


@pytest.mark.parametrize("s", NAMES, ids=range(len(NAMES)))
def test_the_name_of_a_field_is_never_taken_for_the_value_before_it(s, monkeypatch):
    """The name stays, the value behind it is taken out; the same in a text that is read in pieces."""
    from foundry_training import redact
    s = s.replace("@", "abcdef" + "123456")
    got = clean(s)
    assert "abcdef" not in got and clean(got) == got
    assert [n for n in ("api_key", "token:", "password:", "Authorization:") if n in s and n not in got] in (
        [], ["password:"] if "token=password" in s else [])                        # the names stay readable
    for size in (10, 60):
        monkeypatch.setattr(redact, "PIECE", size)
        assert clean(s) == got


@pytest.mark.parametrize("seed", range(6, 30))
def test_names_and_values_in_any_order_are_the_same_in_pieces(monkeypatch, seed):
    from foundry_training import redact
    rnd = random.Random(seed)
    s = "".join(rnd.choice(NAMES + LINES).replace("@", "abcdef" + "123456") + rnd.choice(["\n", "\n\n", "\n  ", ";\n"]) for _ in range(120))
    got = []
    for size in (10 ** 9, 60):
        monkeypatch.setattr(redact, "PIECE", size)
        f = redact.Findings()
        got.append((Redactor().obj({"x": s}, f=f)[0]["x"], f.kinds()))
    assert got[0] == got[1] and "abcdef" not in got[0][0] and V not in got[0][0]


MARK = "[REDACTED:auth-" + "header]"


@pytest.mark.parametrize("s", ["x-api-key : %s %s", "Authorization: %s   %s and more", "Cookie: %s\n%s", "x-api-key: %s\n = '%s'"])
def test_a_value_right_behind_the_mark_of_a_header_goes_too(s):
    """On its line; what stands on the next line is only counted."""
    from foundry_training.redact import Blank
    ways = (clean, lambda x: Blank(set())(x)[0], lambda x: json.loads(Blank(set())(json.dumps([x]))[0])[0])
    for known in ways:
        assert known(s % (MARK, V)) == s % (MARK, V if "\n" in s else "[REDACTED:secret]")
    for other in ("Host: example.com", "sha256sum the file", "documentation", "ORDINARY_SETTING_ONE", "12345678",
                  "src/main/java/App2Test3Case4.java", "index-4f9Qz2Lk.js", "getUserById2FromCache", "3f2a9c1b" * 5 + " fix the lamp",
                  "3f2a9c1b-4d5e-4f6a-8b7c-9d0e1f2a3b4c", "a/b2C3d4E5f6"):
        for known in ways:
            assert known(s % (MARK, other)) == s % (MARK, other)          # what may be a word stays


@pytest.mark.parametrize("sign", ["+", "="])
def test_a_word_with_a_stroke_behind_a_mark_goes_when_no_path_looks_like_it(sign):
    v = "dXNlcjpw/YXNzd" + {"+": "29y+ZDEyMw", "=": "29yZDEyMw=="}[sign]
    got = clean(f"Authorization: {MARK} {v}")
    assert got == f"Authorization: {MARK} [REDACTED:secret]" == clean(got)
    for s in ("SETTING_NAME= x", "sessionStartedAt= x", "src/Main2Test3Case4"):
        assert clean(f"Authorization: {MARK} {s}") == f"Authorization: {MARK} {s}"


def test_options_of_a_command_keep_ordinary_words_and_lose_secrets():
    for s in ("--max_token 128000", "--eos_token endoftext", "--max_pass 100000", "--first_pass results2.json", "--hf_token HF_TOKEN",
              "--pad_token pad_token_id", "--use_token always_on", "--api_key OPENAI_API_KEY", "--private_key ./id_rsa.pem"):
        for t in (s, s.replace("_", "-", s.split()[0].count("_")) if "private" not in s else s):
            assert clean("python run.py " + t) == "python run.py " + t
    for o in ("--api_key", "--access_key", "--secret_key", "--client_key", "--client_secret", "--db_password", "--api-key", "--token",
              "--pass", "--db-password", "--max-token", "--access-token", "--private-key"):
        assert clean(f"python run.py {o} {V} -x") == f"python run.py {o} [REDACTED:secret] -x"


@pytest.mark.parametrize("o", ["access_token", "auth_token", "hf_token", "private_key", "db_pass", "api_secret", "max_token"])
def test_an_option_that_may_hold_a_word_is_cleaned_when_its_value_looks_made(o):
    assert clean(f"python run.py --{o} {V} -x") == f"python run.py --{o} [REDACTED:secret] -x"
    for v in ("128000", "HF_TOKEN", "~/.ssh/id_ed25519", "./keys/Id2Main3Key4Old5.pem", "results2.json", "always_on", "endoftext"):
        assert clean(f"python run.py --{o} {v} -x") == f"python run.py --{o} {v} -x"


def test_a_known_secret_of_several_words_is_found_when_a_cut_left_its_first_words():
    known = "orchard seven lamp"
    assert clean("it says orchard seven", known) == "it says [REDACTED:known-secret]"
    assert clean("it says orchard   ", known) == "it says [REDACTED:known-secret]   "
    assert clean("an orchard is green", known) == "an orchard is green"


@pytest.mark.parametrize("o", [
    {"name": "TokenLabel", "text": "100 Tokens"}, {"name": "SecretDoor", "value": "opens at night"},
    {"key": "token saving rule", "text": "a whole note, with 12 words in it, that stays as it is"},
    {"label": "Token use", "value": "1200000"}, {"token": "identifier"}, {"next_page_token": PAGE},
    {"name": "Token", "text": "100 Tokens"}, {"tokens": {"input": 120000, "output": 5}}, {"tokens": [15339, 1917]},
    {"secret": "behind the door"}, {"Token": 1200000}, {"cookie": {"price": 5}, "n": 1},
], ids=str)
def test_ordinary_data_of_a_game_stays_as_an_object_and_as_a_text(o):
    if "cookie" not in o:                                    # a header by its name, in an object
        assert clean(o) == o
    assert clean(json.dumps(o)) == json.dumps(o)
    if o != {"token": "identifier"}:                         # one word after a "token": in a text it goes, as ever
        assert clean("dump: " + json.dumps({"a": [o]})) == "dump: " + json.dumps({"a": [o]})


CODE = '''local TokenLabel = script.Parent.TokenLabel
TokenLabel.Text = "100 Tokens"
local token = nextToken(stream)
local secret = doors.secret
gui.Token = "Collect 100 more"
if token == lastToken then return end
battle_pass = "PASS"
local KEY = Enum.KeyCode.E
print("token count: 12, tokens: 5")
def read(password: str, token: str = None) -> None:
    for token in tokens: count += 1
# the password is kept by the platform
r = fetch("/a", {credentials: "same-origin", token: token, MAX: MAX_TOKEN})
if kind == "password":      # only in the store
    headers = read()
set the token aside, set password rules
| token | description |
'''.replace("PASS", "season" + "12")


def test_ordinary_code_stays():
    assert clean(CODE) == CODE
    assert clean(json.dumps({"code": CODE})) == json.dumps({"code": CODE})


ODD = {"key and A_": "key " + "A_", "a dot": "a.", "line ends": "authorization\n", "backslashes": "password=\\",
       "quotes": 'password="', "eyJ-": "eyJ-", "begin": "-----BEGIN PRIVATE " + 'KEY-----"', "end": "-----END PRIVATE " + "KEY-----",
       "curl": "curl ", "set": "set ", "at": "token@a.", "pipes": "| token ", "calls": '("token", "', "tags": "<token ",
       "spaces": "password ", "url": "https://a:", "slashes": "://a:b/", "query": "?a_", "words": "password: a b c d ", "x": "secret_"}


@pytest.mark.parametrize("what", ODD)
def test_no_text_takes_longer_than_its_length_asks_for(what):
    """4 times the length may take about 4 times as long, never 16 times; the limits are wide, for a
    slow and busy machine."""
    def took(n):
        s = ODD[what] * (n // len(ODD[what]))
        if what == "key and A_":
            s = "key " + "A_" * (n // 2)
        best = 1e9
        for _ in range(2):
            t = time.perf_counter()
            Redactor().text(s)
            best = min(best, time.perf_counter() - t)
        return best
    small, big = took(15_000), took(60_000)
    assert big < 10 and big < 0.15 + small * 10, (small, big)
