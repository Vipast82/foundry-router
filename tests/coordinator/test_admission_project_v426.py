"""v0.181.426: the coordinator says whose project a helper is for when it asks the router whether
one may start; a router that does not know the parameter answers as before."""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from foundry_coordinator.adapters.foundry import FoundryClient
from tests.coordinator.test_helpers_cycle import env  # noqa: F401  (the fixture)

CLAUDE = "Foundry-Kilo-Helper-Claude"


@pytest.fixture()
def router():
    """Knows `persona` only, like a router before this version."""
    seen = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            u = urlsplit(self.path)
            seen.append((u.path, {k: v[0] for k, v in parse_qs(u.query).items()}))
            body = json.dumps({"admit": True, "state": "admit", "persona": seen[-1][1].get("persona")}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    s = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_port}", seen
    s.shutdown()
    s.server_close()


def test_the_project_is_in_the_question(router):
    url, seen = router
    f = FoundryClient(url, "")
    assert f.helper_admission(CLAUDE, project="game", vision=True, purpose="test_design")["admit"]
    assert f.helper_admission(CLAUDE)["admit"]
    assert seen[0][1]["project"] == "game" and seen[0][1]["persona"] == CLAUDE and "project" not in seen[1][1]


def test_a_coordinator_sends_it_and_an_older_router_still_admits(env, router):      # noqa: F811
    url, seen = router
    env["ff"].helper_admission = FoundryClient(url, "").helper_admission
    before = len(env["fake"].sessions)
    env["c"].tick()
    asked = [q for path, q in seen if path == "/v1/foundry/helpers/admission"]
    assert asked and all(q.get("project") == "game" for q in asked)
    assert len(env["fake"].sessions) > before


def test_every_place_that_asks_says_the_project():
    asks = []
    for p in sorted(Path(__file__).parents[2].joinpath("foundry_coordinator").rglob("*.py")):
        text = p.read_text(encoding="utf-8")
        asks += [(p.name, m.group(0)) for m in re.finditer(r"(?:\.helper_admission|\bafn)\([^\n]*", text)]
    assert len(asks) >= 6 and not [a for a in asks if "project=P.id" not in a[1]]


@pytest.mark.parametrize("n", [1, 3])
def test_a_users_limit_is_a_wait_with_its_time_and_no_outage(n):
    """The texts are the router's own (user_limits.py)."""
    from foundry_coordinator.infra import budget_reset_seconds
    from foundry_router.budget import _fmt_wait
    from foundry_router.user_limits import _full
    assert budget_reset_seconds(f"list_unavailable: {_full('kim', n)}") == 60
    said = "kim has used $1.00 of $1.00 in 24 hours on this connection: the next call of this size is possible in "
    assert budget_reset_seconds(said + _fmt_wait(3 * 3600 + 120)) == 3 * 3600 + 180
    assert budget_reset_seconds(said + _fmt_wait(130)) == 180
    assert budget_reset_seconds("connection refused") is None
