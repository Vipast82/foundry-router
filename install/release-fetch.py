# ---- release fetch (phase 8 R5b): the same text in every installer (install/release-fetch.py)
"""Foundry at one release from the router's release sources, read and checked, in a bare
repository the installer then clones from. Standard library and git only.

    python release-fetch.py <release> <new folder> <trusted: yes|no>   (the list on stdin)

The list is the `release_sources` of an enrolment or repair answer, or GET
/v1/foundry/release-source. Trusted = read over https with the router's certificate pinned, or
trusted here; else only GitHub's default repository in it counts. Exit codes:
  0   the folder holds refs/tags/v<release> and refs/heads/main
  10  nothing to do: GitHub's default repository only and no release key (nothing was requested)
  12  stopped: no source, or no signature, could be read now. Try again later
  1   stopped: another certificate, different commits, a signature that does not fit
Environment: RELEASE_SIGNERS and SIGS_FROM (the installer's own constants), SSH_KEYGEN (its path
on Windows), FOUNDRY_ALLOW_UNVERIFIED=1 (GitHub only; never opens the LAN copy).
The read-only account's token goes to git through the environment and to the LAN server in a
header: never into an argument, a file or a message."""
import base64, hashlib, http.client, json, os, re, shutil, ssl, subprocess, sys, tempfile, time
import urllib.error, urllib.parse, urllib.request

REPO, CAP = "Vipast82/foundry-router", 1 << 20
GITHUB = "https://github.com"
REPO_RE = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}"
HOST_RE = r"https://(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?)(:\d{1,5})?"


class Away(Exception):
    """No usable answer from this source: the next one is tried."""


def stop(text, code=1):
    sys.stderr.write("\n\u2717 " + text + ": stopped, nothing changed\n")
    sys.exit(code)


def line(text, n=300):
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+", " ", str(text or "")).strip()[:n]


def note(text):
    print("   ! " + text, flush=True)


def ver(v):
    return tuple(int(x) for x in v.split("."))


class Source:
    def __init__(self, repo, host="", cert="", user="", token=""):
        self.repo, self.host, self.cert, self.user, self.token = repo, host, cert, user, token
        self.id = "local" if host else "github"
        self.name = f"the LAN copy ({host})" if host else "GitHub"
        self.web = f"{host or GITHUB}/{repo}"
        self.auth = "Basic " + base64.b64encode(f"{user}:{token}".encode()).decode() \
            if user and token else ""

    def clean(self, text):
        t = str(text or "")
        if self.auth:
            t = t.replace(self.auth[6:], "[secret]").replace(self.token, "[secret]")
        return line(t)

    def connect(self):
        """A connection to the LAN server: its certificate is the pinned one, or the run stops."""
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        u = urllib.parse.urlsplit(self.host)
        c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=20, context=ctx)
        try:
            c.connect()
        except (OSError, http.client.HTTPException) as e:
            raise Away(line(e) or type(e).__name__)
        der = c.sock.getpeercert(binary_form=True) or b""
        got = hashlib.sha256(der).hexdigest()
        if got != self.cert:
            c.close()
            stop(f"{self.name} showed a certificate (SHA-256 {got}) that is not the pinned one "
                 f"({self.cert})")
        return c, der

    def read(self, url):
        """The body of one of this source's own files (404 = Away)."""
        end = time.monotonic() + 60
        try:
            if not self.host:
                with urllib.request.urlopen(url, timeout=20) as r:
                    return drain(r, end)
            for _ in range(5):
                c, _der = self.connect()
                try:
                    c.request("GET", url[len(self.host):], headers={
                        "User-Agent": "foundry-installer",
                        **({"Authorization": self.auth} if self.auth else {})})
                    r = c.getresponse()
                    loc = r.getheader("Location")
                    if r.status == 200:
                        return drain(r, end)
                    if r.status in (401, 403):
                        raise Away("it asks for a sign-in")
                    if r.status not in (301, 302, 303, 307, 308) or not loc:
                        raise Away(f"HTTP {r.status}")
                    url = urllib.parse.urljoin(url, loc)
                    if url.split("?")[0].rstrip("/").endswith("/user/login"):
                        raise Away("it asks for a sign-in")     # its page is no SHA256SUMS
                finally:
                    c.close()
                if not url.startswith(self.host + "/"):
                    raise Away("a redirect to another server")
            raise Away("too many redirects")
        except urllib.error.HTTPError as e:
            raise Away(f"HTTP {e.code}")
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise Away(self.clean(e) or type(e).__name__)


