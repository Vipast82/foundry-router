"""What would become public between two commits, looked through for what must not be.

Every commit the new version has and the base has not is read by itself: a push publishes the
commits in between too, so a key that came in one commit and left in the next is public. Looked
at are the added lines (a line no parent's version of that file has), the file names, the commit
messages, the names and messages of the tags v... on those commits, and people the base does not know.

    secret           a key, token, private key or password in one of the usual forms
    private          a word of the private list
    address          an IP or hardware address
    mail             a mail address
    home folder      a folder of a named user

The private list is a file outside the repository (docs/SELFBUILD.md says how it is made). Without
one there is no answer: a missing, empty or unreadable list is an error, never "clean". A finding shows where
it is with the finding itself cut out; for a word of the list it names the list's line.

One line can be allowed, with a reason, in a second file beside the list: also outside, so the
version looked at can never allow itself. That holds for addresses, mail and home folders only. A
secret or a word of the list cannot be allowed.
"""
from __future__ import annotations

import codecs
import hashlib
import ipaddress
import os
import re
import unicodedata

from . import git

NAMES_ENV = "FOUNDRY_SCAN_NAMES"
NAMES_FILE = os.path.join("~", ".foundry-selfbuild", "private-names.txt")
ALLOW_FILE = "scan-allow.txt"                       # beside the list
KEY_FILE = "scan-key.txt"                           # beside the list: what the ids are made with
ALLOWABLE = ("address", "mail", "home folder")
SHOWN = 200                                         # findings in the text report
AROUND = 40                                         # characters kept on each side of a finding
ID = re.compile(r"[0-9a-f]{20}\Z")

# ------------------------------------------------------------------ secrets, by their form

_T = r"(?<![A-Za-z0-9])"
FORMS = tuple((name, re.compile(rx)) for name, rx in (
    ("a GitHub token", _T + r"(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"),
    ("a GitLab token", _T + r"gl(?:pat|dt|rt|ptt)-[A-Za-z0-9_\-]{20,}"),
    ("an API key", _T + r"sk-(?:ant-|proj-|or-|live-|svcacct-)?[A-Za-z0-9_\-]{20,}"),
    ("a payment key", _T + r"(?:[rs]k_live|whsec)_[A-Za-z0-9]{16,}"),
    ("a Foundry key", _T + r"fnd_[A-Za-z0-9_\-]{32,}"),
    ("an AWS key", r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])"),
    ("a Google key", _T + r"(?:AIza[0-9A-Za-z_\-]{30,}|GOCSPX-[0-9A-Za-z_\-]{20,}|ya29\.[0-9A-Za-z_\-]{20,})"),
    ("a Slack token", _T + r"xox[abeoprs]-[A-Za-z0-9\-]{10,}"),
    ("a webhook", r"https://(?:hooks\.slack\.com/(?:services|workflows)/|"
                  r"(?:\w+\.)?discord(?:app)?\.com/api/webhooks/)[A-Za-z0-9/_\-]{16,}"),
    ("a bot token", r"(?<![\w:])\d{8,10}:AA[A-Za-z0-9_\-]{33}(?![\w\-])"),
    ("a Hugging Face token", _T + r"hf_[A-Za-z0-9]{30,}"),
    ("a package token", _T + r"(?:npm_[A-Za-z0-9]{36}|pypi-[A-Za-z0-9_\-]{40,})"),
    ("a network key", _T + r"tskey-[a-z]+-[A-Za-z0-9\-]{16,}"),
    ("a private key", r"AGE-SECRET-KEY-1[0-9A-Z]{50,}"),
    ("a Roblox cookie", r"_\|WARNING:-DO-NOT-SHARE-THIS[^\s\"']{20,}"),
    ("a signed token", _T + r"eyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{8,}"),
))
PEM = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----|PuTTY-User-Key-File-\d")
PEM_BODY = re.compile(r"[A-Za-z0-9+/=]{30}|Proc-Type:|DEK-Info:|Private-Lines:")
PEM_LINES = 120                                     # how far below its first line a key may reach
PEM_NEAR = 600                                      # and its body begins within so many bytes
# a value behind a telling name, and a password inside an address
_NAME = (r"(?i:pass(?:word|wd|phrase|code)?|pwd|secret|token|credential|"
         r"(?:api|access|auth|private|secret|signing|encryption|account)[_\-]?key|apikey)"
         r"(?P<more>[_\-][\w\-]{1,40}|[A-Z0-9]\w{0,40})?")          # PASSWORD_PROD, tokenNas
