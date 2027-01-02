"""`python -m foundry_selfbuild scan`: secrets, private names and addresses in what would become
public (docs/SELFBUILD.md). Everything goes through the command, against a small git repository
made for it. All names are made up; what looks like a secret is put together here from pieces, so
that this file has none in it."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from foundry_selfbuild import __main__ as cli
from foundry_selfbuild import scan

ROOT = Path(__file__).resolve().parents[1]
NAME = "Quillfeather"
GH = "ghp_" + "aB3dE6gH9j" * 4
PASSWORD = "Hunter" + "2zz9!"
PW = "pass" + "word"
HOME_IP = ".".join(("10", "1", "2", "3"))
MAIL = "bob.jones" + "@" + "corp-mail.net"
PEM = ["-----BEGIN RSA PRIVATE" + " KEY-----", "MIIEowIBAAKCAQEA" + "x7Gk2" * 8, "Zk81" * 16, "-----END RSA PRIVATE" + " KEY-----"]


def sh(repo, *args, data=None, env=None):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", input=data,
                       env={**os.environ, **(env or {})})
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


def as_bob(repo, how, *args):
    """Somebody new, named in git's settings or by the variables, which count before them."""
    if how == "settings":
        return sh(repo, "-c", "user.name=Bob", "-c", f"user.email={MAIL}", *args)
    return sh(repo, *args, env={f"GIT_{w}_{k}": v for w in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "Bob"), ("EMAIL", MAIL))})


def commit(repo, files, msg="a change"):
    for rel, text in files.items():
        p = Path(repo) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            p.unlink()
        else:
            p.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
    sh(repo, "add", "-A")
    sh(repo, "commit", "-q", "--allow-empty", "-m", msg)
    return sh(repo, "rev-parse", "HEAD")


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    monkeypatch.delenv(scan.NAMES_ENV, raising=False)
    for k in ("HOME", "USERPROFILE"):                 # never the list of whoever runs this
        monkeypatch.setenv(k, str(tmp_path / "home"))
    for k in ("AUTHOR_NAME", "AUTHOR_EMAIL", "COMMITTER_NAME", "COMMITTER_EMAIL"):
        monkeypatch.delenv("GIT_" + k, raising=False)     # another test file sets them for the whole run
    r = tmp_path / "repo"
    r.mkdir()
    sh(r, "init", "-q", "-b", "main")
    for k, v in (("user.email", "t@example.com"), ("user.name", "t"), ("commit.gpgsign", "false"),
                 ("tag.gpgsign", "false"), ("core.autocrlf", "false")):
        sh(r, "config", k, v)
    commit(r, {"app.py": "x = 1\n", "old.md": f"already public: {HOME_IP}\n"}, "base")
    sh(r, "tag", "v1.0.0")
    return r


@pytest.fixture()
def names(tmp_path):
    f = tmp_path / "private" / "names.txt"
    f.parent.mkdir()
    f.write_text(f"# people\n{NAME}\n=Zorb\nMoon Base\nre: \\bGX-[0-9]+\n", encoding="utf-8")
    return f


def run(repo, names, capsys, *more, base="v1.0.0", head="HEAD"):
    code = cli.main(["--repo", str(repo), "--json", "scan", base, head, "--names", str(names), *more])
    got = capsys.readouterr()
    return code, (json.loads(got.out) if got.out else {}), got.out + got.err


def kinds(rep):
    return sorted(r["kind"] for r in rep["findings"])


# ------------------------------------------------------------------ clean, and never clean by mistake

def test_a_clean_change_is_clean_and_says_what_was_looked_at(repo, names, capsys):
    commit(repo, {"app.py": "x = 1\ny = 2\n", "docs/new.md": "See https://example.com or 192.0.2.5.\n"})
    code, rep, _ = run(repo, names, capsys)
    assert code == 0 and rep["ok"] and rep["findings"] == []
    assert rep["looked_at"] == {"commits": 1, "files": 2, "lines": 3, "terms": 4}     # y = 2, the page, the message
    assert cli.main(["--repo", str(repo), "scan", "v1.0.0", "HEAD", "--names", str(names)]) == 0
    assert "nothing found." in capsys.readouterr().out