def drain(r, end):
    buf = b""
    while True:
        if time.monotonic() > end:
            raise Away("no answer within the time allowed")
        part = r.read1(65536)
        if not part:
            if getattr(r, "length", None):
                raise Away("the answer was cut off")
            return buf
        buf += part
        if len(buf) > CAP:
            raise Away("the answer is too large")


def sources(doc, trusted):
    """The list's usable entries, in its order (GitHub's default repository when none is)."""
    rows = doc.get("sources") if isinstance(doc, dict) else None
    out = []
    for e in rows if isinstance(rows, list) else []:
        e = e if isinstance(e, dict) else {}
        repo, cert, url = (str(e.get(k) or "") for k in ("repo", "cert_sha256", "git_url"))
        if not re.fullmatch(REPO_RE, repo) or ".." in repo or repo.endswith((".git", "/.")):
            continue
        if e.get("id") == "github" and (repo == REPO or trusted):
            src = Source(repo)
        elif e.get("id") == "local":
            host = url[:-len(repo) - 5] if url.endswith(f"/{repo}.git") else ""
            if not re.fullmatch(HOST_RE, host) or not re.fullmatch(r"[0-9a-fA-F]{64}", cert):
                note("the LAN copy in the router's list has no usable address or certificate")
                continue
            if not trusted:
                note("the router names a LAN copy, but its answer did not come over https with its "
                     "certificate pinned or trusted: only GitHub is used (give the router's https "
                     "address)")
                continue
            user, token = str(e.get("read_user") or ""), str(e.get("read_token") or "")
            if not (re.fullmatch(r"[A-Za-z0-9._-]{1,40}", user)
                    and re.fullmatch(r"[A-Za-z0-9]{20,128}", token)):
                user = token = ""
            src = Source(repo, host, cert.lower(), user, token)
        else:
            continue
        if all(src.id != s.id for s in out):
            out.append(src)
    return out or [Source(REPO)]


