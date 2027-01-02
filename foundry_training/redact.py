"""Secret and personal-data redaction for captured records.

Used twice: by Foundry before a capture is written (redact-before-persist)
and by the pipeline again at normalization and at export (export-time
validation). Findings record WHAT was found and WHERE (a JSON path), never
the value.

Detected:
  - values you pass in (resolved config secrets, client keys, secret env vars)
  - authorization / cookie / api-key headers and `Bearer ...` tokens
  - private-key blocks, AWS access keys and secret assignments, GitHub / Slack /
    Google / OpenAI / Anthropic style keys, JWTs, Roblox .ROBLOSECURITY
  - `password=` / `token: ` / `api_key = "..."` style assignments, also in JSON inside a text, as an
    option of a command, in an address and in an authorization header
  - the value of a field whose name says it is a secret, in nested objects and lists too
  - e-mail addresses (personal data), except configured allowed domains
A redactor is a floor, not a guarantee: anything that looks like a secret and
isn't caught is a reason to exclude a record, which validate.py re-checks.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

TOKEN = "[REDACTED:{kind}]"
# the number of these rules. The router keeps it with what it has cleaned: raised, everything it still
# holds is cleaned once more before it is used (foundry_router/clean_again.py)
RULES = 2
DROP_KEYS = {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key",
             "x-foundry-key", "x-foundry-internal", "api-key", "x-goog-api-key"}

# the names a secret goes by, in an assignment
_NAMES = (r"(?:passwor[dt]|passwd|pwd|passphrase|passcode|kennwort|secret|token|credentials?|"
          r"(?<![A-Za-z0-9])(?:db|user|login|admin|smtp|mail|ftp|ssh|root|mysql|pg|postgres|redis|proxy)_?pass(?![a-z])|"
          r"(?:api|access|private|secret|auth|account|foundry)[_-]?key|foundry-internal)")
# a quote that opens or closes a text: at the depths of JSON inside JSON it has 0, 1, 3, 7 ...
# backslashes. With any other number of them they end the text in front of it
_ESC = r"(?:\\{31}|\\{15}|\\{7}|\\{3}|\\)?"
_QT = _ESC + r"[\"']"
# where a word begins: also right after a \n of JSON
_B = r"(?:\b|(?<=\\[nrt]))"
# between a name and its value: a quote, a bracket or a mark of emphasis, then : or =, and in YAML a
# sign that the value begins on the next line
_IS = (r"(?:" + _QT + r"\]?|[*_`]{1,3})?\s{0,40}(?::=|=>(?=[ \t]{0,9}" + _QT + r")|[:=])[ \t]{0,40}(?:[|>][+\-]?[ \t]{0,40}(?:\r?\n|\\{1,40}n)|[*_`]{1,3}|(?=\r?\n[ \t]{0,40}[\"'])\r?\n)?"
       r"(?:[ \t]|\\{1,40}t){0,40}")
_OPEN = r"(?:" + _QT + r")?"
# one character of a value without quotes. The backslashes in front of a quote belong to the quote,
# at any depth of JSON inside a text
_CHAR = r"(?:\\(?!\\{0,40}[\"'])|[^\s\"',;\\])"
# a variable of an environment that holds one
_ENDS = r"(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|CREDENTIALS|(?<=_)PASS)"
_VARIABLE = r"[A-Z][A-Z0-9_]*" + _ENDS
# ... found once in a run of such characters, not again after every _ of it
_A_VARIABLE = r"(?:(?<![A-Za-z0-9_])|(?<=\\[nrt]))(?:[a-z0-9_]*_)?" + _VARIABLE
# a quoted value: where it ends says _closes
_QUOTED = re.compile(r"(?i)(" + _NAMES + _IS + r")(" + _ESC + r")([\"'])")

# a word of its own, and what may stand in front of a command on its line: a prompt, a program
_WORD = r"[^\s\"'\\$<({%\[][^\s\"'\\]{6,400}[^\s\"'\\,;]"
_COMMAND = re.compile(r"(?i)[ \t]*(?:(?:[$#>%]|ps [^>\n]{0,100}>|[\w.@~:/\-]{1,60}[$#>%])[ \t]{0,9})?(?:[\w./\-]{1,40}[ \t]{1,9}){0,2}")
# behind "login" in a log, and no name of a person
_NO_NAME = r"(?!-|(?:fail|succe|attempt|error|ok\b|request|session|id\b|from\b|with\b|for\b|by\b|at\b|to\b|on\b|as\b|of\b|and\b|is\b|was\b|call|event|trace|job|run\b|commit|build|version|page|screen|test))"
# a value of several words in quotes, and the end of the name in front of it
_SEVERAL = r"(?:[ \t]{1,40}|=)[\"'])([^\s\"'\\][^\"'\n\\]{1,400})(?=[\"'])"

PATTERNS: list[tuple[str, re.Pattern]] = [
    # the private key stays first: the only one that goes over many lines (_keys)
    ("private-key", re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")),
    ("roblox-cookie", re.compile(r"_\|WARNING:-DO-NOT-SHARE-THIS(?:\\(?!\\{0,40}[\"'])|[^\s\"'\\])*")),
    ("roblox-cookie", re.compile(r"(?i)(\.roblosecurity\s{0,40}[=:]\s{0,40})(?!\[REDACTED)(?:\\(?!\\{0,40}[\"'])|[^\s;\"'\\])+")),
    ("bearer", re.compile(r"(?i)" + _B + r"(bearer\s{1,40})[A-Za-z0-9._~+/\-=]{12,}")),
    ("auth-header", re.compile(r"(?im)^([ \t]*(?:authorization|cookie|set-cookie|x-api-key)[ \t]*:[ \t]*).+$")),
    ("anthropic-key", re.compile(_B + r"sk-ant-[A-Za-z0-9_\-]{16,}")),
    ("openai-key", re.compile(_B + r"sk-(?:proj-|live-)?[A-Za-z0-9_\-]{16,}")),
    ("github-token", re.compile(_B + r"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{30,})")),
    ("slack-token", re.compile(_B + r"xox[abprs]-[A-Za-z0-9\-]{10,}")),
    ("google-key", re.compile(_B + r"AIza[0-9A-Za-z_\-]{30,}")),
    ("aws-access-key", re.compile(_B + r"(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("foundry-key", re.compile(_B + r"fnd_[A-Za-z0-9_\-]{20,}")),
    ("service-key", re.compile(_B + r"(?:glpat-[A-Za-z0-9_\-]{16,}|hf_[A-Za-z0-9]{20,}|npm_[A-Za-z0-9]{30,}|"
                               r"[rs]k_(?:live|test)_[A-Za-z0-9]{16,}|whsec_[A-Za-z0-9+/=]{20,}|"
                               r"AGE-SECRET-KEY-1[0-9A-Za-z]{30,}|ya29\.[A-Za-z0-9_\-]{20,})")),
    ("webhook", re.compile(r"(?i)(https://(?:[a-z]{1,20}\.)?(?:discord(?:app)?\.com/api/(?:v\d{1,2}/)?webhooks/|"
                           r"hooks\.slack\.com/(?:services|workflows|triggers)/))[A-Za-z0-9_\-/]{20,}")),
    # several words in quotes, one of which looks made: before the patterns that take one word
    ("words", re.compile(r"(?i)(--?(?:[a-z0-9]{1,40}[_\-]){0,9}(?:password|passwd|passphrase|secret|token|pass|"
                         r"(?:api|access|secret|private|client)[_\-]?key)" + _SEVERAL)),
    ("words", re.compile(r"(?i)(set(?:x|env|-item)?[ \t]{1,40}(?:env:)?[\w\-]{0,40}?" + _NAMES + _SEVERAL)),
    ("words", re.compile(r"(?i)(export[ \t]{1,40}[\w\-]{0,40}?" + _NAMES + _SEVERAL)),
    ("jwt", re.compile(r"(?<![A-Za-z0-9_\-])([A-Za-z0-9_\-]{13,})\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{8,}")),
    ("login", re.compile(r"(://[^/@\s:\"'<>\\\[]{0,200}:)([^/\s\"'<>\\]{1,200})(?=@)")),
    ("login", re.compile(r"(://[^/@\s:\"'<>\\\[]{1,200}:)(?!\d{1,5}[/?#])([^/@\s\"'<>\\]{1,200}/[^@\s\"'<>\\]{0,200})"
                         r"(?=@[A-Za-z0-9\[])")),
    ("login", re.compile(r"(?i)(" + _B + r"https?://)([A-Za-z0-9._~\-]{16,200})(?=@)")),
    ("login", re.compile(r"(?i)(" + _B + r"curl\b[^\n]{0,400}?\s(?:-u[ =]{0,40}|--user[ =]{1,40})[\"']?[^\s:\"']{1,100}:)([^\s\"'\\]{4,})")),
    ("login", re.compile(r"(?i)(\b(?:sshpass\s{1,9}-p|(?:docker|podman)\s{1,9}login\b[^\n]{0,200}?\s(?:-p|--password)[ =]|"
                         r"(?:mysql|mysqldump|mysqladmin|mariadb)\b[^\n]{0,200}?\s-p)[ \t]{0,9}[\"']?)([^\s\"'\\]{4,})")),
    ("login", re.compile(r"(?i)(" + _B + r"authorization(?:" + _QT + r"\]?)?\s{0,40}[:=]\s{0,40}(?:" + _QT + r")?\s{0,40}"
                         r"(?:basic|token|digest|bearer|apikey)\s{1,40})([^\s\"',;\\<${][^\s\"',;\\]{5,})")),
    ("maybe", re.compile(r"(?i)(" + _B + r"authorization(?:" + _QT + r"\]?)?\s{0,40}[:=]\s{0,40}(?:" + _QT + r")?)([^\s\"',;\\]{8,})")),
    ("maybe", re.compile(r"(?im)(^[ \t]*(?:set-)?cookie[ \t]*:[ \t]*\r?\n[ \t]*)([^\s\"',;:\\]{8,})(?=[\s;]|\Z)")),
    ("cookie", re.compile(r"(?i)(" + _B + r"(?:(?:set-)?cookie(?:" + _QT + r"\]?)?\s{0,40}[:=]\s{0,40}|curl\b[^\n]{0,400}?\s(?:-b|--cookie)[ =]{1,40})"
                          r"(?:" + _QT + r")?)([\w.\-]{1,100}=[^\s\"'\\;]{6,}(?:;[ \t]{0,9}[\w.\-]{1,100}(?:=[^\s\"'\\;]*)?)*)")),
    ("parameter", re.compile(r"(?i)([?&](?:[\w.\-]{0,100}[_.\-])?(?:key|auth|sig|signature|credential)=)([^&#\s\"'\\]{12,})")),
    ("option", re.compile(r"(?i)((?:^|[\s\"'])--?(?:(?:[a-z0-9]{1,40}-){0,9}(?:password|passwd|pass|passphrase|secret|token|api-?key|"
                          r"access-?key|secret-?key|private-?key)|(?:[a-z0-9]{1,40}[_\-]){0,9}(?:password|passwd|passphrase|"
                          r"secret|token|pass|(?:api|access|secret|client|private)_key))[ \t]{1,40}" + _OPEN + r")([^\s\"'\\\-][^\s\"'\\]{5,})")),
    ("variable", re.compile(r"(?i:\bset(?:x|env)?[ \t]{1,40}(?:(?:/m|-[a-z]{1,9})[ \t]{1,40}){0,3})(" + _VARIABLE +
                            r"[ \t]{1,40}" + _OPEN + r")([^\s\"'=\\][^\s\"'\\]{5,})")),
    ("maybe", re.compile(r"(?i)(" + _B + r"set(?:x|env)?[ \t]{1,40}(?:(?:/m|-[a-z]{1,9})[ \t]{1,40}){0,3}[\w\-]{0,40}?" + _NAMES +
                         r"[ \t]{1,40}" + _OPEN + r")([^\s\"'=\\][^\s\"'\\]{5,})")),
    # a name and its value side by side in a call: setenv("API_TOKEN", "..."), or in a row of a table
    ("call", re.compile(r"(?i)(\([ \t]{0,40}" + _QT + r"[\w.\-]{0,40}?" + _NAMES +
                        r"" + _QT + r"[ \t]{0,40},[ \t]{0,40}" + _QT + r")([^\"'\n\\]{6,400})")),
    ("maybe", re.compile(r"(?i)(\|[ \t]{0,40}[*_`]{0,3}[\w.\- ]{0,40}?" + _NAMES +
                         r"[*_`]{0,3}[ \t]{0,40}\|[ \t]{0,40}`?)([^|`\s\"'\\]{6,400})")),
    ("call", re.compile(r"(?i)(<[\w:.\-]{0,40}?" + _NAMES + r"(?:[ \t][^<>\"'\\]{0,80})?>[ \t]{0,40})([^<\s\"'\\][^<\n\"'\\]{3,400})(?=</)")),
    ("call", re.compile(r"(?i)(\bconvertto-securestring[ \t]{1,9}(?:-string[ \t]{1,9})?" + _QT + r")([^\"'\n\\]{4,400})")),
    ("call", re.compile(r"(?i)(\bpscredential\b[\"']?[ \t]{0,9}(?:-argumentlist[ \t]{0,9})?\(?[ \t]{0,9}[\"'][^\"'\n\\]{0,100}[\"']"
                        r"[ \t]{0,9},[ \t]{0,9}\(?[\"'])([^\"'\n\\]{4,400})")),
    # places where a value stands without a sign of its own: only one that looks made (_made)
    ("made", re.compile(r"(?im)(\blogin[ \t]{1,9}" + _NO_NAME + r"[^\s\"']{1,100}"
                        r"[ \t]{1,9}(?:password[ \t]{1,9})?[\"']?)(" + _WORD + r")(?=[\"']?[ \t]*(?:[;&|\r]|$))")),
    ("made", re.compile(r"(?i)(\bnet1?(?:\.exe)?[ \t]{1,9}(?:user[ \t]{1,9}[^\s\"'/]{1,100}|use\b[^\n]{0,200}?[ \t]/user:[^\s\"']{1,100})"
                        r"[ \t]{1,9}[\"']?)(" + _WORD + r")")),
    ("made", re.compile(r"(?i)(\b(?:set-item|new-item|set-content|si|ni)[ \t]{1,9}(?:-(?:literal)?path[ \t]{1,9})?[\"']?env:[\\/]?[\w\-]{0,40}?" + _NAMES +
                        r"[\"']?[ \t]{1,9}(?:-value[ \t]{1,9})?[\"']?)(" + _WORD + r")")),
    ("made", re.compile(r"(?i)(" + _B + r"cookie" + _QT + r"\]?\s{0,40}[:=]\s{0,40}" + _QT + r")(" + _WORD + r")(?=" + _QT + r")")),
    ("made", re.compile(r"(?im)(^[ \t]*(?:set-)?cookie[ \t]*:[ \t]*(?:basic|token|digest|bearer|apikey)[ \t]*\r?\n[ \t]*)(" + _WORD +
                        r")(?=[ \t]*\r?$)")),
    # the name of a secret given as the value of one: what it is stands alone on the next line
    ("twice", re.compile(r"(?im)([:=][ \t]{0,40}" + _NAMES + r"[ \t]*\r?\n[ \t]*)(" + _WORD + r")(?=[ \t]*\r?$)")),
    # a line of an .env file: the value goes to the end of the line, whatever stands in it
    ("variable", re.compile(r"(?m)^([ \t]*(?:export[ \t]{1,9})?[A-Z][A-Z0-9_]*(?:PASSWORD|PASSWD|PASSPHRASE|_PASS|SECRET|TOKEN)=)"
                            r"([^\s\"'$\\][^\s\\]{5,})(?=[ \t]*\r?$)")),
    ("variable", re.compile(r"(" + _A_VARIABLE + r"(?:" + _QT + r"\]?)?[ \t]{0,40}[:=][ \t]{0,40}" + _OPEN + r")(" + _CHAR + r"{8,})")),
    # the value stands alone on the next line
    ("maybe", re.compile(r"(?i)(" + _NAMES + r"[ \t]{0,40}[:=][ \t]{0,40}\r?\n[ \t]{0,40})([^\s\"',;\\]{8,400})")),
    ("quoted", _QUOTED),
    # a password of several words without quotes, alone on the rest of its line
    ("phrase", re.compile(r"(?i)((?:passwor[dt]|passwd|pwd|passphrase|kennwort)" + _IS + r")"
                          r"([^\s\"'\\,;(){}<>=\[\]:#]{1,60}(?:[ \t]{1,3}[^\s\"'\\,;(){}<>=\[\]:]{1,60}){1,7})"
                          r"(?=[ \t]{0,40}(?:[\r\n\"',;\\]|\Z))")),
    ("assignment", re.compile(r"(?i)(" + _NAMES + _IS + _OPEN + r")(" + _CHAR + r"{6,})")),
    # several of them: in a list, or under the name of more than one
    ("plural", re.compile(r"(?i)((?<![A-Za-z0-9])(?:[a-z0-9]{1,40}[_\-]){0,4}(?:passwor[dt]s|secrets|tokens|(?:api|access|private|secret)[_\-]?keys|credentials)" +
                          _IS + r"(?:[\[{(][ \t]{0,40})?" + _OPEN + r")([^\s\"',;\\\[\](){}]{6,400})")),
    ("list", re.compile(r"(?i)(\b(?:tokens|secrets|passwords|api_?keys|credentials)[\"']?[ \t]{0,40}:[ \t]{0,40}\r?\n)"
                        r"((?:[ \t]{0,40}-[ \t]{1,40}[^\s]{4}[^\r\n]{0,600}(?:\r?\n|\Z)){1,200})")),
]
# what a text must hold (in small letters) for a pattern to find anything: looked for first, for
# most texts hold none of it
_NAMED = ("passw", "pwd", "passphrase", "passcode", "kennwort", "secret", "token", "credential", "key", "_pass",
          "foundry-internal", *(x + "pass" for x in ("db", "user", "login", "admin", "smtp", "mail", "ftp", "ssh", "root",
                                                     "mysql", "pg", "postgres", "redis", "proxy")))
_NEEDS = {"roblox-cookie": ("share-this", ".roblosecurity"), "bearer": ("bearer",),
          "auth-header": ("authorization", "cookie", "x-api-key"), "anthropic-key": ("sk-ant-",),
          "openai-key": ("sk-",), "github-token": ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_"),
          "slack-token": ("xox",), "google-key": ("aiza",), "aws-access-key": ("akia", "asia"), "foundry-key": ("fnd_",),
          "service-key": ("glpat-", "hf_", "npm_", "k_live_", "k_test_", "whsec_", "age-secret", "ya29."),
          "webhook": ("discord", "hooks.slack"), "cookie": ("cookie", "curl"), "jwt": ("eyj",), "login": ("@",),
          "parameter": ("?", "&"), "option": ("-",), "variable": ("key", "token", "secret", "passw", "_pass", "passphrase",
                                                                  "credentials"),
          "twice": _NAMED, "words": _NAMED, "maybe": _NAMED, "call": _NAMED, "quoted": _NAMED, "assignment": _NAMED,
          "phrase": ("passw", "pwd", "passphrase", "kennwort"), **dict.fromkeys(("list", "plural"), ("tokens", "secrets", "passwords", "passworts", "keys", "credentials"))}
# ... and where one pattern of a kind asks for more: a word of it
_WORDS = ("securestring", "pscredential", "setenvironmentvariable", "curl", "authorization", "https?", "cookie")


def _ready(kind: str, rx: re.Pattern) -> tuple:
    """(kind, pattern, whether it reads the text in small letters, what the text must hold): a search
    that minds the letters' size is many times quicker than one that does not."""
    w = next((w for w in _WORDS if w in rx.pattern.lower()), "")
    needs = ("://",) if w == "https?" and kind == "login" else (w,) if w and w != "https?" and kind not in ("cookie", "auth-header") \
        else ("sshpass", "login", "mysql", "mariadb") if "sshpass" in rx.pattern else ("set",) if "set(?:x" in rx.pattern else _NEEDS.get(kind, ())
    if kind == "words":
        needs = ("-",) if rx.pattern[5:6] == "-" else (rx.pattern[5:8],)
    if kind == "made":
        needs = ("user",) if "net1" in rx.pattern else next((need,) for part, need in (("set-item", "env:"), ("cookie", "cookie"), ("login", "login")) if part in rx.pattern)
    if not rx.pattern.startswith(("(?i)", "(?im)")):
        return kind, rx, False, needs
    return kind, re.compile(rx.pattern.split(")", 1)[1], rx.flags & re.M), True, needs


EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]{1,128}@([A-Za-z0-9\-]+\.)+[A-Za-z]{2,}\b")
# UI capture names (`Hud.normal@1920x1080.png`, studio_gate) look like emails;
# a "domain" that starts with a WxH device size is a file name, not an address.
# A capture file name such as `Inventory.normal@1920x1080.png` looks like an
# address. Exempt only when the WHOLE token is such a file name (anchored,
# known image extension): `x@1920x1080.example.com` is still an address.
_CAPTURE_NAME = re.compile(r"[A-Za-z0-9_.\-]+@\d{2,5}x\d{2,5}\.(?:png|jpe?g|webp|gif|bmp)",
                           re.I)
_MARK = re.compile(r"\[REDACTED:[a-z\-]+\]")
# Placeholders that look like assignments but aren't secrets.
_SAFE_VALUES = re.compile(r"^(\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|<[^>]+>|\[REDACTED[^\]]*\]|x+|\*+|"
                          r"null|none|true|false|changeme|example|your[-_].*|\{env:[^}]+\}|"
                          r"\{[A-Za-z_][\w.]*\}|string)$",
                          re.I)


# ---- a field by its name

_FIELD = re.compile(
    r"(?:^|_)(?:passwor[dt]s?|passwd|pwd|passphrase|passcode|kennwort|secrets?|token|credentials?|bearer|api_?keys?|"
    r"access_?key|private_?key|secret_?key|auth_?key|signing_?key|encryption_?key|master_?key|deploy_?key|"
    r"service_?key|foundry_?key|account_?key|webhook_?url|connection_?string|client_?secret|"
    r"(?:api|access|auth|refresh|bearer)_?tokens)$|^tokens$|(?:passwor[dt]|passwd|passphrase|token|secret|"
    r"(?:api|access|private|secret)_?key)$")
