"""v0.181.404: the router with only the folders its Docker image has.

The folders come from the Dockerfile's own COPY lines, so an import (also one inside a function) of
something the image lacks fails here and not on a router."""
import ast
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# not needed by the router: read when they are there, with an answer of their own when not
OPTIONAL = {"foundry_client"}


def copied() -> list:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    final = text[text.rindex("\nFROM "):]
    out = []
    for line in re.findall(r"(?m)^COPY (?!--from)(.+)$", final):
        *src, _dst = line.split()
        out += [s.rstrip("/") for s in src]
    return out


@pytest.fixture(scope="module")
def image(tmp_path_factory):
    app = tmp_path_factory.mktemp("img") / "app"
    app.mkdir()
    for name in copied():
        src = ROOT / name
        if src.is_dir():
            shutil.copytree(src, app / name, ignore=shutil.ignore_patterns(
                "__pycache__", "*.pyc", "project.toml"))
        else:
            shutil.copy(src, app / name)
    return app


def test_every_import_of_the_repository_is_in_the_image(image):
    ours = {p.name for p in ROOT.iterdir() if (p / "__init__.py").is_file()}
    assert {"foundry_platform", "foundry_coordinator", "foundry_client"} <= ours
    missing = set()
    for f in [*(image / "foundry_router").rglob("*.py"), *(image / "foundry_automation").rglob("*.py")]:
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            names = []
            if isinstance(n, ast.Import):
                names = [a.name for a in n.names]
            elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
                names = [n.module]
            for name in names:
                top = name.split(".")[0]
                if top not in ours or top in OPTIONAL:
                    continue
                p = image.joinpath(*name.split("."))
                if not p.with_suffix(".py").is_file() and not (p / "__init__.py").is_file():
                    missing.add(f"{f.relative_to(image).as_posix()}: {name}")
    assert not missing


OPEN_ALL = r"""
import json, os, socket, sys
from pathlib import Path
here = Path.cwd()
sys.path[:] = [str(here)] + [p for p in sys.path if p and not (Path(p) / "foundry_router").is_dir()]
real = socket.socket.connect
def connect(self, addr):
    if isinstance(addr, tuple) and addr[0] not in ("127.0.0.1", "::1", "localhost"):
        raise ConnectionRefusedError("no network in this test")
    return real(self, addr)
socket.socket.connect = connect
import foundry_router
assert Path(foundry_router.__file__).is_relative_to(here), foundry_router.__file__
from fastapi.testclient import TestClient
from foundry_router.main import create_app
app = create_app(Path(sys.argv[1]) / "config.yaml", Path(sys.argv[1]) / "foundry.sqlite")
out = {}
with TestClient(app, raise_server_exceptions=False, base_url="https://testserver", headers={"Authorization": "Bearer fnd_image_test_1234567"}) as c:
    r = c.post("/control/api/login", json={"key": "fnd_image_test_1234567"})
    assert r.status_code == 200, r.text
    csrf = {"x-foundry-csrf": r.json()["csrf"]}
    for r in app.routes:
        path = getattr(r, "path", "")
        if "GET" not in (getattr(r, "methods", None) or ()) or "{" in path:
            continue
        if not path.startswith(("/admin/api/", "/control/api/", "/ui")) or path.endswith(("/stream", "/events", "/tail")):
            continue
        a = c.get(path)
        out[path] = [a.status_code, a.text[:400] if a.status_code >= 500 else ""]
    a = c.post("/control/api/newgame", headers=csrf, json={
        "id": "imagegame", "name": "Image", "repo": "https://github.com/a/ImageGame.git", "studio_sync": "mcp_push",
        "client": "opencode", "test_place_id": "123", "test_universe_id": 456, "live_place_id": 789})
    out["new game"] = [a.status_code, a.text[:400]]
Path(sys.argv[1], "out.json").write_text(json.dumps(out), encoding="utf-8")
"""


@pytest.mark.network_ok        # the client guide asks GitHub; here nothing answers
def test_every_admin_page_answers_with_only_the_images_folders(image, tmp_path):
    (tmp_path / "config.yaml").write_text(
        "clients: [{name: t, key: fnd_image_test_1234567, scopes: [admin]}]\n"
        "agent_brain: {endpoint: 'http://127.0.0.1:9'}\n"
        "backend_pool: {mode: internal, internal: {backends: []}}\n", encoding="utf-8")
    (tmp_path / "open.py").write_text(OPEN_ALL, encoding="utf-8")
    env = {**os.environ, "FOUNDRY_DISABLE_BACKGROUND": "1", "FOUNDRY_DATA_DIR": str(tmp_path),
           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": ""}
    r = subprocess.run([sys.executable, str(tmp_path / "open.py"), str(tmp_path)], cwd=image, env=env,
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    assert r.returncode == 0, r.stderr[-3000:]
    out = json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))
    assert out["/admin/api/releases"][0] == 200 and out["/control/api/newgame"][0] == 200
    assert out.pop("new game")[0] == 200 and len(out) > 100
    assert not {p: v for p, v in out.items() if v[0] >= 500 and "NotFound" in v[1]}
    assert not {p: v for p, v in out.items() if v[0] == 500}