def git(dest, *args, env=None, timeout=900):
    """(exit code, output) of one git command in the folder."""
    full = {k: v for k, v in os.environ.items() if not k.upper().startswith(
        ("GIT_SSL_", "GIT_TRACE", "GIT_CURL_", "GIT_CONFIG", "GIT_DIR", "GIT_WORK_TREE",
         "GIT_INDEX_FILE", "GIT_OBJECT", "GIT_ALTERNATE"))}
    full.update({"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "GCM_INTERACTIVE": "never",
                 "LC_ALL": "C", "GIT_HTTP_LOW_SPEED_LIMIT": "1000",
                 "GIT_HTTP_LOW_SPEED_TIME": "60", **(env or {})})
    # its output goes to a file: after a timeout a child of git may hold a pipe open for good
    with tempfile.TemporaryFile() as out:
        try:
            # --git-dir: -C would be refused where safe.bareRepository is explicit
            p = subprocess.run(["git", "--git-dir", dest, *args], env=full, timeout=timeout,
                               stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
        except subprocess.TimeoutExpired:
            return 124, "git did not finish in time"
        except OSError as e:
            stop(f"git cannot be started ({line(e)})")
        out.seek(0)
        return p.returncode, out.read(CAP).decode("utf-8", "replace")


def lan_env(src, tmp):
    """git's settings for the LAN copy: the pinned certificate is its only authority. Bound to
    the repository's own address, so this machine's git settings cannot weaken them."""
    c, der = src.connect()
    c.close()
    ca, none = os.path.join(tmp, "ca.pem"), os.path.join(tmp, "none")
    os.makedirs(none, exist_ok=True)
    with open(ca, "w", encoding="ascii", newline="\n") as f:
        f.write(ssl.DER_cert_to_PEM_cert(der))
    at = f"http.{src.web}.git."
    kv = [("credential.helper", ""), (at + "sslCAInfo", ca.replace("\\", "/")),
          (at + "sslCAPath", none.replace("\\", "/")), (at + "sslVerify", "true"),
          (at + "followRedirects", "false"), (at + "proxy", ""), (at + "extraHeader", "")]
    if src.auth:
        kv.append((at + "extraHeader", "Authorization: " + src.auth))
    if os.name == "nt":
        kv.append((at + "sslBackend", "openssl"))           # schannel ignores sslCAInfo
    env = {"GIT_CONFIG_COUNT": str(len(kv))}
    for i, (k, v) in enumerate(kv):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
    return env


def fetch(src, dest, tag, tmp):
    """The commit and the tag object of `tag` at this source, read into its own refs."""
    env = None
    if src.host:
        m = re.search(r"version (\d+)\.(\d+)", git(dest, "version")[1])
        if not m or (int(m[1]), int(m[2])) < (2, 31):
            raise Away("this machine's git is older than 2.31, which the LAN copy needs")
        env = lan_env(src, tmp)
    ns = f"refs/foundry/src/{src.id}"
    code, out = git(dest, "fetch", "--quiet", "--no-tags", src.web + ".git",
                    f"+refs/tags/{tag}:{ns}/tag", f"+refs/heads/main:{ns}/main", env=env)
    if code:
        if src.host:
            # only what can mean another certificate (not "has expired": that is the pinned one)
            if re.search(r"self[- ]signed certificate|unable to get (?:local )?issuer|"
                         r"unable to verify the first certificate", out, re.I):
                stop(f"git was shown another certificate by {src.name} than the pinned one")
            src.connect()[0].close()                        # changed meanwhile: this stops
        raise Away(f"it has no tag {tag}" if "find remote ref refs/tags/" in out
                   else src.clean(out) or f"git fetch exit {code}")
    got = []
    for ref in (f"{ns}/tag^{{commit}}", f"{ns}/tag"):
        code, oid = git(dest, "rev-parse", "--verify", "--quiet", ref)
        if code or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid.strip()):
            stop(f"the tag {tag} of {src.name} is not a commit")
        got.append(oid.strip())
    if git(dest, "merge-base", "--is-ancestor", got[0], f"{ns}/main")[0]:
        stop(f"{tag} is not on main of {src.name}")
    return got