_PASSWORD = re.compile(r"(?:passwor[dt]s?|passwd|passphrase|passcode|kennwort)$|(?:^|_)pwd$|(?:db|user|login|admin|smtp|mail|"
                       r"ftp|ssh|root|mysql|pg|postgres|redis|proxy)_?pass$")
# names that never hold anything else. A "token" or a "secret" can be a word of a game or a count:
# there the value has to look like a secret too
_SURE = re.compile(_PASSWORD.pattern + r"|(?:api|access|private|secret)_?keys?$|(?:^|_)(?:auth_?key|foundry_?key|"
                   r"account_?key|client_?secret|connection_?string|webhook_?url|foundry_internal)$")
# a place in a list, or a sign of a language model
_NO_SECRET = re.compile(r"(?:^|_)(?:page|continuation|sync|resume|cursor|eos|bos|pad|unk|stop|special|mask|sep|cls|"
                        r"start|end|next|prev|previous|last|first)_tokens?$")
_LABELS = ("name", "key", "field", "label", "variable", "env", "header", "element", "placeholder")
_VALUES = ("value", "text", "val")
_OPTION = re.compile(r"--?(?:[a-z0-9]{1,40}-){0,9}(?:password|passwd|pass|passphrase|secret|token|api-?key|access-?key|"
                     r"secret-?key|private-?key)", re.I)
# the name of a variable, not what it holds
_SURE_TEXT = re.compile(r"passw|pwd|passphrase|passcode|kennwort|pass(?![a-z])|(?:api|access|private|secret|auth|account|"
                        r"foundry)[_-]?key|foundry-internal")
_PASSWORD_TEXT = re.compile(r"passw|pwd|passphrase|passcode|kennwort|pass(?![a-z])")
_NO_SECRET_OPTION = re.compile(r"(?i)-(?:max|min|num|eos|bos|pad|unk|sep|stop|start|end|next|first|last|second|skip|use|"
                               r"single|multi)-(?:[a-z0-9]{1,40}-){0,3}(?:token|pass)[ \t]")
# options of many programs, with ordinary words behind them as often as a secret; and a file
_PERHAPS_OPTION = re.compile(r"(?i)(?:_(?:token|pass)|(?<!client)_secret|private_key)[ \t]")
_A_FILE = re.compile(r"(?:[~./]|[A-Za-z]:[\\/]).*|.*\.[A-Za-z]{1,5}")
_A_NAME = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
_SCHEMA = {"string", "number", "integer", "boolean", "object", "array", "null"}