@pytest.mark.parametrize("content", [None, "", "\n  \n", "# only a remark\n", "re: [\n", "re: a*\n", "ab\n", "=\n"])
def test_a_missing_empty_or_broken_list_is_an_error_never_clean(repo, tmp_path, capsys, content):
    commit(repo, {"app.py": "x = 3\n"})
    f = tmp_path / "list.txt"
    if content is not None:
        f.write_text(content, encoding="utf-8")
    code, rep, said = run(repo, f, capsys)
    assert code == 2 and rep == {} and "private list" in said and "nothing found" not in said


def test_without_a_list_named_the_usual_place_counts_and_it_is_missing_here(repo, tmp_path, capsys, monkeypatch):
    commit(repo, {"app.py": "x = 3\n"})
    args = ["--repo", str(repo), "scan", "v1.0.0", "HEAD"]
    assert cli.main(args) == 2 and "private-names.txt" in capsys.readouterr().err
    f = tmp_path / "home" / ".foundry-selfbuild" / "private-names.txt"
    f.parent.mkdir(parents=True)
    f.write_bytes(f"{NAME}\r\n".encode("utf-16"))                      # as an old PowerShell writes it
    assert cli.main(args) == 0 and "with 1 entries" in capsys.readouterr().out
    monkeypatch.setenv(scan.NAMES_ENV, str(tmp_path / "gone.txt"))
    assert cli.main(args) == 2


def test_a_list_inside_the_repository_is_refused(repo, names, capsys):
    commit(repo, {"app.py": "x = 3\n"})
    inside = repo / "sub" / "names.txt"
    inside.parent.mkdir()
    inside.write_text(NAME + "\n", encoding="utf-8")
    code, _, said = run(repo, inside, capsys)
    assert code == 2 and "inside the repository" in said
    # the same from another checkout of it
    other = repo.parent / "other"
    sh(repo, "worktree", "add", "-q", "--detach", str(other))
    assert run(other, inside, capsys)[0] == 2
    allow = repo / "allow.txt"
    allow.write_text("", encoding="utf-8")
    assert run(repo, names, capsys, "--allow", str(allow))[0] == 2


def test_nothing_between_the_two_and_a_cut_off_history_are_errors(repo, names, tmp_path, capsys):
    commit(repo, {"app.py": "x = 3\n"})
    for base, head in (("HEAD", "HEAD"), ("HEAD", "v1.0.0")):           # the same, and the wrong way round
        code, _, said = run(repo, names, capsys, base=base, head=head)
        assert code == 2 and "nothing was looked at" in said
    short = tmp_path / "short"
    subprocess.run(["git", "clone", "-q", "--depth", "1", repo.as_uri(), str(short)], check=True, capture_output=True)
    commit_env = {"user.email": "t@example.com", "user.name": "t"}
    for k, v in commit_env.items():
        sh(short, "config", k, v)
    at = sh(short, "rev-parse", "HEAD")
    commit(short, {"app.py": "x = 4\n"})
    code, _, said = run(short, names, capsys, base=at)
    assert code == 2 and "shallow" in said


# ------------------------------------------------------------------ what is found

SECRETS = [GH, "sk-ant-" + "api03-Zx81kQpLm2Rt7" * 2, "AKIA" + "QWERTYUIOP123456", "fnd_" + "aZ09_-kQ1x" * 4,
           f'password = "{PASSWORD}"', f"DB_PASSWORD: {PASSWORD}", "router_token=" + "9fK2lmQ81zzTq0",
           '"Authorization": "Bearer ' + 'abcDEF123456ghiJKL"', "https://bob:" + "Tr0ub4dor@host.example.com/x",
           "https://hooks.slack.com/services/" + "T00AB12CD/B00EF34GH/" + "x1Y2z3W4v5U6",
           "eyJ" + "hbGciOiJIUzI1" + ".eyJ" + "zdWIiOiIxMjM0" + "." + "SflKxwRJSMeK"]


@pytest.mark.parametrize("line", SECRETS)
def test_secrets_are_found_and_cut(repo, names, capsys, line):
    commit(repo, {"app.py": "x = 1\n# one\n" + line + "\n"})
    code, rep, said = run(repo, names, capsys)
    assert code == 1 and "secret" in kinds(rep), rep
    r = next(r for r in rep["findings"] if r["kind"] == "secret")
    assert (r["where"], r["line"]) == ("app.py", 3) and "[cut]" in r["text"]
    for piece in ("aB3dE6gH9j", "Zx81kQpLm2Rt7", "QWERTYUIOP", "kQ1x", PASSWORD, "9fK2lm", "DEF123", "0ub4", "x1Y2z3", "zdWIiOi"):
        assert piece not in said
    assert cli.main(["--repo", str(repo), "scan", "v1.0.0", "HEAD", "--names", str(names)]) == 1
    out = capsys.readouterr().out
    assert "app.py:3" in out and "Do not publish" in out and PASSWORD not in out and "aB3dE6gH9j" not in out