_VALUE = r"(?:[rbfu]{0,2}(?P<q>[\"'])(?P<quoted>(?:(?!(?P=q)).){8,200})(?P=q)|(?P<bare>[^\s\"'`]{8,200}))"
ASSIGNED = re.compile(_NAME + r"[\"'\]]{0,2}\s*(?::=|=>|[:=])\s*" + _VALUE)
OPTION = re.compile(r"(?<![\w\-])--(?:[a-z]{1,20}-){0,3}" + _NAME + r"\s+" + _VALUE)
# ... unless the name's end says that it is something about a password, not the password
# (as a word of its own: PASSWORD_MIN, tokenMin; not ADMIN)
_ABOUT = (r"(?:names?|files?|paths?|dir|folder|ur[li]|ids?|counts?|limit|max|min|model|types?|"
          r"kind|env|var|field|header|len|length|hash|sha\d*|size|label|title|text|help|hint|note|error|budget|"
          r"usage|used|total|rate|ts|time|ttl|days|at|by|from|version|prefix|pattern|regex|re|rx|cls|class|"
          r"required|set|ok|status|state|mode|source|store|provider|scope|public)$")
ABOUT = re.compile(r"(?:^|[_\-])(?i:" + _ABOUT[:-1] + r")$|(?<=[a-z0-9])"
                   + re.sub(r"(?<=[|:])[a-z]", lambda m: m.group(0).upper(), _ABOUT))
HEADER = re.compile(r"(?i:\b(?:bearer|basic))\s+(?P<v>[A-Za-z0-9._~+/\-]{16,}=*)")
IN_URL = re.compile(r"[a-z][a-z0-9+.\-]{0,30}://[^\s/:@\"'<>{}$]*:"
                    r"(?P<v>(?:[^\s/\"'<>{}$%]|%[0-9A-Fa-f]{2}|\$(?![A-Za-z_{(])){4,})@")
# a made-up value says so, as a word of its own in it
MADE_UP = re.compile(r"(?i)(?<![a-z])(?:example|sample|dummy|fake|made[-_]?up|placeholder|change[-_]?me|"
                     r"redacted|not[-_]?(?:a|the|real)|your)(?![a-z])")


def _varied(v: str) -> bool:
    """More than a filled-in row of the same few characters."""
    return len(set(v[-24:])) >= 8


# a template, a pattern or an address, not a value
_FILLED = re.compile(r"\$\{|\$\(|\{\{|\{[\w.\[\]!:'\"]*\}|<[\w \-.]+>|%\(\w+\)|%[sd]$|^\$\w+$|^%\w+%$|://|"
                     r"\\[nrtdwsSDWb.]|\.\*|\[\^|\(\?|\[[A-Za-z0]-[zZ9]")
_PATH = re.compile(r"(?:~|\.{1,2}|[A-Za-z]:|\$\w+|%\w+%)?(?:[\\/]+[\w.\-]+)+[\\/]*|v?\d+(?:\.\d+)+|[\w.\-]+\.(?i:"
                   r"py|js|css|html?|jsonc?|toml|ya?ml|txt|md|ini|cfg|conf|env|pem|key|crt|cer|pub|db|sqlite|log|sh|ps1|bat|cmd|exe|"
                   r"png|jpe?g|svg|csv|xml|zip|gz|tar|luau?|tsx?|service|sock)")
_SITE = re.compile(r"(?i)[\w.\-]+\.(?:com|org|net|io)")
_CODE = re.compile(r"[A-Za-z_][\w.]*[(\[]|[A-Za-z_][a-z_]*(?:\.[A-Za-z_]\w*)+\d?[,;)\]}]*$|[({\[]")
_ENV = re.compile(r"\s*(?:export\s+|set\s+)?[A-Z][A-Z0-9_]*=")


def _real(v: str, code: bool, quoted: bool) -> bool:
    """Does a value behind a telling name look like the real thing? Letters and digits mixed,
    nothing of a template, a path or a made-up value in it, and of a call where code may stand."""
    if MADE_UP.search(v) or not re.search(r"[A-Za-z]", v) or not re.search(r"\d", v) or len(set(v)) < 6:
        return False
    if " " in v and (len(v.split()) > 3 or not any(
            re.search("[a-z]", w) and re.search("[A-Z]", w) and re.search(r"\d", w) for w in v.split())):
        return False                                  # a sentence
    return not (_FILLED.search(v) or _PATH.fullmatch(v) or not quoted and _SITE.fullmatch(v) or code and _CODE.match(v))