def _words(name: Any) -> str:
    """userPassword, User-Password -> user_password"""
    return re.sub(r"[^a-z0-9]+", "_", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", str(name)).lower()).strip("_")


def secret_field(name: Any) -> bool:
    """Whether a field of this name holds a secret."""
    n = str(name)
    if len(n) > 120:
        return False
    w = _words(n)
    return (bool(_FIELD.search(w)) and not _NO_SECRET.search(w) or bool(_PASSWORD.search(w)) or
            ("_" in n and bool(re.fullmatch(_VARIABLE, n))))


def _like_secret(v: str) -> bool:
    """Whether a value looks like a secret by itself: one word that no person would choose as one."""
    v = v.strip()
    if len(v) < 8 or re.search(r"[\s(){}<>;\[\]]|=(?!=*$)|^[$./\\]|://|^[A-Za-z]:[\\/]", v) or _A_NAME.fullmatch(v) \
            or re.match(r"\d{4}-\d\d-\d\d|v?\d+(?:\.\d+)+$", v):
        return False
    if any(c.isdigit() for c in v) and any(c.isalpha() for c in v):
        return True
    return bool(re.search(r"[^\w.\-:/,%]", v)) and not v.isdigit() or len(v) >= 20 and not re.fullmatch(r"[A-Za-z_.:/]+|[\d.,]+", v)


# a value that is a piece of a program: a call, a field of something
_PROGRAM = re.compile(r"[A-Za-z_]\w*(?:(?:[.:]\w+)+|(?:[.:]\w+)*[(\[].*)")


# the name at the end of a header's line whose value stands on the next one
_TAIL = re.compile(r"(?<![^\s;,&{(])[\"'\\*_`]{0,3}([.\w][\w.\-]{1,60})[\"'\\\]*_`]{0,3}[ \t]{0,40}(?:([:=])[ \t]{0,40}(?:[|>][+\-]?|(?i:basic|token|digest|bearer|apikey))?[ \t\r]{0,40})?$")
_SCHEMES = ("basic", "token", "digest", "bearer", "apikey")


def _names_one(v: str) -> bool:
    """Whether this word is the name of a secret, and no value."""
    v = v.strip("\"'\\*_`[]")
    return 2 < len(v) <= 60 and not re.search(r"\s", v) and not _looks_made(v) and (
        v.lower().lstrip(".") in (*DROP_KEYS, "roblosecurity", "foundry-internal") or secret_field(v))


def _is_name(v: str, rest: str) -> bool:
    """Whether what stands at the place of a value is the name of another one, which `rest` holds."""
    if v[-1:] in (":", "="):
        return bool(re.match(r"\s+\S", rest)) and _names_one(re.sub(r"\A[\w.\-]+=(?=[\w.\-]+\Z)", "", v[:-1]))
    return bool(re.match(r"[\"'\]*_`]{0,3}\s{0,40}[:=]\s{0,40}\S", rest)) and _names_one(v)


def _looks_made(v: str) -> bool:
    """A value no person wrote: long, and its letters and figures change all the time."""
    kinds = ["d" if c.isdigit() else "u" if c.isupper() else "l" for c in v if c.isalnum()]
    turns = sum(a != b for a, b in zip(kinds, kinds[1:]))
    return "d" in kinds and (len(kinds) >= 20 and turns >= max(6, len(kinds) // 6) or
                             len(kinds) >= 10 and {"u", "l"} <= set(kinds) and turns >= 5)


# a quote of JSON around a text, by what stands after it
_AROUND = re.compile(r"\"[ \t]{0,9}(?:,[ \t]{0,9}[\\\"{\[\dtfn]|:[ \t]|[}\]]{1,40}(?:[,\s\"\\]|\Z))")


def _closes(s: str, i: int, deep: int, q: str) -> int:
    """Where the quoted value that begins at `i` ends; -1 when it is no value (a line ends first, or it is
    too long). Its opening quote had `deep` backslashes: 0 in a plain text, 1 in JSON inside a text, 3 in
    JSON inside that, and so on. A quote inside the value has more of them, one that ends the text
    around the value has fewer."""
    step, n = 2 * (deep + 1), len(s)
    j = i
    while j < n and j - i <= 400:
        c = s[j]
        if c == "\n":
            return -1
        run = j
        while run < n and s[run] == "\\":
            run += 1
        if run < n and s[run] == '"' and run - j < deep:
            return j                                       # the text around it ends here
        if run < n and s[run] == '"' and (run - j - deep) % (deep + 1):
            return run - (deep - 1) // 2                   # as well, and the value ended with a backslash
        if run < n and s[run] == q and (run - j - deep) % step == 0:
            return run - deep
        if q == "'" and s[run:run + 1] == '"' and _AROUND.match(s, run):
            return j                                       # JSON around a value in single quotes
        j = run + 1
    return n if j >= n else -1


# ---- the secrets this process knows

class SecretsUnknown(RuntimeError):
    """The list of known secrets cannot be read: what is to be cleaned waits, or is left out."""


class ListChanged(RuntimeError):
    """A secret was set, or the store locked, while a text was cleaned: it is cleaned again."""


class NotCleaned(RuntimeError):
    """A stored text could not be cleaned and stay what it was: it stays as it is, with its mark."""


def reason(e: BaseException) -> str:
    """Why a text could not be cleaned, for the page. Another error's own words could quote the text."""
    import sqlite3
    if isinstance(e, (NotCleaned, SecretsUnknown)) and str(e):
        return str(e)
    return f"{type(e).__name__}: {e}" if isinstance(e, sqlite3.Error) else type(e).__name__


class Known(set):
    """The known secrets. `missing` says why some are not in it now, "" when all are: what is cleaned
    without them is cleaned once more (foundry_router/clean_again.py). `rev`: see `changed`."""
    missing = ""
    rev = -1


_rev = 0
GONE = 3600.0              # seconds a value that is no longer set is still taken out


def changed() -> None:
    """A secret was set, changed or taken away, or the store was locked or unlocked: who keeps a list
    reads it again before it cleans the next text. Called after the change."""
    global _rev
    _rev += 1


def rev() -> int:
    return _rev


def fresh(known: Any, age: float) -> bool:
    """Whether a list that was read `age` seconds ago can still be used."""
    return getattr(known, "rev", -1) == _rev and age <= (5 if getattr(known, "missing", "") else 60)


def known_from(read: Callable | None) -> Known:
    """What `read` gives; SecretsUnknown when it cannot."""
    now = _rev                                 # before the reading: a change during it counts as newer
    try:
        got = read() if read else None
        got = () if got is None else got       # an empty one can still say what is missing
        out = Known(str(x) for x in got)
        out.missing, out.rev = str(getattr(got, "missing", "") or ""), now
        return out
    except Exception as e:                                        # noqa: BLE001
        raise SecretsUnknown(f"the list of known secrets cannot be read ({type(e).__name__})") from None


def newest(read: Callable | None, was: Known | None) -> Known:
    """What `read` gives now, and what `was` known before when some are missing now: a list that was
    whole stays whole. SecretsUnknown when it cannot be read and there never was one."""
    try:
        got = known_from(read)
    except SecretsUnknown as e:
        if was is None:
            raise
        got = Known()
        got.missing, got.rev = str(e), _rev
    if got.missing:
        got.update(was or ())
    # a value that was changed or taken away can still come in what runs now
    t = time.monotonic()
    got.gone = {**{v: t for v in (was or ()) if v not in got}, **{v: x for v, x in getattr(was, "gone", {}).items() if t - x < GONE}}
    got.update(got.gone)
    return got


def known_here() -> set:
    """The values of this process's variables that are named like a key, those it holds back
    from its children (foundry_platform/keys.py) included."""
    from foundry_platform import keys as KEYS
    return {v for v in {*KEYS.held().values(), *(v for k, v in os.environ.items() if re.search(
        r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD)", k, re.I))} if v and len(v) >= 6 and not everyday(v)}


_PLAIN_NUMBER = re.compile(r"(?i)[+-]?\d{1,15}(?:[.,_:\-]\d{1,9}){0,8}\s?(?:%|[smhdgkb]|ms|min|[kmgt]i?b|tokens?|seconds?|minutes?|hours?|days?)?")
_EVERYDAY = frozenset("""true false enabled disabled default unlimited always never automatic required optional
    unset undefined example examples placeholder changeme change-me change_me password passwords secret secrets
    passphrase username credential credentials anonymous localhost internal external public private production
    development testing staging minimal medium maximum minimum warning notice verbose bearer digest cookie session
    header headers authorization x-api-key api-key api_key apikey access-token access_token refresh_token
    subscription account accounts unknown nothing string number object boolean keyring keychain environment
    system manual standard ephemeral""".split())


def everyday(v: str) -> bool:
    """Whether a setting's value is a plain number or an everyday word: no secret, whatever the setting is
    called (a limit of tokens, a switch, the name of a header), and it stands in every other text too."""
    v = str(v).strip().strip("\"'<>").strip()
    return v.lower() in _EVERYDAY or bool(_PLAIN_NUMBER.fullmatch(v))


def _forms(s: str) -> set:
    """A secret as it stands, inside JSON, and inside an address."""
    return {s, json.dumps(s)[1:-1], json.dumps(s, ensure_ascii=False)[1:-1], urllib.parse.quote(s, safe="")}


def _quoted(s: str) -> set:
    """The texts in quotes of a secret that holds several (the file of a sign-in), those that look made:
    they are found as well when they stand in fields apart."""
    found = re.findall(r"[\"']([^\s\"'\\]{8,4000})(?=[\"'])", s) if "\"" in s or "'" in s else ()
    return {x for x in found if _looks_made(x) and not _ORDINARY.fullmatch(x)}


_JSON_TEXT = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"', re.S)


_LEAF = re.compile(_JSON_TEXT.pattern + r"|-?\d[\d.eE+-]*|-?[A-Za-z]+", re.S)


def is_json(s: str) -> bool | None:
    """Whether an object, a list or a text of JSON stands here; None when it is nested too deep to say."""
    if s.lstrip()[:1] not in ("{", "[", '"'):
        return False
    try:
        json.loads(s)
        return True
    except RecursionError:
        return None
    except ValueError:
        return False


def _json_at(read: Callable, t: str, i: int) -> tuple[Any, int, int]:
    """(what the JSON that begins at `i` holds, where it ends, how many letters the reading took); the end
    is 0 when none begins there. A failure counts the lines in front of it: so a short piece is read
    first, where that costs nothing, and the whole only when the piece does not tell."""
    near, lost = t[i:i + 4096], "Unterminated"     # such a text was read to its end
    try:
        o, end = read(near, 0)
        return o, i + end, end
    except json.JSONDecodeError as e:
        if len(near) < 4096 or e.pos < 4000 and not e.msg.startswith(lost):
            return None, 0, (len(near) if e.msg.startswith(lost) else e.pos) + 1
    except (ValueError, RecursionError):
        return None, 0, len(near)
    try:
        o, end = read(t, i)
        return o, end, end - i
    except json.JSONDecodeError as e:
        return None, 0, (len(t) if e.msg.startswith(lost) else e.pos) - i + i // 64 + 1
    except (ValueError, RecursionError):
        return None, 0, len(t) - i


def _numbers(s: str, known: Iterable[str]) -> tuple[str, int]:
    """(the text, how many there were) Where JSON stands on a line of a text, also behind a word, a
    number that holds a secret becomes the mark in quotes, so that what was JSON there can still be
    read. Nothing else is touched."""
    long = [k for k in known if re.fullmatch(r"[\d.eE+-]+", k) and k in s]
    if not long:
        return s, 0
    parts = re.compile(_JSON_TEXT.pattern + r"|-?\d[\d.eE+-]{%d,}" % (min(map(len, long)) - 2), re.S)
    n, read = 0, json.JSONDecoder().raw_decode

    def one(m):
        nonlocal n
        raw = m.group()
        if not any(k in raw for k in long):
            return raw
        if raw[0] == '"':                          # a text in it can hold JSON as well
            new, k = _numbers(json.loads(raw), long)
            n += k
            return json.dumps(new, ensure_ascii=raw.isascii() or not _writes(new)) if k else raw
        n += 1
        return json.dumps(TOKEN.format(kind="known-secret"))

    def line(m):
        t = m.group()
        if not any(k in t for k in long):
            return t
        out, at, left = [], 0, 4 * len(t) + 100_000
        for x in re.finditer(r"[\[{\"]", t):       # a text in quotes too: what stands in it is not on its own
            i = x.start()
            if i < at:
                continue
            if left <= 0:                          # no text takes longer than its length asks for
                break
            _, end, took = _json_at(read, t, i)
            left -= took
            if not end:
                continue
            out += [t[at:i], parts.sub(one, t[i:end])]
            at = end
        return "".join([*out, t[at:]])
    return re.sub(r"[^\n]+", line, s), n


def still(was: bool | None, s: str) -> str:
    """`s`, the cleaned form of a text that `was` JSON or not. NotCleaned when it no longer is."""
    if was is not False and is_json(s) is not was:
        raise NotCleaned("it would no longer be JSON")
    return s


class Blank:
    """Takes known secrets out of a stored text. In JSON only its texts are touched, each read and
    written again by itself: numbers, names of fields that hold none, and the layout stay byte for byte
    as they are. Only a number that holds a secret of digits (no everyday one) becomes the mark, in
    quotes. What comes out is read once more before anybody gets it (NotCleaned). JSON inside
    a text of JSON is treated the same way. In any other text every form of the secret is looked for."""

    def __init__(self, known: Iterable[str]):
        self.known, self.rev, self.read = known, getattr(known, "rev", -1), time.monotonic()
        forms = {f for s in known if s and len(s) >= 6 for f in _forms(str(s))}
        for _ in range(3):                         # as deep as JSON stands in JSON
            forms |= {json.dumps(f, ensure_ascii=a)[1:-1] for f in forms for a in (True, False)}
        self.forms = sorted(forms, key=len, reverse=True)
        self.real = [f for f in self.forms if not everyday(f)]
        parts = {x for s in known for x in _quoted(str(s))} - set(self.forms)
        self.parts = Blank(parts) if parts else None

    def valid(self) -> bool:
        """Whether its list is the newest there is."""
        return self.rev in (-1, _rev)

    def check(self) -> None:
        """Asked in the transaction that stores what was cleaned, or takes its mark away."""
        if not self.valid():
            raise ListChanged("the list of known secrets changed meanwhile")

    def __call__(self, s: str) -> tuple[str, int]:
        """(the text without them, how many there were)"""
        s, n = self._whole(s)
        s, more = self.parts(s) if self.parts else (s, 0)
        return s, n + more

    def _whole(self, s: str) -> tuple[str, int]:
        there = [k for k in self.forms if k in s]
        beside = "[REDACTED:auth-header]" in s         # a value may stand right behind it, without its name
        if not there and not beside:
            return s, 0
        was = is_json(s)
        if was is False:
            f = Findings()
            s, k = _numbers(_beside(s, "", f) if beside else s, there)
            s, n = self._out_of(s, there)
            return s, n + k + f.count
        n, names, used = 0, {}, _blanked_names(s)
        # the numbers that can hold one: none shorter than the shortest of them
        long = [k for k in self.real if k in there and re.fullmatch(r"[\d.eE+-]+", k)]
        parts = re.compile(_JSON_TEXT.pattern + r"|-?\d[\d.eE+-]{%d,}" % (len(long[-1]) - 2), re.S) if long else _JSON_TEXT

        def one(m):
            nonlocal n
            raw = m.group()
            if raw[0] != '"':
                if not any(k in raw for k in long):
                    return raw
                n += 1
                return json.dumps(TOKEN.format(kind="known-secret"))
            if "\\" not in raw and not any(k in raw for k in there) and "[REDACTED:auth-header]" not in raw:
                return raw
            try:
                t = json.loads(raw)
            except ValueError:                     # only where the whole was too deep to be read
                return raw
            new, k = self(t)
            # what stands over more than one text of it, such as a file of a sign-in
            new, more = self._out_of(new, self.real)
            if more:
                still(is_json(t), new)             # JSON inside a text stays JSON, too
            if not k + more:
                return raw
            n += k + more
            if s[m.end():m.end() + 20].lstrip()[:1] == ":":        # two names never become one
                if t not in names:
                    names[t] = _free(new, used)
                    used.add(names[t])
                new = names[t]
            return json.dumps(new, ensure_ascii=raw.isascii() or not _writes(new))
        out = parts.sub(one, s)
        for k in self.forms:
            if k[0] in "{[" and k in out:          # a secret that is JSON itself, as a part of this
                n += out.count(k)
                out = out.replace(k, json.dumps(TOKEN.format(kind="known-secret")))
        if was is None:                            # whether all of it is JSON was not seen
            out, more = self._out_of(out, self.real)
            n += more
        return still(was, out) if n else s, n

    @staticmethod
    def _out_of(s: str, forms: list) -> tuple[str, int]:
        n = 0
        for k in forms:
            if k in s:
                n += s.count(k)
                s = s.replace(k, TOKEN.format(kind="known-secret"))
        return s, n


def _free(name: str, used) -> str:
    """`name`, or with the first number behind it that makes it another one than those in `used`."""
    n, out = 1, name
    while out in used:
        n += 1
        out = f"{name} {n}"
    return out


def _blanked_names(s: str) -> set:
    """The names of fields of JSON that an earlier cleaning left."""
    out = set()
    for m in _JSON_TEXT.finditer(s) if "[REDACTED:" in s else ():
        if "[REDACTED:" in m.group() and s[m.end():m.end() + 20].lstrip()[:1] == ":":
            try:
                out.add(json.loads(m.group()))
            except ValueError:
                pass
    return out


def _writes(s: str) -> bool:
    """Whether it can be written as it is: half of a pair of letters cannot."""
    try:
        s.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def cut(s: str, most: int) -> str:
    """The first `most` characters of a text that is cleaned later. A word that does not fit whole
    is blanked: half a secret no longer looks like one. The length says that it was cut."""
    if len(s) <= most:
        return s
    if most <= 0 or s[most].isspace() or s[most - 1].isspace():
        return s[:max(0, most)]
    i, least = most, max(0, most - 8192)
    while i > least and not s[i - 1].isspace() and s[i - 1] not in "\"'":
        i -= 1
    return s[:i] + " " * (most - i)


_VALUED = {"assignment", "login", "parameter", "option", "variable", "maybe", "call", "phrase", "plural", "made", "twice", "words"}
# the end of a private key, and what stands in front of it when its beginning is missing
_KEY_END = re.compile(r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_OPENS = {")": "(", "]": "[", "}": "{"}
_B64 = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=")


def _escaped(s: str, i: int) -> bool:
    """Whether the letter at `i` may belong to the backslash in front of it: a \\n of JSON."""
    return i > 0 and s[i - 1] == "\\" and s[i:i + 1] in tuple("bfnrtu")


def _tail(s: str, least: int, end: int) -> int:
    """Where the lines of a key begin that end at `end`, its first line being lost."""
    i, got = end, 0
    while i > least:
        j = i
        while j > least and (s[j - 1] in "\r\n\t " or s[j - 1] in "nr" and s[j - 2:j - 1] == "\\"):
            j -= 1
            while j > least and s[j - 1] == "\\":
                j -= 1
        k = j
        while k > least and s[k - 1] in _B64:
            k -= 1
        if k > least and s[k - 1] == "\\" and k < j:
            k += 1                                         # the letter of a \\n
        if j == i and i != end or j - k < (16 if got else 2):
            break
        got += j - k
        i = k
    return i if got >= 24 else end


# what may stand between its two marks: letters of base64, line by line, with what a print, a
# program, a diff or a log puts round a line; its headers; the sum at the end of a PGP block
_KEY_ROW = re.compile(r"\r\n?|\n|(?<!\\)\\+[nr]")
_KEY_ROUND = re.compile(
    r"[ \t]{0,200}(?:(?:[+*#;>|-]|//)[ \t]{0,40})?(?:[bBrRfFuU]?\\{0,8}[\"'])?[ \t]{0,200}(?:(?:[^\s:\"'(){}=\\]{1,200}[:-])?\d{1,7}(?:[:|>)\].\u2192\u2502-]|(?=[ \t])|(?=\\{1,8}t))"
    r"(?:[ \t]|\\{1,8}t){0,40}){0,2}(?:(?:[+*#;>|\u2502-]|//)[ \t]{0,40}){0,4}"
    r"(?:[bBrRfFuU]{1,2}(?=\\{0,8}[\"']))?(?:\\{1,8}t|[\"'`(\[{,. \t\\\u2026]){0,200}")
_KEY_BEHIND = " \t\"'`,;)]}\\+|.\u2026"
_KEY_HEAD = re.compile(r"(?:Proc-Type|DEK-Info|Version|Comment|Hash|Charset|MessageID)[ \t]?:")
_KEY_SIGN = r"(?:[A-Za-z0-9+/]|\\{1,8}(?:/|u00(?:2[bBfF]|3[dD])))"
_KEY_SIGNS = re.compile(_KEY_SIGN + r"*={0,2}")
_KEY_RUN = re.compile(_KEY_SIGN + r"{32,}={0,2}(?:[ \t]{1,4}(?:[A-Za-z0-9+/]{1,63}={1,2}(?![A-Za-z0-9+/=]|\\{1,8}[/u])"
    r"|(?![A-Z]?[a-z]+(?![A-Za-z0-9+/]))[A-Za-z0-9+/]{1,63}(?=[ \t\"'\\]{0,9}$)"
    r"|(?=\S{0,62}\d)(?=\S{0,62}[a-z])(?=\S{0,62}[A-Z])[A-Za-z0-9+/]{4,63}(?![A-Za-z0-9+/=]|\\{1,8}[/u])))?")
_KEY_BIT = re.compile(r"(?<![A-Za-z0-9+/=\\])[A-Za-z0-9+/]{4,63}={0,2}(?![A-Za-z0-9+/=]|\\{1,8}[/u])")
_KEY_PLAIN = re.compile(r"[A-Z]?[a-z]{1,20}|\d{1,9}")


def _wordy(t: str) -> bool:
    """Whether much of it is words: a name or a path."""
    return t.count("/") > 2 + len(t) // 16 or sum(len(w) for w in re.findall("[a-z]{5,}|(?<=[A-Z])[a-z]{4}(?![a-z])", t)) > 0.45 * len(t)


def _mixed(t: str, part: float) -> bool:
    """Whether letters and digits change as often as they do in a key, and not as in a name or a path."""
    if _wordy(t):
        return False
    k = ["u" if c.isupper() else "l" if c.islower() else "d" for c in t]
    return "u" in k and "l" in k and sum(a != b for a, b in zip(k, k[1:])) >= part * len(t)


def _bit(t: str) -> bool:
    """Whether it can be the last, short line of a key."""
    return len(t) > 3 and (_mixed(t, 0.4) or t[-1] == "=" and len(t) % 4 == 0 and not t.isupper() and not t.islower())


def _key_line(s: str, a: int, b: int) -> tuple:
    """What the line s[a:b] is between the marks of a private key: (sort, spans, front). Sort: "" nothing
    but what stands round a line, "key", "head" a header, "short" letters of base64 that may be the end of
    one, "word" the same, but a plain word or number, "name" a made-up word or a path, "other" text or
    code. `spans` is where the letters are; of "other" only those of a key in it, and `front` what stands
    before them."""
    i = _KEY_ROUND.match(s, a, b).end()
    z = a + len(s[a:b].rstrip(_KEY_BEHIND))
    if 0 < z - i <= 300 and _KEY_HEAD.match(s, i, z):
        return "head", [(i, z)], ""
    while i > a and s[i - 1] in "+/" and s[i:i + 1] != "=":
        i -= 1
    while z < b and s[z] in "+/=":
        z += 1
    if z <= i:
        return "", [], ""
    if _KEY_SIGNS.fullmatch(s, i, z):
        t = s[i:z]
        if z - i >= 48 and not _wordy(t) or z - i >= 20 and _mixed(t, 0.2):
            return "key", [(i, z)], ""
        return "word" if _KEY_PLAIN.fullmatch(t) else "name" if len(t) < 24 and _wordy(t) else "short", [(i, z)], ""
    if 1 < z - i < 6 and s[i] == "=" and all(c in _B64 for c in s[i + 1:z]):
        return "head", [(i, z)], ""                         # the sum
    words = s[i:z].split()
    if len(words) > 1 and all(_KEY_SIGNS.fullmatch(w) for w in words):
        rows = [w for w in words if len(w) >= 20 and _mixed(w, 0.2)]
        if rows and 2 * sum(map(len, rows)) >= sum(map(len, words)):
            return "key", [(i, z)], _front(s, a, s.index(rows[0], i))      # its lines were put into one
    at = [m.span() for m in _KEY_RUN.finditer(s, a, b) if _mixed(m.group(), 0.3)]
    for i, z in [*zip([x[1] for x in at], [x[0] for x in at[1:]] + [b])]:
        # and its last one, many rows being put into one
        at += [m.span() for m in _KEY_BIT.finditer(s, i, z) if _bit(m.group())]
    at.sort()
    return "other", at, _front(s, a, at[0][0]) if at else ""


def _front(s: str, a: int, i: int) -> str:
    return re.sub(r"[ \d]+", "0", s[a:i]) if i - a <= 300 else ""


def _last_row(s: str, a: int, b: int, fronts: set) -> list:
    """The last, short line of a key in s[a:b]: it has the same in front of it as the lines before, as in
    a log, or it looks made and ends the line, or it stands first and a quote ends it."""
    z = a + len(s[a:b].rstrip(_KEY_BEHIND))
    while z < b and s[z] in "+/=":
        z += 1
    i = z
    while i > a and z - i < 80 and s[i - 1] in _B64:
        i -= 1
    for k in (i, i + 1) if i > a and s[i - 1] == "\\" else (i,):
        t = s[k:z]
        if t and (_front(s, a, k) in fronts or _bit(t)):
            return [(k, z)]
    for m in itertools.islice(_KEY_SIGNS.finditer(s, a, b), 40):   # the same in front and behind
        if m.end() > m.start() and (_front(s, a, m.start()), _front(s, m.end(), b)) in fronts:
            return [m.span()]
    i = _KEY_ROUND.match(s, a, b).end()
    z = _KEY_SIGNS.match(s, i, b).end()
    return [(i, z)] if z - i > 1 and s[z:z + 1] in ("\"", "'", "\\") and not _KEY_PLAIN.fullmatch(s, i, z) else []


def _lines(s: str, a: int, b: int):
    for m in _KEY_ROW.finditer(s, a, b):
        yield a, m.start()
        a = m.end()
    yield a, b


_KEY_WORDS = ("word", "name")


def _between(s: str, a: int, b: int, closed: bool) -> list | None:
    """What goes of s[a:b], the text behind the first mark of a private key: [(from, to, joined to the
    first mark, joined to the last)]. None: all of it. Without its last mark (`closed` False) it goes as
    far as the lines look like a key's; what stands in front of its first row may be of another make."""
    got, fronts, seen, words = [], set(), False, 0         # seen: letters of a key
    for x, y in _lines(s, a, b):
        sort, spans, front = _key_line(s, x, y)
        if sort == "other":
            if spans or seen:
                spans = spans + _last_row(s, spans[-1][1] if spans else x, y, fronts)
            if spans and len(spans) < 3 and len(fronts) < 8 and _front(s, spans[0][1], y):
                fronts.add((_front(s, x, spans[0][0]), _front(s, spans[0][1], y)))
        if front and len(fronts) < 4:
            fronts.add(front)
        seen = seen or sort == "key" or sort == "other" and bool(spans)
        words += sort in _KEY_WORDS
        got.append([sort, spans])
        if not closed and (sort == "other" and not spans and (seen or len(got) > 8) or words > 1):
            got[-1] = ["other", spans if sort == "other" else []]
            break
    if not seen and words > 1:                             # one word may be a key cut short, a list is none
        got = [["other", []] if g[0] in _KEY_WORDS else g for g in got]
    keys = sum(z - i for sort, at in got if sort == "key" for i, z in at)
    others = any(g[0] == "other" for g in got)
    if closed and not others:
        return None if any(g[0] for g in got) or not _KEY_ROW.sub("", s[a:b]).strip() else []
    # a key with something else in it, or something else with a key in it
    real = closed and keys and keys >= sum(not c.isspace() for c in s[a:b]) - keys
    full = [g for g in got if g[0]]
    take, first = [], not closed
    for n, (sort, at) in enumerate(full):
        before, after = (full[k][0] if 0 <= k < len(full) else "" for k in (n - 1, n + 1))
        first = first and sort != "other"
        if sort in _KEY_WORDS:
            yes = real or sort == "name" and before == "key"
        elif sort == "head":
            yes = real or first or n == 0 or {"key", "head"} & {before, after}
        elif sort == "short":
            yes = real or first or "key" in (before, after) or (n == 0 or seen) and (
                at[0][1] - at[0][0] > 15 or _bit(s[at[0][0]:at[0][1]]))
        else:
            yes = True
        take.append(yes)
    out, join = [], True                                   # join: nothing stayed since the last one
    for (sort, at), yes in zip(full, take):
        if sort == "other":
            out += [[i, z, False, False] for i, z in at]
            join = False
        elif not yes:
            join = False
        else:
            if join and out:
                out[-1][1] = at[-1][1]
            else:
                out.append([at[0][0], at[-1][1], join, False])
            join = True
    if out and join and closed:
        out[-1][3] = True
    return out


def _before(s: str, least: int, end: int) -> list:
    """What goes of s[least:end], in front of the last mark of a private key that lost its first one:
    [[from, to]], the last of them up to `end`."""
    last, more, got, join = end, [], 0, True
    for m, z in _back(s, least, end):
        sort, at, _ = _key_line(s, m, z)
        if sort == "other":
            if not at:
                break
            if join and not s[at[-1][1]:z].strip(_KEY_BEHIND):  # the first line, something in front of it
                last = at.pop()[0]
            more += reversed(at)                            # or a log
            got, join = got + 32, False
        elif sort:
            if sort != "head" and got > 4 and at[0][1] - at[0][0] < 16 or not join:
                break
            last = at[0][0]
            got += at[0][1] - at[0][0] if sort != "head" else 0
    i = _tail(s, least, end)
    if got < 24:
        return [[i, end]] if i < end else []
    last = min(i, last)
    return [[x, y] for x, y in reversed(more) if y <= last] + [[last, end]]


def _back(s: str, least: int, end: int):
    """The lines of s[least:end], the last one first."""
    while True:
        i = end
        while i > least and s[i - 1] not in "\r\n" and not (s[i - 1] in "nr" and i - 1 > least and s[i - 2] == "\\"):
            i -= 1
        yield i, end
        if i <= least:
            return
        end = i - 1
        while s[i - 1] in "nr" and end > least and s[end - 1] == "\\":
            end -= 1


PIECE = 65536
_ITEM = re.compile(r"[ \t]{0,40}-[ \t]{1,40}\S{4}[^\r\n]{0,600}\r?(?=\n|\Z)")
_SAID = re.compile(r"(?i)" + _NAMES + r"[ \t]{0,9}\Z")
_SAID_TWICE = re.compile(r"(?i)" + _NAMES + r"[ \t]{0,40}[:=][ \t]{0,40}" + _NAMES + r"\Z")
_LIST = re.compile(r"(?i)\b(?:tokens|secrets|passwords|api_?keys|credentials)[\"']?[ \t]{0,40}:[ \t]{0,40}\r?\Z")


def _list_goes_on(s: str, i: int) -> bool:
    """Whether the line break at `i` stands inside a list of secrets."""
    if not _ITEM.match(s, i + 1):
        return False
    for _ in range(200):
        a = s.rfind("\n", 0, i) + 1
        if not _ITEM.match(s, a):
            return bool(_LIST.search(s[max(a, i - 200):i]))
        i = a - 1
        if i < 0:
            break
    return False


def _pieces(s: str) -> list[str]:
    """A long text in pieces, cut after a line break that no pattern but the private key's can
    match across (v0.181.372). One search over 1 MB holds Python for 80 ms, and with it every
    stream of the router; between two pieces other threads get their turn."""
    if len(s) <= PIECE * 2:
        return [s]
    out, a = [], 0
    while len(s) - a > PIECE * 2:
        i = s.find("\n", a + PIECE)
        while i >= 0:
            before = s[max(a, i - 200):i].rstrip()
            after = s[i:i + 200].lstrip()
            # a match goes over a line break only next to its ":" or "=", after "bearer" and the
            # like, and in a list of them
            if before and after and before[-1] not in ":=\"'|>" and after[0] not in ":=\"'" \
                    and not before.lower().endswith(_SCHEMES) and before[-2:] not in ("|-", "|+", ">-", ">+") \
                    and not _SAID_TWICE.search(before) \
                    and not _list_goes_on(s, i):
                break
            i = s.find("\n", i + 1)
        if i < 0:
            break
        out.append(s[a:i + 1])
        a = i + 1
    out.append(s[a:])
    return out


_RUN = [_ready(*x) for x in PATTERNS[1:]]

# a word right behind a mark that took a name along: after a header on the same line or the next, and
# after another value on its line
_BESIDE = re.compile(r"(?im)((?:^[ \t]*(?:authorization|cookie|set-cookie|x-api-key)[ \t]*:[ \t]*\[REDACTED:(auth-header)\]"
                     r"(?:[ \t]{1,40}|[ \t]{0,40}\r?\n[ \t]{0,40}(?:=[ \t]{0,40})?)|"
                     r"[:=][ \t]{0,40}\[REDACTED:(?:secret|roblox-cookie)\][ \t]{1,40})[\"']?)"
                     r"([^\s\"',;:=\[\]<>(){}\\]{8,400}={0,2})(?=[\s\"',;]|\Z)")


# base64 with a sign in it that no path has
_BASE64 = re.compile(r"(?=.*[A-Z])(?=.*[a-z])(?=.*[0-9/+])(?=.*(?:\+|=\Z))[A-Za-z0-9+/]{16,}={0,2}")
_ORDINARY = re.compile(r".*/.*|.*\.[A-Za-z]{1,5}|[0-9a-fA-F]{40}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}|(?:\D*\d){0,2}\D*")


# the number of a call or a record: req_011CYaB7
_AN_ID = re.compile(r"[A-Za-z]{2,10}[_\-].*")
# a name in a program: v2Build3Fix4
_A_TITLE = re.compile(r"(?:v\d{1,3})?(?:[A-Z]?[a-z]{2,}\d{0,4})+")


def _made(v: str) -> bool:
    """Whether a word without a name of its own is a secret: nobody would write it, and it is no path,
    file, number of a commit, of a record or of a call."""
    v = v.strip(",;")
    return bool(_BASE64.fullmatch(v)) or _looks_made(v) and v not in (v.lower(), v.upper()) and \
        not any(x.fullmatch(v) for x in (_ORDINARY, _AN_ID, _PROGRAM, _A_TITLE))


def _beside(s: str, path: str, f: "Findings") -> str:
    """Takes out a value without its name behind the mark of a header, on the same line, when no person
    would write such a word and it is no path, file, number of a commit or UUID. With `f.perhaps`
    nothing is taken out: it is told of the others that may be a value, the next line's too."""
    perhaps = getattr(f, "perhaps", False)

    def one(m):
        v = m.group(3)
        coded = bool(_BASE64.fullmatch(v))
        if v[-1] == "=" and not coded:
            return m.group()
        made = bool(m.group(2)) and "\n" not in m.group(1) and (coded or _looks_made(v) and not _ORDINARY.fullmatch(v))
        if made is not perhaps and (made or coded or _looks_made(v) or _like_secret(v)):
            f.add("beside-a-mark", path, v)
        return m.group(1) + TOKEN.format(kind="secret") if made and not perhaps else m.group()
    return _BESIDE.sub(one, s) if "[REDACTED:" in s else s


@dataclass
class Findings:
    items: list[dict] = field(default_factory=list)

    def add(self, kind: str, path: str, value: str = "") -> None:
        """`value` is not kept: cleaning_count.py counts with it."""
        self.items.append({"kind": kind, "path": path})

    @property
    def count(self) -> int:
        return len(self.items)

    def kinds(self) -> dict:
        out: dict = {}
        for i in self.items:
            out[i["kind"]] = out.get(i["kind"], 0) + 1
        return out

    def status(self) -> str:
        return "clean" if not self.items else "redacted"


class Redactor:
    def __init__(self, known_secrets: Iterable[str] = (), allowed_email_domains: Iterable[str] = (),
                 redact_emails: bool = True):
        self.known = sorted({f for s in known_secrets if s and len(s) >= 6 for x in (str(s), *_quoted(str(s))) for f in _forms(x)},
                            key=len, reverse=True)
        self.begins = sorted({k[:m.start()] for k in self.known for m in re.finditer(r"\s+", k) if m.start() >= 6},
                             key=len, reverse=True)
        self.allowed = {d.lower().lstrip("@") for d in allowed_email_domains}
        self.redact_emails = redact_emails

    def text(self, s: str, path: str = "", f: Findings | None = None) -> str:
        if not s or not isinstance(s, str):
            return s
        f = f if f is not None else Findings()
        if getattr(f, "perhaps", False):
            _beside(s, path, f)                # as it stands there, before this finds anything
            f.perhaps = False
            try:
                return self.text(s, path, f)
            finally:
                f.perhaps = True
        for k in self.known:
            if k in s:
                f.add("known-secret", path, k)
                if k[-1].isdigit():
                    s = _numbers(s, [k])[0]
                s = s.replace(k, TOKEN.format(kind="known-secret"))
        for k in self.begins:                  # one of several words, of which a cut left the first
            e = s.rstrip()
            if e.endswith(k) and not e[-len(k) - 1:-len(k)].isalnum():
                f.add("known-secret", path, k)
                s = e[:-len(k)] + TOKEN.format(kind="known-secret") + s[len(e):]
                break
        out = []
        for x in _pieces(self._keys(s, path, f)):
            for _ in range(5):                 # what was found can have hidden something beside it
                n = f.count
                x = self._patterns(x, path, f)
                if f.count == n:
                    break
            out.append(x)
        return _beside("".join(out), path, f)

    @staticmethod
    def _keys(s: str, path: str, f: Findings) -> str:
        """Private keys, over all their lines. What stands between the two marks and is no part of a key
        stays; one without its end goes as far as it looks like a key."""
        if "PRIVATE KEY" not in s:
            return s
        kind, go = PATTERNS[0][0], []                      # go: [from, to] of what goes
        marks = sorted([(*m.span(), True) for m in PATTERNS[0][1].finditer(s)]
                       + [(*m.span(), False) for m in _KEY_END.finditer(s)])
        at = open_ = 0                                     # open_: the mark in front was taken up to here
        for n, (a, b, begin) in enumerate(marks):
            if not begin:
                if not open_:
                    got = _before(s, at, a)
                    go += got
                    if got:
                        go[-1][1] = b
                at, open_ = b, 0
                continue
            c, _, more = marks[n + 1] if n + 1 < len(marks) else (len(s), 0, True)
            closed = not more and c - b <= 20000
            got = _between(s, b, c, closed)
            go.append([a, b])
            if got is None:
                go[-1][1] = marks[n + 1][1]
            else:
                for i, z, first, last in got:
                    if first:
                        go[-1][1] = z
                    else:
                        go.append([i, z])
                if closed and got and got[-1][3]:
                    go[-1][1] = marks[n + 1][1]
                elif closed:
                    go.append([*marks[n + 1][:2]])
            at, open_ = go[-1][1], closed
        out, at = [], 0
        for a, b in go:
            f.add(kind, path, s[a:b])
            out += [s[at:a], TOKEN.format(kind=kind)]
            at = b
        return "".join([*out, s[at:]])

    @staticmethod
    def _is_secret(kind: str, head: str, v: str, after: str = "", before: str = "") -> bool:
        """Whether what stands at the place of a value is one. `head` is the name in front of it."""
        bare = _MARK.sub("", v)
        if _SAFE_VALUES.match(v.strip()) or bare != v and sum(c.isalnum() for c in bare) < 4:
            return False
        if kind in ("assignment", "variable", "quoted", "call") and (
                re.fullmatch(r"[A-Za-z_]+", v) and secret_field(v) or "]" in head and head[-1:] not in "\"'" and kind != "quoted"):
            return False                       # the name of a field or a variable; a place in a table that is set
        if kind == "made":
            return _made(v)
        if kind == "twice":
            return bool(_SAID.search(before)) and _made(v)
        if kind == "words":
            return not before[-1:].strip("\"' \t\r\n") and len(v.split()) > 1 and any(_made(w) for w in v.split())
        if kind == "login" and v[-1:] == ":" and "\n" in head:
            return False                       # the next header
        if kind == "option" and not _looks_made(v) and (_A_NAME.fullmatch(v) or _NO_SECRET_OPTION.search(head)):
            return False                       # the name of a variable; a count, a file or a word
        if kind == "option" and _PERHAPS_OPTION.search(head) and (not _looks_made(v) or _A_FILE.fullmatch(v)):
            return False
        low = head.lower()
        sure, mine = bool(_SURE_TEXT.search(low)), bool(_PASSWORD_TEXT.search(low))
        if not sure and kind in ("quoted", "assignment") and (v.isdigit() or _NO_SECRET.search(_words(
                re.search(r"[\w\-]*\Z", before).group(0) + re.match(r"\w*", head).group(0)))):
            return False                       # a count, or a place in a list
        if kind == "quoted":
            if re.match(r"[,:}\]]+\s*(?:[\"{\[\d]|\Z)", v):
                return False                   # the text before ended here, this is the JSON around it
            if not sure and "credential" in low:
                return _like_secret(v)
            return len(v) >= (4 if mine else 6) and (mine or v.count(" ") <= (1 if sure else 0))
        if kind == "plural":
            return _looks_made(v) or mine and _like_secret(v)
        if kind == "maybe":
            return _like_secret(v) or sure and low.startswith("setx")
        if kind == "call":
            if "securestring" in low or "pscredential" in low:
                return not v.startswith("$")
            return v.count(" ") < 2 if sure else _like_secret(v)
        if kind == "variable" and "SetE" not in head:
            return not re.match(r"[A-Za-z0-9_]*KEY\b", head) or sure or _looks_made(v)
        if kind == "assignment" and not sure:
            if "credential" in low:
                return _like_secret(v)
            # in quotes and of several words: a sentence; else perhaps a piece of a program
            return _like_secret(v) or not (head[-1:] in "\"'" and after[:1] in " \t" and after) and not _PROGRAM.fullmatch(v)
        return True

    def _found(self, kind: str, m: re.Match, s: str, path: str, f: Findings) -> list[tuple]:
        """What a pattern found: [(from, to, what stands there instead)]."""
        i, j = m.span()
        head = s[i:m.end(1)] if m.re.groups else ""
        before = s[max(0, i - 24):i]
        if kind == "quoted":
            z = _closes(s, j, m.end(2) - m.start(2), s[j - 1])
            v = s[j:z] if z > 0 else ""
            if not v or not self._is_secret(kind, head, v, "", before):
                return []
            f.add("assignment", path, v)
            return [(j, z, TOKEN.format(kind="secret"))]
        if kind in _VALUED:
            a, v, quote = m.start(2), s[m.start(2):m.end(2)], ""
            if kind == "made" and head[:3].lower() in ("log", "net") and not _COMMAND.fullmatch(s, max(s.rfind("\n", 0, i) + 1, i - 250), i):
                return []                          # a word in a sentence
            if kind in ("assignment", "variable") and head[-1:] not in "\"'" and not _MARK.search(v):
                while v and v[-1] in _OPENS and v.count(v[-1]) > v.count(_OPENS[v[-1]]):
                    v = v[:-1]                                 # JSON or a program around it
                number = re.search(r'(\\*)"\s*:\s*\Z', head) if v.isdigit() else None
                quote = number.group(1) + '"' if number else ""
            if len(v) < 4 or not self._is_secret(kind, head, v, s[j:j + 1], before):
                return []
            f.add(kind if kind not in ("maybe", "call", "phrase", "plural", "made", "twice", "words") else "assignment", path, v)
            return [(a, a + len(v), quote + TOKEN.format(kind="secret") + quote)]
        if kind == "list":
            out = []
            for x in re.finditer(r"(?m)^[ \t]*-[ \t]+[\"']?([^\s\"']*[^\s\"';,])", s[m.start(2):m.end(2)]):
                v, a = x.group(1), m.start(2) + x.start(1)
                if self._is_secret("maybe", head, v) or _PASSWORD_TEXT.search(head.lower()) and not _MARK.search(v):
                    f.add("assignment", path, v)
                    out.append((a, a + len(v), TOKEN.format(kind="secret")))
            return out
        if kind == "jwt":
            x = re.search(r"(?:\b|(?<=\A[nrt]))eyJ[A-Za-z0-9_\-]{10,}\Z", head)
            if not x:
                return []
            i += x.start()
        elif kind == "cookie" or kind == "auth-header":
            i = m.end(1)
            t = _TAIL.search(s[i:j]) if kind == "auth-header" else None
            if t and _names_one(t.group(1)) and re.match(r"\s*\S" if t.group(2) else r"\s{0,40}[:=]", s[j:j + 200]):
                j = i + t.start()                      # its value stands on the next line
            v = s[i:j].strip()
            if not v or kind == "auth-header" and v.startswith("[REDACTED:auth-header]") or _MARK.fullmatch(v) or v.lower() in _SCHEMES:
                return []
            kind, j = "auth-header", i + len(s[i:j].rstrip()) if t else j
        else:
            i += len(head)
        f.add(kind, path, s[i:j])
        return [(i, j, TOKEN.format(kind=kind))]

    def _patterns(self, s: str, path: str, f: Findings) -> str:
        for kind, rx, small, needs in _RUN:
            low = s.lower()
            if needs and not any(x in low for x in needs):
                continue
            if small and len(low) != len(s):                   # a letter that is longer when it is small
                low = re.sub("[A-Z]+", lambda m: m.group(0).lower(), s)
            out, at, pos = [], 0, 0
            while m := rx.search(low if small else s, pos):
                pos = max(m.end(), m.start() + 1)
                if m.start() < at:
                    continue
                a = m.start(2) if kind in _VALUED else m.end(1) if kind in ("bearer", "roblox-cookie", "cookie") and rx.groups else -1
                if a > m.start() and "://" not in s[m.start():a] and _is_name(s[a:m.end()], s[m.end():m.end() + 120]):
                    pos = a                                    # the name of another one: its value comes behind it
                    continue
                for i, j, mark in self._found(kind, m, s, path, f):
                    if _escaped(s, i):
                        i += 1
                    out += [s[at:i], mark]
                    at = j
            if out:
                s = "".join([*out, s[at:]])
        if self.redact_emails and "@" in s:
            def esub(m):
                dom = m.group(0).split("@", 1)[1].lower()
                nxt = m.string[m.end():m.end() + 2]
                if _CAPTURE_NAME.fullmatch(m.group(0)) and not (
                        nxt[:1] in ("@", "-", "_") or (nxt[:1] == "." and nxt[1:2].isalnum())):
                    return m.group(0)
                if dom in self.allowed or any(dom.endswith("." + a) for a in self.allowed):
                    return m.group(0)
                if _escaped(m.string, m.start()):
                    if m.group(0)[1] == "@":
                        return m.group(0)
                    f.add("email", path, m.group(0)[1:])
                    return m.group(0)[0] + TOKEN.format(kind="email")       # the letter of a \\n
                f.add("email", path, m.group(0))
                return TOKEN.format(kind="email")
            s = EMAIL.sub(esub, s)
        return s

    def obj(self, o: Any, path: str = "$", f: Findings | None = None) -> tuple[Any, Findings]:
        """Redact a JSON-like structure. Header-like keys are dropped outright. A text that is JSON
        itself is read as such: what a field is called counts there too."""
        f = f if f is not None else Findings()

        def blank(x, p, least, sure, inside):
            """What stands under a secret's name: every text in it. `sure`: the name holds nothing else."""
            if isinstance(x, dict):
                out = {}
                for k, v in x.items():
                    out[key(k, p, x, out)] = named(k, v, f"{p}.{k}", inside) if secret_field(k) else \
                        blank(v, f"{p}.{k}", least, sure, inside)
                return out
            if isinstance(x, (list, tuple)):
                return [blank(v, f"{p}[{i}]", least, sure, inside) for i, v in enumerate(x)]
            number = None
            if isinstance(x, int) and not isinstance(x, bool) and sure:
                number, x = x, str(x)
            elif not isinstance(x, str):
                return x
            v = x.strip()
            if len(x) < least or _SAFE_VALUES.match(v) or _A_NAME.fullmatch(x) or not (
                    _like_secret(v) or sure and (least < 6 or v.count(" ") < 2)):
                new = walk(x, p, inside)
                return new if number is None or new != x else number       # what stays is a number still
            f.add("field", p, x)
            return TOKEN.format(kind="secret")

        def named(name, x, p, inside, sure=False):
            """A value under a name that says it is a secret."""
            w = _words(name)
            least, sure = 4 if _PASSWORD.search(w) else 6, sure or bool(_SURE.search(w))
            if isinstance(x, dict) and (str(x.get("type")) in _SCHEMA or "$ref" in x or "anyOf" in x
                                        or "oneOf" in x or isinstance(x.get("type"), list)):
                # the description of a field, not its value
                return {k: blank(v, f"{p}.{k}", least, sure, inside) if k in (
                    "default", "const", "example", "examples", "value") else walk(v, f"{p}.{k}", inside)
                    for k, v in x.items()}
            return blank(x, p, least, sure, inside)

        def key(k, p, *there):
            """The name of a field can be a secret itself. Two of them never get one name."""
            new = self.text(k, p, f) if isinstance(k, str) and len(k) >= 6 else k
            return k if new == k else _free(new, {n for d in there for n in d})

        def walk(x, p, inside=False):
            if isinstance(x, dict):
                out = {}
                said = next((x[k] for k in _LABELS if isinstance(x.get(k), str) and len(x[k]) <= 80
                             and secret_field(x[k])), None) if any(k in x for k in _VALUES) else None
                who = any(k in x for k in ("user", "username", "login", "email"))
                for k, v in x.items():
                    n = key(k, p, x, out)
                    q = f"{p}.{n}"
                    if str(k).lower() in DROP_KEYS and not inside:
                        f.add("dropped-header", q, v if isinstance(v, str) else json.dumps(v, default=str))
                    elif str(k).lower() in DROP_KEYS and isinstance(v, (str, list)):
                        # in a text that is JSON the field stays, without what it holds
                        out[n] = blank(v, q, 4, True, inside)
                    elif (secret_field(k) and "logprob" not in x) or (who and str(k).lower() == "pass"):
                        out[n] = named(k if secret_field(k) else "password", v, q, inside)
                    elif said is not None and k in _VALUES:
                        out[n] = named(said, v, q, inside)
                    else:
                        out[n] = walk(v, q, inside)
                return out
            if isinstance(x, (list, tuple)):
                return [named(x[i - 1], v, f"{p}[{i}]", inside, True) if i and isinstance(v, str)
                        and isinstance(x[i - 1], str) and _OPTION.fullmatch(x[i - 1]) else
                        walk(v, f"{p}[{i}]", inside) for i, v in enumerate(x)]
            if isinstance(x, str):
                return in_json(x, p)
            if isinstance(x, (int, float)) and not isinstance(x, bool) and len(str(x)) >= 6 and str(x) in self.known:
                f.add("known-secret", p, str(x))
                return TOKEN.format(kind="known-secret")
            return x

        def again(o, t, p, as_it_is=False):
            """A piece of JSON, read as `o`, without secrets; None when none was in it. RecursionError
            when it is too deep to look through."""
            n, had = f.count, len(f.items)
            try:
                new = walk(o, p, True)
                if as_it_is and f.count > n and (s := _instead(t, o, new)):
                    return s
                o = new
                deep = re.match(r"[{\[]\r?\n([ \t]{1,16})", t)
                return None if f.count == n else json.dumps(
                    o, ensure_ascii=t.isascii() and "\\u" in t, indent=deep and deep.group(1),
                    separators=None if deep or re.search(r'"\s*: ', t) else (",", ":"))
            except RecursionError:
                del f.items[had:]
                raise

        def in_json(s, p):
            t = s.strip()
            if t[:1] + t[-1:] in ("{}", "[]", '""') and len(t) > 1:
                try:
                    o = json.loads(t, object_pairs_hook=_once)
                    new = again(o, t, p, True)
                    i = s.index(t)
                    return s if new is None else s[:i] + new + s[i + len(t):]
                except (ValueError, RecursionError):
                    pass
            return self.text(pieces(s, p), p, f)

        def pieces(s, p):
            """A text with JSON somewhere in it: a line of a log, the answer of a server, a program."""
            if '"' not in s or not (self.known and "\\u" in s or any(x in s.lower() for x in _NAMED)):
                return s
            out, at, left = [], 0, 4 * len(s) + 100_000
            for m in _BEGINS.finditer(s):
                if m.start() < at:
                    continue
                if left <= 0:                      # no text takes longer than its length asks for
                    break
                o, end, took = _json_at(_JSON.raw_decode, s, m.start())
                left -= took
                if not end:
                    continue
                try:
                    new = again(o, s[m.start():end], p, True)
                except RecursionError:
                    continue
                if new is not None:
                    out += [s[at:m.start()], new]
                    at = end
                elif s[m.start()] == "{":          # nothing in it: what is inside needs no second look
                    out.append(s[at:end])
                    at = end
            return "".join([*out, s[at:]])
        try:
            return walk(o, path), f
        except RecursionError:                     # never into the call it belongs to
            f.add("nested-too-deep", path)
            return TOKEN.format(kind="nested-too-deep"), f


def _once(pairs: list) -> dict:
    """A name that stands twice would hide what its first value is."""
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("a name stands twice")
    return out


def _leaves(o: Any):
    """What stands in JSON besides its signs, in the order of the text: names, texts, numbers, words."""
    todo = [o]
    while todo:
        x = todo.pop()
        if isinstance(x, dict):
            todo += [y for k, v in reversed(x.items()) for y in (v, k)]
        elif isinstance(x, list):
            todo += reversed(x)
        else:
            yield x


def _instead(t: str, o: Any, new: Any) -> str:
    """The JSON text `t`, read as `o`, holding `new`: what changed is put in its place, everything else
    stays letter for letter, numbers too. "" when that does not give `new`."""
    was, now = list(_leaves(o)), list(_leaves(new))
    places = list(_LEAF.finditer(t))
    if not len(was) == len(now) == len(places):
        return ""
    out, at = [], 0
    for m, a, b in zip(places, was, now):
        if a is not b and (type(a) is not type(b) or a != b):
            out += [t[at:m.start()], json.dumps(b, ensure_ascii=t.isascii() or isinstance(b, str) and not _writes(b))]
            at = m.end()
    s = "".join([*out, t[at:]])
    try:
        return s if repr(json.loads(s)) == repr(new) else ""
    except (ValueError, RecursionError):
        return ""


_JSON = json.JSONDecoder(object_pairs_hook=_once)
# where JSON can begin in a text: an object, or a text that holds one
_BEGINS = re.compile(r'\{\s{0,200}"|"[ \t]{0,9}[\[{](?=(?:[ \[{]|\\[nrt]){0,40}\\")')


def scan(o: Any, known_secrets: Iterable[str] = ()) -> Findings:
    """Findings only (export-time validation): nothing should be found in a
    record that was already redacted."""
    _, f = Redactor(known_secrets).obj(o)
    return Findings([i for i in f.items if i["kind"] != "dropped-header"])