def test_a_private_key_is_found_as_a_whole_and_its_mention_is_not(repo, names, capsys):
    commit(repo, {"app.py": 'if "' + PEM[0] + '" in text:\n    stop()\n'})
    assert run(repo, names, capsys)[0] == 0
    commit(repo, {"keys/k.pem": "\n".join(PEM) + "\n", "one.json": '{"k": "' + "\\n".join(PEM) + '"}\n'})
    code, rep, said = run(repo, names, capsys)
    assert code == 1 and sorted(r["where"] for r in rep["findings"]) == ["keys/k.pem", "one.json"]
    assert "x7Gk2" not in said and "Zk81" not in said
    # only its body is new: the first line was there before
    sh(repo, "reset", "-q", "--hard", "v1.0.0")
    at = commit(repo, {"k.pem": PEM[0] + "\n" + PEM[-1] + "\n"})
    commit(repo, {"k.pem": "\n".join(PEM) + "\n"})
    assert run(repo, names, capsys, base=at)[0] == 1


@pytest.mark.parametrize("line,n", [
    (f"thanks to {NAME}", 2), (f"see {NAME.lower()}_notes", 2), ("Zorb said", 3), ("the MoonBase game", 4),
    ("moon-base.zip", 4), ("sprint GX-12 is done", 5), ("Ｑｕｉｌｌｆｅａｔｈｅｒ", 2), ("Quill\u200bfeather", 2)])
def test_words_of_the_private_list_are_found_and_not_printed(repo, names, capsys, line, n):
    commit(repo, {"docs/a.md": "# A\n\n" + line + "\n"})
    code, rep, said = run(repo, names, capsys)
    assert code == 1 and kinds(rep) == ["private"]
    r = rep["findings"][0]
    assert r["what"] == f"line {n} of the private list" and (r["where"], r["line"]) == ("docs/a.md", 3)
    for word in (NAME, NAME.lower(), "Zorb", "MoonBase", "moon-base", "GX-12"):
        assert word not in said


def test_a_whole_word_entry_leaves_longer_words_alone(repo, names, capsys):
    commit(repo, {"a.md": "Zorbing is fun, and so is GXX-1\n"})
    assert run(repo, names, capsys)[0] == 0


@pytest.mark.parametrize("line,kind", [
    (f"http://{HOME_IP}:80", "address"), (".".join(("192", "168", "7", "0")) + "/24", "address"),
    ("fd12:3456" + ":789a::1", "address"), ("a4:83:e7" + ":12:9b:cd", "address"), (f"write to {MAIL} now", "mail"),
    ("mailto:" + MAIL, "mail"), ("C:\\Users\\" + "bjones\\x", "home folder"), ("cd /home/" + "bjones/x", "home folder")])
def test_addresses_mail_and_home_folders_are_found(repo, names, capsys, line, kind):
    commit(repo, {"a.md": line + "\n"})
    code, rep, said = run(repo, names, capsys)
    assert code == 1 and kinds(rep) == [kind] and "bjones" not in said and HOME_IP not in said and MAIL not in said


def test_examples_and_plain_code_are_no_findings(repo, names, capsys):
    commit(repo, {"a.md": "\n".join((
        "192.0.2.5 and 127.0.0.1:80 and 0.0.0.0 and 10.0.0.0/8", "Chrome/120.0.0.0 v1.2.3.4", "2001:db8::5 or ::1",
        "git@github.com:x/y.git", "a@example.com", "token = self.token2x", 'password = "example-Secret1"',
        "password: ${PW_1234}", "foundry-client@1.service", "C:\\Users\\you\\x", "/home/<name>/", "ghp_" + "x" * 36,
        "max_tokens: 16000000", "image@2x.png", "token = get_token(cfg2, name)", "token_model = 'gpt-9o-mini-2024'",
        "password_file: /run/secrets/pw1", 'token: "the token of user 2 is wrong"', "def f(token: Optional[Str2] = None):",
        "C:\\Users\\Default User\\x", 'secret = "%(pass1)s-and"', "key = tokens[index1]", "token_server: s3.corp-site.com", "secret: s3.corp-site.com", "--token-file /etc/x/token1.txt", "Co-Authored-By: A Bot <noreply@corp-mail.net>")) + "\n"})
    code, rep, _ = run(repo, names, capsys)
    assert code == 0, rep["findings"]