# ------------------------------------------------------------------ addresses, mail, home folders

V4 = re.compile(r"(?<![\w.\-])(\d{1,3}(?:\.\d{1,3}){3})(/\d{1,2})?(?![\w\-]|\.\w)")
V6 = re.compile(r"(?<![\w:.])(?:[0-9a-fA-F]{0,4}:){2,7}[0-9a-fA-F]{0,4}(?![\w:])")
MAC = re.compile(r"(?<![\w:\-])[0-9a-fA-F]{2}(?:([:\-])[0-9a-fA-F]{2})(?:\1[0-9a-fA-F]{2}){4}(?![\w:\-])")
MAIL = re.compile(r"(?<![\w.+\-%@/])([A-Za-z0-9][\w.+\-%]*)@((?:[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,})(?![\w\-])")
# a folder's name goes to the next slash, blanks and all
DASHED = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]--Users-(?P<u>[^\W_][\w.]*)[\w.\-]*")     # a path made into one name
HOME = re.compile(r"(?:[A-Za-z]:|/mnt/[a-z]|/[a-z])?[\\/]+(?:Users|home)[\\/]+"
                  r"(?P<u>[^\W_][\w.\-]*(?:(?: [\w.\-]+){1,4}(?=[\\/])|(?: [^\W\d_a-z][\w.\-]*){1,4})?)")
