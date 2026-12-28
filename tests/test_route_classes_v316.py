"""v0.181.316: every router route is classified (plan 10.4, phase 4 item 4.3). A new route
that is not admin, key-scoped, checks its own credential, or is a listed open path fails
here, so nothing ships open by accident."""

import ast
import inspect
import textwrap

from foundry_router import route_classes as RC


def test_every_route_is_classified(app):
    missing = [(p, m) for p, m, c in RC.table(app) if c is None]
    assert not missing, ("classify these routes in foundry_router/route_classes.py "
                         f"(admin, key-scoped, own credential or open): {missing}")


def test_the_open_and_own_lists_name_real_routes(app):
    paths = {p for p, _, _ in RC.table(app)}
    assert set(RC.OPEN) <= paths, set(RC.OPEN) - paths
    assert set(RC.OWN) <= paths, set(RC.OWN) - paths
    for prefix in RC.OWN_PREFIX:
        assert any(p.startswith(prefix) for p in paths), prefix


def test_a_new_route_beside_an_own_one_is_not_classified():
    """Own routes are listed by exact path: a new /auth/x, /hooks/media-gen/x, /mcpx or
    /media/a/x/y must be looked at before it ships."""
    for p in ("/auth/reset", "/hooks/media-gen/status", "/mcpadmin", "/mcp-servers",
              "/media/a/{token}/raw"):
        assert RC.classify(p) is None, p
    assert RC.classify("/mcp") == "own" and RC.classify("/mcp/p/{name}") == "own"
    assert RC.classify("/tools/p/x", mcp_base="/tools") == "own"
    assert RC.classify("/mcp/p/x", mcp_base="/tools") is None


def test_websocket_routes_are_never_classified():
    """The client-auth middleware never looks at a websocket, so a websocket route always
    needs its own reviewed entry."""
    from fastapi import FastAPI
    a = FastAPI()

    @a.websocket("/admin/ws")
    async def ws(websocket):                                     # pragma: no cover
        return None
    assert [c for p, _, c in RC.table(a) if p == "/admin/ws"] == [None]


def test_foundry_mcp_routes_follow_its_base_path(client):
    """The aggregator mounts at its configured base path when it is on; the classes follow
    that path, whatever it is."""
    svc = client.app.state.services
    base = svc.config_store.config.mcp_aggregator.base_path
    assert RC.classify((base or "/mcp").rstrip("/") + "/p/x", base) == "own"


def test_open_routes_hold_no_data(app):
    """An open route answers the same to everybody: only probes, page shells and statics."""
    for p, _, c in RC.table(app):
        if c == "open":
            assert p in RC.OPEN


def test_every_control_center_route_checks_its_session(app):
    """`own` for /control/api is only true while every route there calls control_api._op
    (or is the sign-in itself)."""
    from foundry_router import player_walk
    # the helper of the player walk and the pictures: its own first call is _op, with the same word
    assert "s = _op(request, mutate=mutate)" in inspect.getsource(player_walk._reader)
    bad = []
    for r in app.routes:
        p = getattr(r, "path", "")
        if not p.startswith("/control/api/") or p == "/control/api/login":
            continue
        fn = getattr(r, "endpoint", None)
        while getattr(fn, "__wrapped__", None) is not None:
            fn = fn.__wrapped__
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        body = tree.body[0].body
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            body = body[1:]                                      # the docstring
        while body and isinstance(body[0], (ast.Import, ast.ImportFrom)):
            body = body[1:]                                      # local imports
        first = body[0] if body else None
        call = None
        for node in ast.walk(first) if first is not None else ():
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") in ("_op", "_reader"):
                call = node
                break
        writes = set(getattr(r, "methods", ()) or ()) - {"GET", "HEAD", "OPTIONS"}
        if call is None:
            bad.append((p, "the first statement does not call _op"))
        elif writes and not any(k.arg == "mutate" and getattr(k.value, "value", None) is True
                                for k in call.keywords) \
                and not (call.func.id == "_reader" and len(call.args) == 3
                         and getattr(call.args[2], "value", None) is True):
            bad.append((p, "a write without _op(request, mutate=True)"))
    assert not bad, f"control center routes that do not check the session: {bad}"


def test_classes_follow_the_middleware():
    assert RC.classify("/admin/api/users") == "admin"
    assert RC.classify("/v1/chat/completions") == "key:inference"
    assert RC.classify("/v1/foundry/secrets/pull") == "key:secrets"
    assert RC.classify("/auth/login") == "own"
    assert RC.classify("/health") == "open"
    assert RC.classify("/some/new/thing") is None