def test_only_what_is_new_counts_and_every_commit_in_between_does(repo, names, capsys):
    commit(repo, {"old.md": f"already public: {HOME_IP}\nmore\n"})     # the address was public before
    assert run(repo, names, capsys)[0] == 0
    bad = commit(repo, {"app.py": f'password = "{PASSWORD}"\n'})
    commit(repo, {"app.py": "x = 1\n"})                                # gone again, but it would be pushed
    code, rep, _ = run(repo, names, capsys)
    assert code == 1 and [r["commit"] for r in rep["findings"]] == [bad]
    assert rep["looked_at"]["commits"] == 3


def test_a_merge_shows_only_what_neither_side_had(repo, names, capsys):
    sh(repo, "checkout", "-q", "-b", "side")
    commit(repo, {"side.md": "fine\n"})
    sh(repo, "checkout", "-q", "main")
    commit(repo, {"main.md": "fine too\n"})
    sh(repo, "merge", "-q", "--no-commit", "side")
    bad = commit(repo, {"side.md": f"fine\n{NAME}\n"}, "merge")
    code, rep, _ = run(repo, names, capsys)
    assert code == 1 and [(r["commit"], r["where"], r["line"]) for r in rep["findings"]] == [(bad, "side.md", 2)]


@pytest.mark.parametrize("how", ["settings", "variables"])
def test_messages_tags_authors_and_file_names_are_looked_at(repo, names, capsys, how):
    commit(repo, {"a.md": "fine\n"}, f"A change\n\nAsked for by {NAME}.")
    commit(repo, {f"notes/{NAME}.md": "fine\n"})
    (repo / "b.md").write_text("fine\n", encoding="utf-8")
    sh(repo, "add", "-A")
    as_bob(repo, how, "commit", "-q", "-m", "fine")
    sh(repo, "tag", "-a", "v1.0.1", "-m", f"for {NAME}")
    code, rep, said = run(repo, names, capsys, head="v1.0.1")
    where = {r["where"] for r in rep["findings"]}
    assert code == 1 and {"a commit message", "the name of a file", "the author of a commit", "the committer of a commit",
                          "the message of the tag v1.0.1"} <= where
    assert NAME not in said and MAIL not in said
    # who is in the public history already is no news
    commit(repo, {"c.md": "fine\n"})
    as_bob(repo, how, "commit", "-q", "--allow-empty", "-m", "fine")
    assert run(repo, names, capsys, base="v1.0.1")[0] == 0


@pytest.mark.parametrize("how", ["settings", "variables"])
def test_every_release_tag_on_the_new_commits_counts_and_who_made_it(repo, names, capsys, how):
    sh(repo, "tag", "-a", "v0.9.0", "-m", f"old, for {NAME}", "v1.0.0")             # was there before
    commit(repo, {"a.md": "fine\n"})
    sh(repo, "tag", "-a", "v1.0.1", "-m", f"for {NAME}")                           # not on the last commit
    commit(repo, {"a.md": "fine too\n"})
    as_bob(repo, how, "tag", "-a", "v1.0.2", "-m", "fine")
    sh(repo, "tag", "-a", f"other-{NAME}", "-m", "not a release, and the docs say so")
    code, rep, said = run(repo, names, capsys)
    assert code == 1 and {(r["where"], r["kind"]) for r in rep["findings"]} == {
        ("the message of the tag v1.0.1", "private"), ("who made the tag v1.0.2", "mail")}
    assert NAME not in said and MAIL not in said
    sh(repo, "tag", "-d", "v1.0.1")
    sh(repo, "tag", "-d", "v1.0.2")
    sh(repo, "tag", f"v1.0.3-{NAME}")
    code, rep, said = run(repo, names, capsys)
    assert [r["where"] for r in rep["findings"]] == ["the name of a tag"] and NAME not in said