def signed(src, release, commit, signers, tmp):
    """The release key's signature over this source's SHA256SUMS names the release, the file and
    the commit."""
    files = []
    for name in ("SHA256SUMS", "SHA256SUMS.sig"):
        files.append(src.read(f"{src.web}/releases/download/v{release}/{name}"))
    allowed, sig = os.path.join(tmp, "allowed"), os.path.join(tmp, "sig")
    with open(allowed, "w", encoding="ascii", newline="\n") as f:
        for key in signers:
            f.write(f'foundry-release namespaces="foundry-release" {key}\n')
    with open(sig, "wb") as f:
        f.write(files[1])
    # on Windows never from PATH: the installer names the one it found
    keygen = os.environ.get("SSH_KEYGEN") or ("" if os.name == "nt" else "ssh-keygen")
    try:
        if not keygen:
            raise OSError("no ssh-keygen")
        p = subprocess.run([keygen, "-Y", "verify", "-f", allowed, "-I", "foundry-release",
                            "-n", "foundry-release", "-s", sig], input=files[0], timeout=60,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if p.returncode and re.search(rb"(unknown|illegal|invalid) option", p.stderr):
            raise OSError("too old for -Y verify")
    except (OSError, subprocess.TimeoutExpired):
        why = "no ssh-keygen with -Y verify here"
        if os.environ.get("FOUNDRY_ALLOW_UNVERIFIED") == "1":
            raise Away(why) from None                # as an unread one: GitHub goes on, loudly
        stop(f"cannot check v{release}'s signature: {why}")
    if p.returncode:
        stop(f"v{release}'s SHA256SUMS from {src.name} is not signed by the release key")
    at = {}
    for ln in files[0].decode("utf-8", "replace").splitlines():
        parts = ln.split()
        if len(parts) == 2 and parts[0][0] == "@":
            at.setdefault(parts[0], []).append(parts[1])
    if at.get("@release") != [release] or at.get("@file") != ["SHA256SUMS"]:
        stop(f"v{release}'s SHA256SUMS from {src.name} is signed for another release or file")
    if at.get("@commit") != [commit]:
        stop(f"v{release}'s signed SHA256SUMS from {src.name} names another commit than its tag "
             f"({commit})")


def main():
    release, dest, trusted = sys.argv[1], sys.argv[2], sys.argv[3] == "yes"
    if not re.fullmatch(r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}", release):
        stop("the release is not a release number (n.n.n)")
    signers = [k.strip() for k in os.environ.get("RELEASE_SIGNERS", "").splitlines() if k.strip()]
    since = os.environ.get("SIGS_FROM", "").strip()
    allow = os.environ.get("FOUNDRY_ALLOW_UNVERIFIED") == "1"
    try:
        doc = json.loads(sys.stdin.buffer.read(CAP) or b"{}")
    except (ValueError, RecursionError):
        doc = {}
    srcs = sources(doc, trusted)
    if len(srcs) == 1 and not srcs[0].host and srcs[0].repo == REPO and not signers:
        sys.exit(10)
    old = bool(signers and since and ver(release) < ver(since))
    if old and not allow:
        stop(f"v{release} is older than v{since}, the first signed release. Use a router at "
             f"v{since} or later, or run unverified with FOUNDRY_ALLOW_UNVERIFIED=1")
    tag, tmp = f"v{release}", tempfile.mkdtemp(prefix="foundry-rel-")
    try:
        os.mkdir(dest, 0o755)
        if git(dest, "init", "--quiet", "--bare")[0]:
            stop("git could not make a folder for the release")
        got = []
        for src in srcs:
            try:
                got.append((src, *fetch(src, dest, tag, tmp)))
            except Away as e:
                note(f"{src.name} did not give {tag}: {e}")
        if not got:
            stop(f"cannot download Foundry {tag} from any source", 12)
        if len({g[1] for g in got}) > 1:
            stop(f"the release sources name different commits for {tag}: "
                 + ", ".join(f"{g[0].name} {g[1]}" for g in got))
        commit, why, checked = got[0][1], [], False
        for src, *_ in got if signers and not old else []:
            try:
                signed(src, release, commit, signers, tmp)
                checked = True
                break
            except Away as e:
                why.append(f"{src.name}: {e}")
        if not checked:
            if all(g[0].host for g in got):
                stop(f"only {got[0][0].name} answered, and it counts alone only with a signature "
                     "by the release key" + (f" ({'; '.join(why)})" if why else
                     f". v{release} is older than the first signed release" if old else
                     ", which this installer does not know yet"), 12)
            if why and not allow:
                stop(f"the signed SHA256SUMS of {tag} could not be read ({'; '.join(why)})", 12)
            if why or old:
                note(f"!!! {tag} is NOT VERIFIED by a signature ({'; '.join(why) or 'too old'}): "
                     "FOUNDRY_ALLOW_UNVERIFIED=1 goes on anyway")
        # only what was compared: main is the tag's commit, and the tag object is GitHub's (it
        # holds a name of its own) or none. The LAN server's own main never leaves this folder
        obj = next((g[2] for g in got if not g[0].host), commit)
        for args in (("update-ref", f"refs/tags/{tag}", obj),
                     ("update-ref", "refs/heads/main", commit),
                     ("symbolic-ref", "HEAD", "refs/heads/main")):
            if git(dest, *args)[0]:
                stop("git could not write the release's refs")
        for src in srcs:
            for name in ("tag", "main"):
                git(dest, "update-ref", "-d", f"refs/foundry/src/{src.id}/{name}")
        print(f"   \u2713 Foundry {tag} read from " + " and ".join(g[0].name for g in got)
              + (", signed by the release key" if checked else "")
              + (": the same commit" if len(got) > 1 else ""), flush=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")
main()
# ---- end release fetch
