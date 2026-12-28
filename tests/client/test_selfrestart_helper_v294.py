"""v0.181.294: Restart client started no successor.

The detached helper is a `python -c` script. v0.181.263 replaced its
`sys.platform == "win32"` with `_plat.is_windows()`, a name the script never
imports, so it died with NameError before Popen and the old client exited
alone. The old test faked popen and never ran the helper text."""

import ast
import pathlib
import socket
import subprocess
import sys

from foundry_client import selfrestart

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_the_helper_script_reaches_popen(tmp_path):
    """Run the real helper: a free port (nothing to wait for) and an exe that does
    not exist, so the only way it can fail is at Popen (FileNotFoundError /
    OSError), never NameError before it."""
    missing = str(tmp_path / "no-such-python.exe")
    r = subprocess.run([sys.executable, "-c", selfrestart.HELPER, str(_free_port()),
                        str(tmp_path), missing, "start", "", "5"],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=60)
    assert "NameError" not in r.stderr, r.stderr
    assert r.returncode != 0
    assert ("FileNotFoundError" in r.stderr or "OSError" in r.stderr
            or "PermissionError" in r.stderr), r.stderr


def test_the_helper_names_are_all_defined_in_the_script():
    """Every name the helper loads is a builtin, imported, or assigned in it."""
    tree = ast.parse(selfrestart.HELPER)
    import builtins
    bound = set(dir(builtins))
    for n in ast.walk(tree):
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            bound |= {(a.asname or a.name).split(".")[0] for a in n.names}
        elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            bound.add(n.id)
        elif isinstance(n, (ast.FunctionDef, ast.ClassDef)):         # v0.181.372: the helper's own
            bound.add(n.name)
        elif isinstance(n, ast.arg):
            bound.add(n.arg)
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)
            and isinstance(n.ctx, ast.Load)}
    assert used <= bound, sorted(used - bound)


def test_no_script_text_in_the_packages_uses_the_platform_module():
    """A multi-line string that mentions `_plat.` is script text run on its own,
    where the module alias does not exist (the same mistake, anywhere)."""
    bad = []
    for pkg in ("foundry_router", "foundry_coordinator", "foundry_client",
                "foundry_automation", "foundry_training"):
        for p in (ROOT / pkg).rglob("*.py"):
            tree = ast.parse(p.read_text(encoding="utf-8"))
            for n in ast.walk(tree):
                if (isinstance(n, ast.Constant) and isinstance(n.value, str)
                        and "\n" in n.value and "_plat." in n.value):
                    bad.append(f"{p.relative_to(ROOT)}:{n.lineno}")
    assert not bad, bad