def test_a_base_that_was_never_pushed_is_an_error_not_clean(repo, names, tmp_path, capsys):
    """What the base itself brought is not looked at: a wrong base would hide it."""
    assert cli.main(["--repo", str(repo), "scan", "v1.0.0", commit(repo, {"b.md": "x\n"}), "--names", str(names)]) == 0
    assert "nothing says that the first of the two is public" in capsys.readouterr().out       # no remote here
    sh(repo, "reset", "-q", "--hard", "v1.0.0")
    far = tmp_path / "far.git"
    subprocess.run(["git", "init", "-q", "--bare", str(far)], check=True)
    sh(repo, "remote", "add", "origin", str(far))
    sh(repo, "push", "-q", "origin", "main")
    bad = commit(repo, {"a.md": f"password={PASSWORD}\n"})
    commit(repo, {"a.md": "fine\n"})
    code, rep, said = run(repo, names, capsys, base=bad)
    assert code == 2 and rep == {} and "on no remote branch" in said
    code, rep, _ = run(repo, names, capsys)
    assert code == 1 and rep["base_public"] is True and [r["commit"] for r in rep["findings"]] == [bad]


@pytest.mark.parametrize("term,text", [
    ("nas-box", "nas_box"), ("nas-box", "the nas box"), ("nas-box", "nasbox"), ("jane.private", "Jane Private"),
    ("Jane Exam", "written by Jane\nExam, and"), ("Jane Exam", "# by Jane\n# Exam, and"), ("=Jane Exam", 'x = "by Jane "\n    "Exam"'),
    ("=Zorb", "a\\nZorb")])
def test_a_name_is_found_however_its_words_are_put_together(repo, tmp_path, capsys, term, text):
    f = tmp_path / "list.txt"
    f.write_text(term + "\n", encoding="utf-8")
    commit(repo, {"a.md": f"one\n{text}\n"})
    code, rep, said = run(repo, f, capsys)
    assert code == 1 and [(r["where"], r["line"]) for r in rep["findings"]] == [("a.md", 2)], rep
    assert "xam" not in said and "rivate\n" not in said and "Zorb" not in said
    sh(repo, "reset", "-q", "--hard", "v1.0.0")
    commit(repo, {}, f"A change\n\n{text}")
    assert run(repo, f, capsys)[1]["findings"][0]["where"] == "a commit message"


def test_numbers_of_a_list_entry_stay_apart_and_a_remark_behind_one_is_an_error(repo, tmp_path, capsys):
    f = tmp_path / "list.txt"
    f.write_text(".".join("7123") + "\n", encoding="utf-8")
    commit(repo, {"a.md": "712390 rows, 71 23\n"})
    assert run(repo, f, capsys)[0] == 0
    f.write_text("Jane Exam   # me\n", encoding="utf-8")              # would never be found
    code, _, said = run(repo, f, capsys)
    assert code == 2 and "line 1 of the private list" in said and "xam" not in said


@pytest.mark.parametrize("line", [
    'x = "KEY:\\n' + GH + '"', "my_" + GH, "PASSWORD_PROD=" + PASSWORD, "TOKEN_NAS='" + "9fK2lmQ81zz" + "'",
    "tool --password " + PASSWORD + " --quiet", "DB_PASSWORD=" + "Tr0ub(4dor[x", PW + ': "Tr0ub(4{d<r"', PW + ' = "$Tr0ub4dor!"',
    PW + ' = "~Tr0..ub4dor"', PW + ' = "Tr0ub 4dor xy"', "https://bob:" + "Tr0ub%404dor@host.example.com/x"])
def test_keys_and_passwords_are_found_in_less_usual_places_and_forms(repo, names, capsys, line):
    commit(repo, {"a.env": line + "\n"})
    code, rep, said = run(repo, names, capsys)
    assert code == 1 and "secret" in kinds(rep), rep
    for piece in ("aB3dE6gH9j", PASSWORD, "9fK2lm", "Tr0", "4dor", "4{d"):
        assert piece not in said


@pytest.mark.parametrize("more", ["_ADMIN", "_CHAT", "_SHARE", "_CORE", "_GRID", "_BOTS", "_FACEBOOK", "Nas", "-admin", "_chat"])
def test_only_a_whole_word_says_that_it_is_about_a_password(repo, names, capsys, more):
    commit(repo, {"a.env": PW + more + "=" + PASSWORD + "\n", "b.env": ("TOKEN" + more + "=").upper() + PASSWORD + "\n"})
    code, rep, said = run(repo, names, capsys)
    assert code == 1 and [(r["where"], r["kind"]) for r in rep["findings"]] == [("a.env", "secret"), ("b.env", "secret")]
    assert PASSWORD not in said