# documentation, this machine, "any": RFC 5737, 1122, 3849; and ranges named as ranges
_DOC4 = tuple(ipaddress.ip_network(n) for n in (
    "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "127.0.0.0/8", "0.0.0.0/8", "224.0.0.0/3"))
_RANGES = {"10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16", "172.17.0.0/16"}
_KNOWN = {"1.1.1.1", "1.0.0.1", "8.8.8.8", "8.8.4.4", "9.9.9.9", "169.254.169.254"}
_DOC6 = tuple(ipaddress.ip_network(n) for n in ("2001:db8::/32", "3fff::/20"))
_TELL6 = tuple(ipaddress.ip_network(n) for n in ("2000::/3", "fc00::/7", "fe80::/10"))
_NO_MAIL = re.compile(r"(?i)(?:^|\.)(?:example(?:\.(?:com|org|net))?|test|invalid|localhost|local|lan|"
                      r"service|socket|timer|target|mount|slice|scope|png|jpe?g|webp|gif|svg|js|css|py|md|json)$")
_NOBODY = re.compile(r"(?i)^(?:no-?reply|git|user|you|name|someone|me)$")
USERS = {"you", "your", "yourname", "your-name", "user", "username", "name", "me", "someone", "somebody", "public",
         "default", "runner", "runneradmin", "admin", "administrator", "example", "test", "tester", "app", "foundry",
         "x", "u", "a", "b", "root", "node", "linuxbrew", "vscode", "ubuntu"}


def _addresses(line: str):
    for m in V4.finditer(line):
        try:
            ip = ipaddress.ip_address(m.group(1))
        except ValueError:
            continue
        before = line[:m.start()]
        if any(ip in n for n in _DOC4) or m.group(1) in _KNOWN or m.group(0) in _RANGES \
                or m.group(1).endswith(".0.0.0") \
                or not ip.is_private and re.search(r"(?<![A-Za-z])[A-Z][A-Za-z]*/$", before):     # Browser/120.0.1.2
            continue
        yield "address", "an IP address", m.start(1), m.end(1)
    if line.count(":") > 1:
        for m in V6.finditer(line):
            try:
                ip = ipaddress.ip_address(m.group(0))
            except ValueError:
                continue
            if len([x for x in m.group(0).split(":") if x]) >= 3 and any(ip in n for n in _TELL6) \
                    and not any(ip in n for n in _DOC6):
                yield "address", "an IP address", m.start(), m.end()
    for m in MAC.finditer(line):
        if len(set(re.split("[:-]", m.group(0).lower()))) > 2 and not m.group(0).lower().startswith("00:00:5e"):
            yield "address", "a hardware address", m.start(), m.end()
    if "@" in line:
        for m in MAIL.finditer(line):
            if not (_NO_MAIL.search(m.group(2)) or _NOBODY.match(m.group(1))
                    or m.group(2).lower() == "users.noreply.github.com"):
                yield "mail", "a mail address", m.start(), m.end()
    for m in HOME.finditer(line):
        first, *more = m.group("u").split(" ")
        if first.lower().rstrip(".") not in USERS or more and m.group("u") not in ("Default User", "All Users") \
                and all(w[:1].isupper() for w in (first, *more)):
            # shown again from the next slash or quote on: where a name with blanks ends cannot be told
            rest = re.search(r"[\\/\"'`<>|]", line[m.end("u"):])
            yield "home folder", "a user's folder", m.start("u"), m.end("u") + rest.start() if rest else len(line)
    for m in DASHED.finditer(line) if "--Users-" in line else ():
        if m.group("u").lower() not in USERS:
            yield "home folder", "a user's folder", m.start("u"), m.end()


def _secrets(line: str):
    for what, rx in FORMS:
        for m in rx.finditer(line):
            if _varied(m.group(0)):
                yield "secret", what, m.start(), m.end()
    env = bool(_ENV.match(line))
    for rx in (ASSIGNED, OPTION) if "--" in line else (ASSIGNED,):
        for m in rx.finditer(line):
            g = "quoted" if m.group("quoted") else "bare"
            v = m.group(g) if g == "quoted" else m.group(g).rstrip(",;)]}>")
            if len(v) >= 8 and not ABOUT.search(m.group("more") or "") and _real(v, g == "bare" and not env, g == "quoted"):
                yield "secret", "a password or key", m.start(g), m.end(g)
    for rx, what in ((HEADER, "a sign-in header"), (IN_URL, "a password in an address")):
        for m in rx.finditer(line):
            v = m.group("v")
            if not MADE_UP.search(v) and (rx is IN_URL and len(set(v)) > 3 or re.search(r"\d", v) and _varied(v)):
                yield "secret", what, m.start("v"), m.end("v")
    m = PEM.search(line) if "PRIVATE KEY" in line or "PuTTY" in line else None
    if m and PEM_BODY.search(line, m.end()):          # a whole key in one line
        yield "secret", "a private key", m.start(), m.end()


# ------------------------------------------------------------------ the two private files

def _old_windows(e):
    """A byte that is no UTF-8 is read as an old Windows editor meant it: names have such letters."""
    return e.object[e.start:e.end].decode("cp1252", "replace"), e.end


codecs.register_error("foundry_scan", _old_windows)


def decode(raw: bytes, errors: str = "foundry_scan") -> str:
    for bom, enc in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if raw.startswith(bom):
            return raw.decode(enc, "strict" if errors == "strict" else "replace")
    return raw.decode("utf-8", errors)


def plain(line: str) -> str:
    """One way of writing a line: full-width and other look-alike forms, and characters that
    take no room, do not hide a word."""
    return line if line.isascii() else \
        "".join(c for c in unicodedata.normalize("NFKC", line) if unicodedata.category(c) != "Cf")


def _private_file(repo: str, path: str, what: str) -> str:
    """Its text. Outside the repository, or an error: inside it, it is one `git add` from public.
    An entry with a letter that was not read right would never be found, so that is an error too."""
    full = os.path.realpath(os.path.expanduser(path))
    for d in git.folders(repo):
        try:
            if os.path.commonpath([os.path.normcase(full), os.path.normcase(os.path.realpath(d))]) == \
                    os.path.normcase(os.path.realpath(d)):
                raise git.GitError(f"{what} lies inside the repository: move it out ({path})")
        except ValueError:                            # another drive
            continue
    try:
        with open(full, "rb") as f:
            text = decode(f.read(), "strict")
        if "\0" in text or "\ufffd" in text:
            raise UnicodeError
        return text
    except UnicodeError:
        raise git.GitError(f"{what} is not saved as UTF-8, so not every letter in it can be read: "
                           f"save it as UTF-8 ({path})") from None
    except OSError as e:
        raise git.GitError(f"{what} could not be read ({type(e).__name__}): {path}. Without it nothing can be "
                           "called clean; docs/SELFBUILD.md says how it is made") from None


def names(repo: str, path: str) -> list:
    """[(line number, pattern)] of the private list. An error when there is nothing in it."""
    out = []
    for n, raw in enumerate(_private_file(repo, path, "the private list").splitlines(), 1):
        term = plain(raw).strip()
        if not term or term.startswith("#"):
            continue
        if re.search(r"\s#", term):
            raise git.GitError(f"line {n} of the private list has a remark behind the entry: put it on a line of its own")
        if term.startswith("re:"):
            try:
                rx = re.compile(term[3:].strip(), re.I)
            except re.error:
                raise git.GitError(f"line {n} of the private list is not a pattern") from None
            if rx.search(""):
                raise git.GitError(f"line {n} of the private list is a pattern that fits everything")
        else:
            whole, term = term.startswith("="), term.lstrip("=").strip()
            words = [w for w in re.split(r"[\s._\-]+", term) if w]
            if len("".join(words)) < (2 if whole else 3):
                raise git.GitError(f"line {n} of the private list is too short; `=ab` looks for a whole word")
            # a name of several words is found written together, or with any of - _ . between; two
            # numbers are not: 1.2 is not 12
            body = re.escape(words[0])
            for a, b in zip(words, words[1:]):
                body += r"[\s._\-]" + ("+" if a[-1].isdigit() and b[0].isdigit() else "*") + re.escape(b)
            rx = re.compile(r"(?<![^\W_])" + body + r"(?![^\W_])" if whole else body, re.I)
        out.append((n, rx))
    if not out:
        raise git.GitError("the private list is empty: nothing can be called clean without one "
                           "(docs/SELFBUILD.md says how it is made)")
    return out


def allowed(repo: str, path: str, must: bool) -> dict:
    """{id: reason} of the lines allowed knowingly."""
    if not must and not os.path.exists(os.path.expanduser(path)):
        return {}
    out = {}
    for n, line in enumerate(_private_file(repo, path, "the list of allowed lines").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, why = line.partition(" ")
        if not ID.match(key):
            raise git.GitError(f"line {n} of the allowed lines does not begin with the id of a finding")
        if len(why.split()) < 3:
            raise git.GitError(f"line {n} of the allowed lines gives no reason (three words or more)")
        out[key] = why.strip()
    return out


# ------------------------------------------------------------------ the look

def id_key(names_file: str) -> bytes:
    """Random bytes kept beside the private list, made when they are first needed. Without them in
    it, an id could be tried out: there are few addresses, and the line around it is shown."""
    path = os.path.join(os.path.dirname(os.path.realpath(os.path.expanduser(names_file))), KEY_FILE)
    try:
        if not os.path.exists(path):
            try:
                with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="ascii") as f:
                    f.write(os.urandom(32).hex() + "\n")
            except FileExistsError:                   # another scan made it just now
                pass
        with open(path, encoding="ascii") as f:
            key = bytes.fromhex(f.read().strip())
    except (OSError, ValueError) as e:
        raise git.GitError(f"{KEY_FILE} beside the private list could not be made or read ({type(e).__name__}): "
                           "the ids of findings are made with it") from None
    if len(key) < 32:
        raise git.GitError(f"{KEY_FILE} beside the private list is damaged: delete it (lines allowed before get new ids)")
    return key


def line_id(key: bytes, kind: str, where: str, line: str) -> str:
    """Kind, place and the whole line: any change of the line is another id."""
    return hashlib.sha256(key + "\0".join((kind, where, line)).encode("utf-8", "replace")).hexdigest()[:20]


def cut(line: str, spans: list, at: tuple, secret: bool) -> str:
    """The line around `at`, every finding in it cut out."""
    marks = []
    for s, e, label in sorted(spans):
        if marks and s < marks[-1][1]:
            marks[-1] = (marks[-1][0], max(e, marks[-1][1]), marks[-1][2])
        else:
            marks.append((s, e, label))
    left, right = max(0, at[0] - AROUND), min(len(line), at[1] + AROUND)
    out, pos = "", left
    for s, e, label in marks:
        if e <= left or s >= right:
            continue
        out += line[pos:max(pos, s)] + f"[{label}]"
        pos = e
    out += line[pos:right] if pos < right else ""
    if secret:                                        # a piece before it that looks like one more
        out = re.sub(r"[A-Za-z0-9+/_=\-]{20,}", "[cut]", out)
    out = "".join(c if c.isprintable() else " " for c in out).strip()
    return ("..." if left else "") + out + ("..." if right < len(line) else "")


class Look:
    def __init__(self, terms: list, allow: dict, key: bytes):
        self.terms, self.allow, self.key = terms, allow, key
        # entries with a letter outside ASCII: in a file that is no text they need a look of their own
        self.wide = [(n, rx) for n, rx in terms if not rx.pattern.isascii()]
        self.broken = [(n, rx) for n, rx in terms if r"[\s._" in rx.pattern]      # can stand over two lines
        self.found: dict = {}
        self.last: dict = {}

    def spans(self, line: str) -> list:
        """[(start, end, label, kind, what)] of one line. A secret goes to the end of its line:
        where it really ends cannot be told, and the rest of it must not be shown."""
        out: dict = {}
        # a second look with the line ends written in a string as what they are: a\nb is not "nb"
        for x in dict.fromkeys((line, re.sub(r"\\[nrt]", "  ", line))):
            out.update(dict.fromkeys((s, len(x), "cut", kind, what) for kind, what, s, _ in _secrets(x)))
            out.update(dict.fromkeys((s, e, "cut", kind, what) for kind, what, s, e in _addresses(x)))
            for n, rx in self.terms:
                out.update(dict.fromkeys((m.start(), m.end(), f"private list, line {n}", "private",
                                          f"line {n} of the private list") for m in rx.finditer(x) if m.end() > m.start()))
        return list(out)

    def path(self, path: str) -> str:
        """A file's name as it may be shown."""
        p = "".join(c if c.isprintable() else "?" for c in plain(path))
        sp = self.spans(p)
        return cut(p, [s[:3] for s in sp], (0, len(p)), False) if sp else p

    def add(self, commit: str, where: str, n: int, line: str, spans: list, hide: str = "", only: str = "") -> None:
        """`hide`: shown instead of the line. `only`: the kind that is meant; the other spans are
        only cut out."""
        for kind in dict.fromkeys(s[3] for s in spans if not only or s[3] == only):
            mine = [s for s in spans if s[3] == kind]
            key = line_id(self.key, kind, where, line)
            if key in self.found:
                self.found[key]["commits"] += self.last[key] != commit
                self.last[key] = commit
                continue
            self.last[key] = commit
            self.found[key] = {
                "kind": kind, "what": ", ".join(dict.fromkeys(s[4] for s in mine)),
                "commit": commit, "commits": 1, "where": where, "line": n,
                "text": hide or cut(line, [s[:3] for s in spans], mine[0][:2], any(s[3] == "secret" for s in spans)),
                "allowed": self.allow.get(key, "") if kind in ALLOWABLE else ""}
            if kind in ALLOWABLE:                     # no other has one: it is of no use there
                self.found[key]["id"] = key

    def text(self, commit: str, where: str, lines: list, old: set) -> int:
        """Look at the lines that are not in `old`; how many those are."""
        new, inside = 0, set()
        for n, raw in enumerate(lines):                # a private key goes over many lines
            m = PEM.search(raw) if "PRIVATE KEY" in raw or "PuTTY" in raw else None
            if not m or PEM_BODY.search(raw, m.end()):  # (a whole one in one line is found below)
                continue
            block = lines[n:n + PEM_LINES]
            end = next((i for i, x in enumerate(block) if "-----END" in x), len(block) - 1)
            if PEM_BODY.search("\n".join(block[1:end + 1])) and any(x not in old for x in block[:end + 1]):
                before = plain(raw[:m.start()])
                self.add(commit, where, n + 1, before + "-", [
                    *self.spans(before), (len(before), len(before) + 1, "cut", "secret", "a private key")], only="secret")
                inside |= set(range(n + 2, n + end + 2))
        for n, raw in enumerate(lines, 1):
            if raw in old or not raw.strip():
                continue
            new += 1
            line = plain(raw)
            spans = self.spans(line)
            if spans:
                self.add(commit, where, n, line, spans, hide="[inside a private key]" if n in inside else "")
        for n, (a, b) in enumerate(zip(lines, lines[1:]), 1) if self.broken else ():
            if a in old and b in old or not a.strip() or not b.strip():
                continue
            a, b = plain(a).rstrip(" \t\"'\\")[-120:], plain(b).lstrip(" \t\"'#>*/;|-")[:120]
            for t, rx in self.broken:                 # a name that goes on in the next line
                if any(m.start() < len(a) < m.end() - 1 for m in rx.finditer(a + "\n" + b)):
                    self.add(commit, where, n, a + "\n" + b, [(0, 1, "", "private", f"line {t} of the private list")],
                             hide=f"[private list, line {t}, over two lines]")
        return new

    def binary(self, commit: str, where: str, raw: bytes) -> None:
        """No lines in it: the readable runs of its bytes, also of text two bytes wide."""
        seen, copies, hide = set(), (raw, raw.replace(b"\0", b"")), ""
        for data in copies:
            text = data.decode("latin-1")
            for m in PEM.finditer(text):
                if not hide and PEM_BODY.search(text, m.end(), m.end() + PEM_NEAR):
                    hide = "[a file with a private key in it]"
                    self.add(commit, where, 0, "-", [(0, 1, "cut", "secret", "a private key")])
        for data in copies:
            for m in re.finditer(rb"[\x20-\x7e]{2,}", data):
                line = m.group(0).decode("ascii")
                if line in seen:
                    continue
                if len(line) < 6:                     # that short, only a whole piece of text is no chance
                    edge = data[max(0, m.start() - 1):m.start()] + data[m.end():m.end() + 1]
                    if any(c > 31 for c in edge) or not any(rx.fullmatch(line) for _, rx in self.terms):
                        continue
                seen.add(line)
                spans = self.spans(line)
                if spans:
                    self.add(commit, where, 0, line, spans, hide=hide)
        if self.wide:
            for text in (*(d.decode(enc, "replace") for d in copies for enc in ("utf-8", "cp1252")),
                         raw.decode("utf-16-le", "replace"), raw.decode("utf-16-be", "replace")):
                text = unicodedata.normalize("NFKC", text)
                for n, rx in self.wide:
                    if rx.search(text):
                        self.add(commit, where, 0, f"private list, line {n}",
                                 [(0, 1, "", "private", f"line {n} of the private list")], hide=f"[private list, line {n}]")


# its letters are as good as random, and a short name comes up in them by chance
SIGNATURE = re.compile(r"-----BEGIN (PGP|SSH) SIGNATURE-----\n\n?(?:[A-Za-z0-9+/=]{60,76}\n)+"
                       r"(?:[A-Za-z0-9+/=]{1,76}\n){0,2}-----END \1 SIGNATURE-----")


def _lines(raw: bytes) -> list:
    return [x.rstrip("\r") for x in decode(raw).split("\n")]


def _is_binary(raw: bytes) -> bool:
    return b"\0" in raw and not raw.startswith((b"\xff\xfe", b"\xfe\xff"))


def check(repo: str, base: str, head: str, names_file: str = "", allow_file: str = "") -> dict:
    path = names_file or os.environ.get(NAMES_ENV, "").strip() or NAMES_FILE
    terms = names(repo, path)
    beside = allow_file or os.path.join(os.path.dirname(os.path.expanduser(path)), ALLOW_FILE)
    look = Look(terms, allowed(repo, beside, must=bool(allow_file)), id_key(path))
    b, h = git.commit(repo, base), git.commit(repo, head)
    if git.is_shallow(repo):
        raise git.GitError("this copy of the repository does not hold the whole history (a shallow clone): "
                           "what came before cannot be told from what is new")
    public = git.on_a_remote(repo, b)
    if public is False:
        raise git.GitError(f"{b[:12]} is on no remote branch known here, so it is not public yet and would not be looked "
                           "at: name the last commit that was pushed (or run git fetch, when it was pushed elsewhere)")
    todo = git.between(repo, b, h)
    if not todo:
        raise git.GitError(f"{h[:12]} has no commit that {b[:12]} does not have: nothing was looked at")
    known = git.people(repo, b)
    files, lines, binary, modules = set(), 0, set(), set()
    for sha, parents in todo:
        now = git.tree(repo, sha)
        was = [git.tree(repo, p) for p in parents]
        new = [p for p in now if all(w.get(p) != now[p] for w in was)]
        ids = {}
        for p in new:
            mode, obj = now[p].split()
            if mode == "160000":                       # another repository's commit: nothing of it is here
                modules.add(look.path(p))
                continue
            ids[p] = (obj, [w[p].split()[1] for w in was if p in w and not w[p].startswith("160000")])
        blobs = git.objects(repo, [sha, *(x for o, olds in ids.values() for x in (o, *olds))])
        # a line is new when no parent's version of the file has it
        for p, (obj, olds) in ids.items():
            shown, raw = look.path(p), blobs[obj][1]
            files.add(p)
            if not any(p in w for w in was):
                sp = look.spans(plain(p))
                if sp:
                    look.add(sha, "the name of a file", 0, plain(p), sp)
            if obj in olds:                            # only its mode changed
                continue
            if _is_binary(raw):
                binary.add(shown)
                look.binary(sha, shown, raw)
                continue
            old = {x for o in olds for x in _lines(blobs[o][1])}
            lines += look.text(sha, shown, _lines(raw), old)
        who, said = git.parts(decode(blobs[sha][1]))
        for role, name in who:
            if name not in known:
                sp = look.spans(plain(name))
                if sp:
                    look.add(sha, f"the {role} of a commit", 0, plain(name), sp)
        lines += look.text(sha, "a commit message", said.split("\n"), set())
    for tag, raw in git.tags_between(repo, b, h):
        shown = look.path(tag)
        sp = look.spans(plain(tag))
        if sp:
            look.add(h, "the name of a tag", 0, plain(tag), sp)
        who, said = git.parts(decode(raw))
        for role, name in who:
            sp = look.spans(plain(name)) if name not in known else []
            if sp:
                look.add(h, f"who made the tag {shown}", 0, plain(name), sp)
        lines += look.text(h, f"the message of the tag {shown}", SIGNATURE.sub("", said).split("\n"), set())
    rows = sorted(look.found.values(), key=lambda r: (bool(r["allowed"]), r["kind"] != "secret", r["where"], r["line"]))
    bad = [r for r in rows if not r["allowed"]]
    used = {r["id"] for r in rows if r["allowed"]}
    return {"ok": not bad, "base": b, "head": h, "base_public": public, "findings": bad, "allowed": [r for r in rows if r["allowed"]],
            "looked_at": {"commits": len(todo), "files": len(files), "lines": lines, "terms": len(terms)},
            "binary": sorted(binary), "submodules": sorted(modules), "allowed_unused": sorted(set(look.allow) - used)}


def text(rep: dict) -> str:
    n, at = len(rep["findings"]), rep["looked_at"]
    out = [f"Scan {rep['base'][:12]} -> {rep['head'][:12]}: "
           + ("nothing found." if rep["ok"] else f"{n} finding{'' if n == 1 else 's'}. Do not publish this."),
           f"  looked at {at['commits']} commits, {at['files']} files, {at['lines']} new lines, "
           f"with {at['terms']} entries of the private list"]
    if not rep["base_public"]:
        out += ["  NOTE: no remote branch is known here, so nothing says that the first of the two is public.",
                "  It was not looked at, nor anything before it."]

    def row(r):
        place = r["where"] + (f":{r['line']}" if r["line"] else "")
        more = f" (and {r['commits'] - 1} more commits)" if r["commits"] > 1 else ""
        return f"{r['commit'][:12]}{more}  {place}  {r['what']}\n          {r['text']}"
    for r in rep["findings"][:SHOWN]:
        out.append(f"  FOUND {r['kind']}: {row(r)}")
        if r["kind"] in ALLOWABLE:
            out.append(f"          id {r['id']}")
    if n > SHOWN:
        out.append(f"  ... and {n - SHOWN} more")
    out += [f"  allowed {r['kind']}: {row(r)}\n          because: {r['allowed']}" for r in rep["allowed"]]
    if rep["binary"]:
        out.append(f"  {len(rep['binary'])} files are no text; only readable pieces of their bytes were looked at, "
                   "not what a picture shows:")
        out += [f"    {p}" for p in rep["binary"][:40]]
        if len(rep["binary"]) > 40:
            out.append(f"    ... and {len(rep['binary']) - 40} more")
    if rep["submodules"]:
        out.append("  links to other repositories, not looked into: " + ", ".join(rep["submodules"][:20]))
    if rep["allowed_unused"]:
        out.append(f"  {len(rep['allowed_unused'])} allowed lines were not met here")
    if not rep["ok"]:
        out += ["", "A finding in a commit in between is public too once it is pushed: it has to leave that commit,",
                "not only the last one. A real secret that was already pushed is to be replaced, not hidden.",
                "An address, a mail address or a home folder that may be public: put `<id> <reason>` into "
                f"{ALLOW_FILE}", "beside the private list. A secret or a private name cannot be allowed."]
    if any(r["kind"] == "secret" for r in rep["findings"]):
        out += ["A made-up value in a test: write it so that it says so (example-Secret1, \"Bearer example-key-1\"), or put",
                "it together from pieces (\"ghp_\" + \"aB3\" * 12), in the commit that brought it."]
    return "\n".join(out)
