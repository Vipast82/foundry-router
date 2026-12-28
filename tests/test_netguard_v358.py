"""v0.181.358: tests/conftest.py's guard against a test reaching GitHub or the internet by
accident, also from a subprocess. These tests look at what the guard recorded and then clear
it, so they are marked network_ok (the guard itself would fail them otherwise)."""
import os
import shutil
import socket
import subprocess
import sys

import pytest

CT = sys.modules["tests.conftest"]
pytestmark = pytest.mark.network_ok

GIT_BASH_CURL = r"C:\Program Files\Git\mingw64\bin\curl.exe"


def _seen():
    with CT._NET_LOCK:
        out = list(CT._NET_SEEN)
        CT._NET_SEEN.clear()
    return out


def _curl():
    return shutil.which("curl") or (GIT_BASH_CURL if os.path.exists(GIT_BASH_CURL) else None)


def test_a_child_curl_to_github_reaches_only_the_refusing_proxy_and_is_recorded():
    curl = _curl()
    if not curl:
        pytest.skip("no curl")
    _seen()
    r = subprocess.run([curl, "-sS", "-m", "10", "https://api.github.com/repos/x/y"],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode != 0
    seen = _seen()
    assert any("api.github.com" in s and s.startswith("subprocess CONNECT") for s in seen), seen


def test_a_plain_http_child_request_is_refused_with_403_and_recorded():
    _seen()
    code = ("import urllib.request, urllib.error\n"
            "try:\n urllib.request.urlopen('http://www.python.org/x', timeout=10)\n"
            "except urllib.error.HTTPError as e: print(e.code)\n")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert r.stdout.strip() == "403", (r.stdout, r.stderr)
    assert any("www.python.org" in s for s in _seen())


def test_a_dummy_host_is_refused_but_not_recorded():
    _seen()
    code = ("import urllib.request, urllib.error\n"
            "try:\n urllib.request.urlopen('http://router.invalid/x', timeout=10)\n"
            "except urllib.error.HTTPError as e: print(e.code)\n")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert r.stdout.strip() == "403"
    assert _seen() == []


def test_git_over_ssh_to_github_is_rewritten_to_https_and_recorded():
    git = shutil.which("git")
    if not git:
        pytest.skip("no git")
    _seen()
    r = subprocess.run([git, "ls-remote", "git@github.com:Vipast82/none.git"],
                       capture_output=True, text=True, timeout=60,
                       env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    assert r.returncode != 0
    seen = _seen()
    assert any("github.com" in s for s in seen), (seen, r.stderr)


def test_a_child_gets_the_proxy_and_local_names_skip_it():
    r = subprocess.run([sys.executable, "-c",
                        "import os; print(os.environ['HTTPS_PROXY']); print(os.environ['NO_PROXY'])"],
                       capture_output=True, text=True, timeout=60, env={"SYSTEMROOT":
                                                                        os.environ.get("SYSTEMROOT", "")})
    proxy, no_proxy = r.stdout.split()
    assert proxy == CT._PROXY_URL and "127.0.0.1" in no_proxy and "localhost" in no_proxy


def test_a_child_with_its_own_proxy_is_left_alone():
    env = {**{k: v for k, v in os.environ.items() if "PROXY" not in k.upper()},
           "HTTPS_PROXY": "http://127.0.0.1:1"}
    r = subprocess.run([sys.executable, "-c", "import os; print(os.environ['HTTPS_PROXY'])"],
                       capture_output=True, text=True, timeout=60, env=env)
    assert r.stdout.strip() == "http://127.0.0.1:1"


def test_a_lookup_of_github_in_this_process_fails_and_is_recorded():
    _seen()
    with pytest.raises(socket.gaierror):
        socket.getaddrinfo("raw.githubusercontent.com", 443)
    assert _seen() == ["lookup raw.githubusercontent.com"]


@pytest.mark.parametrize("host,public", [
    ("github.com", True), ("api.github.com", True), ("8.8.8.8", True), ("pypi.org", True),
    ("127.0.0.1", False), ("10.0.0.5", False), ("192.168.1.9", False), ("localhost", False),
    ("router", False), ("gh.invalid", False), ("x.test", False), ("example.com", False),
    ("a.example.org", False), ("forgejo.lan", False), ("[::1]", False), ("", False)])
def test_what_counts_as_a_public_host(host, public):
    assert CT._is_public(host) is public


def test_the_marker_is_registered(pytestconfig):
    assert any(m.startswith("network_ok:") for m in pytestconfig.getini("markers"))


def test_this_process_never_uses_a_guard_proxy_itself():
    # an xdist worker is a child of the guarded controller: the inherited proxy is dropped, so
    # in-process clients keep failing a lookup as before (no 403 from a proxy)
    assert "NETGUARD_TEST_PROXY" not in os.environ
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        assert os.environ.get(k, "") != CT._PROXY_URL
    assert "insteadof'='git@github.com:" not in os.environ.get("GIT_CONFIG_PARAMETERS", "")


def test_the_guard_adds_no_foundry_variable_to_a_child():
    # the coordinator scrubs FOUNDRY_* from a sandboxed test's environment; the guard's own
    # marker must not bring one back (half B of the pre-check: test_repair_workspace)
    r = subprocess.run([sys.executable, "-c",
                        "import os; print([k for k in os.environ if k.upper().startswith('FOUNDRY_')])"],
                       capture_output=True, text=True, timeout=60,
                       env={"SYSTEMROOT": os.environ.get("SYSTEMROOT", ""), "PATH": os.environ.get("PATH", "")})
    assert r.stdout.strip() == "[]"