@pytest.mark.parametrize("more", ["_MIN", "_min", "-file", "File", "Min", "_Name", "_SHA256", "Url"])
def test_a_setting_about_a_password_is_no_finding(repo, names, capsys, more):
    commit(repo, {"a.env": PW + more + "=" + PASSWORD + "\n"})
    assert run(repo, names, capsys)[0] == 0


@pytest.mark.parametrize("value,n", [
    ("Tr0ub4dor.9xKq", 1), ("Tr0ub4dor.xKq", 1), ("conf1.toml", 0), ("Keys2.PEM", 0), ("v10.181.42", 0), ("box1.example", 0),
    ("Tr0ub4dor.com", 1), ("Tr0ub4dor.Net", 1), ("Tr0ub4dor.org", 1), ("Tr0ub4dor.io", 1)])
def test_a_dot_near_the_end_makes_no_file_or_site_of_a_password(repo, names, capsys, value, n):
    commit(repo, {"a.py": f'{PW} = "{value}"\n'})
    code, rep, said = run(repo, names, capsys)
    assert code == n and "Tr0ub" not in said and "xKq" not in said


@pytest.mark.parametrize("line", [f"smb://nas/{HOME_IP}", f"nas/{HOME_IP}", f'"at:\\n{HOME_IP}"', "C--Users-" + "bjones-work-x"])
def test_addresses_and_folders_are_found_behind_other_signs(repo, names, capsys, line):
    commit(repo, {"a.md": line + "\n"})
    code, rep, said = run(repo, names, capsys)
    assert code == 1 and len(rep["findings"]) == 1 and HOME_IP not in said and "bjones" not in said and "work-x" not in said


def test_a_made_up_secret_is_told_how_to_be_written(repo, names, capsys):
    made_up = '{"Authorization": "Bearer ' + "fnd_ops_key_" + '1234567890"}'
    commit(repo, {"a.py": f"h = {made_up}\n"})
    args = ["--repo", str(repo), "scan", "v1.0.0", "HEAD", "--names", str(names)]
    assert cli.main(args) == 1 and "example-Secret1" in capsys.readouterr().out
    sh(repo, "reset", "-q", "--hard", "v1.0.0")
    commit(repo, {"a.py": 'h = {"Authorization": "Bearer example-key-1234567890"}\np = "example-Secret1"\n'
                          'k = "ghp_" + "aB3" * 12\n'})
    assert cli.main(args) == 0


def test_a_picture_is_named_and_its_readable_bytes_are_looked_at(repo, names, capsys):
    commit(repo, {"a.png": b"\x89PNG\0\0\1\2\3\0"})
    code, rep, _ = run(repo, names, capsys)
    assert code == 0 and rep["binary"] == ["a.png"]
    commit(repo, {"b.png": b"\x89PNG\0\0" + f"Author {NAME}".encode() + b"\0\0",
                  "c.bin": b"\1\0\0\0" + GH.encode("utf-16-le")})
    code, rep, said = run(repo, names, capsys)
    assert code == 1 and {(r["where"], r["kind"]) for r in rep["findings"]} == {("b.png", "private"), ("c.bin", "secret")}
    assert NAME not in said and GH not in said


@pytest.mark.parametrize("wrap", [
    lambda key: b"SQLite format 3\0\1\2" + key.encode() + b"\0\5",      # one NUL makes it a file that is no text
    lambda key: key.encode("utf-16-le")])                                # text two bytes wide, without its mark
def test_a_private_key_in_a_file_that_is_no_text_is_found(repo, names, capsys, wrap):
    commit(repo, {"store.db": wrap("\n".join(PEM) + "\n")})
    code, rep, said = run(repo, names, capsys)
    assert code == 1 and [(r["where"], r["what"]) for r in rep["findings"]] == [("store.db", "a private key")]
    assert "x7Gk2" not in said and "Zk81" not in said
    sh(repo, "reset", "-q", "--hard", "v1.0.0")
    commit(repo, {"tool.exe": b"\0\1" + PEM[0].encode() + b"\0not a key\0\2"})            # a program that looks for one
    assert run(repo, names, capsys)[0] == 0


WIDE = "J\u00f6rgsonn"


@pytest.mark.parametrize("rel,raw", [
    ("a.txt", f"thanks to {WIDE}\n".encode("cp1252")), ("a.txt", f"\u2192 and {WIDE}\n".encode() + WIDE.encode("cp1252")),
    ("a.bin", b"\0\1" + WIDE.encode() + b"\0"), ("a.bin", b"\0\1" + WIDE.encode("cp1252") + b"\0"),
    ("a.bin", b"\1\0" + WIDE.encode("utf-16-le")), ("a.bin", b"\0\3Zorb\0\1"), ("a.bin", b"\0\1\0Zorb")])
def test_a_name_is_found_in_every_way_of_writing_its_letters(repo, tmp_path, capsys, rel, raw):
    f = tmp_path / "list.txt"
    f.write_text(f"{WIDE}\n=Zorb\n", encoding="utf-8")
    commit(repo, {rel: raw})
    code, rep, said = run(repo, f, capsys)
    assert code == 1 and set(kinds(rep)) == {"private"} and {r["where"] for r in rep["findings"]} == {rel}
    assert WIDE not in said and "Zorb" not in said and json.dumps(WIDE)[1:-1] not in said


@pytest.mark.parametrize("raw", [
    f"Zorb\n{WIDE}\n".encode("cp1252"), f"{NAME}\n".encode("utf-16-le"), b"Zorb\0\n", "Zo\ufffdrb\n".encode(),
    f"{NAME}\n".encode("utf-16")[:-1]])
def test_a_list_whose_letters_cannot_be_read_is_an_error(repo, tmp_path, capsys, raw):
    commit(repo, {"app.py": "x = 3\n"})
    f = tmp_path / "list.txt"
    f.write_bytes(raw)
    code, rep, said = run(repo, f, capsys)
    assert code == 2 and rep == {} and "not saved as UTF-8" in said and "Zo" not in said


@pytest.mark.parametrize("line,gone", [
    (f"{NAME} nas-box key: " + PEM[0] + "\\n" + PEM[1], [NAME, "x7Gk2"]),
    (f"{NAME} key: " + PEM[0] + "\n" + PEM[1] + "\n" + "Ab1Zorb/" * 8 + "\n" + PEM[-1], [NAME, "x7Gk2", "Ab1", "Zorb"]),
    ("DB_PASSWORD=" + "Tr0ub4dor,9xKq!z;77aa", ["Tr0ub", "9xKq", "77aa"]),
    ("postgres://app:Tr0ub4" + "@dor9xKq@db.example.com/x", ["Tr0ub", "dor9x"]),
    ("C:\\Users\\" + "Mona Lisberg\\x", ["Mona", "berg"]), ("in C:\\Users\\" + "Mona Lisberg", ["Mona", "berg"]),
    ("C:\\Users\\" + "mona lisberg", ["mona", "berg"]), ('"C:\\Users\\' + 'mona von lisberg" and', ["mona", "von", "berg"]),
    ("C:\\Users\\" + "\u00c5sa\\x", ["sa\\"])])
def test_the_report_shows_nothing_of_what_it_cuts(repo, names, capsys, line, gone):
    commit(repo, {"a.md": line + "\n"})
    code, rep, said = run(repo, names, capsys)
    assert code == 1 and rep["findings"]
    assert cli.main(["--repo", str(repo), "scan", "v1.0.0", "HEAD", "--names", str(names)]) == 1
    shown = [r["text"] for r in rep["findings"]] + [capsys.readouterr().out]
    assert not [(g, s) for g in gone for s in shown if g in s]


def test_an_id_does_not_give_the_address_back(repo, names, capsys):
    """The line is shown around the cut, so an id that is only a hash of it could be tried out."""
    line = f"try {HOME_IP}"
    commit(repo, {"a.md": line + "\n", "b.md": NAME + "\n", "c.md": f"password={PASSWORD}\n"})
    _, rep, said = run(repo, names, capsys)
    got = {r["kind"]: r for r in rep["findings"]}
    assert "id" in got["address"] and "id" not in got["private"] and "id" not in got["secret"]
    key = names.parent / scan.KEY_FILE
    assert len(key.read_text().strip()) == 64 and key.read_text().strip() not in said
    assert got["address"]["id"] == scan.line_id(scan.id_key(str(names)), "address", "a.md", line)
    assert run(repo, names, capsys)[1] == rep                          # the same the next time
    key.unlink()                                                      # another key, another id
    assert {r.get("id") for r in run(repo, names, capsys)[1]["findings"]}.isdisjoint({got["address"]["id"]})
    key.write_text("abcd\n")
    assert run(repo, names, capsys)[0] == 2


# ------------------------------------------------------------------ allowing a line

def test_an_address_can_be_allowed_with_a_reason_and_only_as_it_stands(repo, names, capsys):
    commit(repo, {"a.md": f"try {HOME_IP}\n"})
    code, rep, _ = run(repo, names, capsys)
    key = rep["findings"][0]["id"]
    allow = names.parent / "scan-allow.txt"                            # beside the list: found by itself
    allow.write_text(f"# ours\n{key} a made-up address in a guide\n", encoding="utf-8")
    code, rep, _ = run(repo, names, capsys)
    assert code == 0 and rep["ok"] and [r["allowed"] for r in rep["allowed"]] == ["a made-up address in a guide"]
    assert cli.main(["--repo", str(repo), "scan", "v1.0.0", "HEAD", "--names", str(names)]) == 0
    assert "because: a made-up address in a guide" in capsys.readouterr().out      # never silent
    commit(repo, {"a.md": f"try {HOME_IP} now\n"})                     # the line changed: asked again
    assert run(repo, names, capsys)[0] == 1
    commit(repo, {"a.md": "x\n", "b.md": f"try {HOME_IP}\n"})          # and so is the same line elsewhere
    assert "b.md" in {r["where"] for r in run(repo, names, capsys)[1]["findings"]}


@pytest.mark.parametrize("line", [f"{NAME} lives at {HOME_IP}", f'call("{HOME_IP}", password="{PASSWORD}")'])
def test_a_secret_or_a_listed_name_cannot_be_allowed_not_even_beside_an_address(repo, names, capsys, line):
    commit(repo, {"a.md": line + "\n"})
    _, rep, said = run(repo, names, capsys)
    assert len(rep["findings"]) == 2 and [r["kind"] for r in rep["findings"] if "id" in r] == ["address"]
    key = scan.id_key(str(names))                      # nobody is given such an id: here it is made by hand
    ids = [scan.line_id(key, r["kind"], "a.md", line) for r in rep["findings"]]
    assert [i for i in ids if i in said] == [r["id"] for r in rep["findings"] if "id" in r]
    (names.parent / "scan-allow.txt").write_text("".join(f"{i} this one is quite fine\n" for i in ids), encoding="utf-8")
    code, rep, _ = run(repo, names, capsys)
    assert code == 1 and len(rep["findings"]) == 1 and rep["findings"][0]["kind"] in ("secret", "private")
    assert [r["kind"] for r in rep["allowed"]] == ["address"]


@pytest.mark.parametrize("row", ["a.md it is fine really", "0123456789abcdef0123", "0123456789abcdef0123 ok"])
def test_an_allowed_line_without_an_id_or_a_reason_is_an_error(repo, names, capsys, row):
    commit(repo, {"a.md": "fine\n"})
    (names.parent / "scan-allow.txt").write_text(row + "\n", encoding="utf-8")
    code, _, said = run(repo, names, capsys)
    assert code == 2 and "line 1 of the allowed lines" in said
    assert run(repo, names, capsys, "--allow", str(names.parent / "gone.txt"))[0] == 2


def test_the_version_looked_at_cannot_allow_itself(repo, names, capsys):
    commit(repo, {"a.md": f"try {HOME_IP}\n"})
    key = run(repo, names, capsys)[1]["findings"][0]["id"]
    commit(repo, {"scan-allow.txt": f"{key} a made-up address here\n", "foundry_selfbuild/scan-allow.txt": f"{key} a b c\n"})
    assert run(repo, names, capsys)[0] == 1


# ------------------------------------------------------------------ as a program

def test_as_a_program_it_reads_only_and_its_exit_code_comes_through(repo, names):
    commit(repo, {"a.md": f"{NAME} \u2192 x\n"})

    def snap():
        return sh(repo, "for-each-ref"), sorted(str(p.relative_to(repo)) for p in (repo / ".git").rglob("*"))
    before = snap()
    env = {**os.environ, "PYTHONIOENCODING": "cp1252"}
    args = [sys.executable, "-m", "foundry_selfbuild", "--repo", str(repo), "scan", "v1.0.0", "HEAD", "--names"]
    r = subprocess.run([*args, str(names)], cwd=ROOT, capture_output=True, env=env)
    assert r.returncode == 1 and b"a.md:1" in r.stdout and NAME.encode() not in r.stdout + r.stderr, r
    r = subprocess.run([*args, str(names.parent / "none.txt")], cwd=ROOT, capture_output=True, env=env)
    assert r.returncode == 2 and r.stdout == b""
    assert before == snap()
