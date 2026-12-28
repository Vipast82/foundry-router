"""tests/stand_in.py is the one place that writes a file beginning with `#!` (v0.181.364)."""
import ast
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.stand_in import stand_in

TESTS = Path(__file__).resolve().parent


def _starts_with_shebang(node, names: dict) -> bool:
    """The value written begins with `#!`: a literal, an f-string, a sum, .encode(), dedent(),
    a join whose first part does, or a name assigned such a value in the file."""
    if isinstance(node, ast.Constant):
        v = node.value
        return v.startswith(b"#!" if isinstance(v, bytes) else "#!") if isinstance(v, (str, bytes)) else False
    if isinstance(node, ast.JoinedStr):
        return bool(node.values) and _starts_with_shebang(node.values[0], names)
    if isinstance(node, ast.BinOp):
        return _starts_with_shebang(node.left, names)
    if isinstance(node, (ast.List, ast.Tuple)):
        return bool(node.elts) and _starts_with_shebang(node.elts[0], names)
    if isinstance(node, ast.Call):
        f = node.func
        name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
        if name in ("encode", "replace", "format", "strip", "lstrip") and isinstance(f, ast.Attribute):
            return _starts_with_shebang(f.value, names)
        if name == "join" and node.args:
            return _starts_with_shebang(node.args[0], names)
        if name in ("dedent", "str", "bytes") and node.args:
            return _starts_with_shebang(node.args[0], names)
        return False
    return isinstance(node, ast.Name) and names.get(node.id, False)


def _written_past_it(text: str) -> list:
    tree = ast.parse(text)
    names: dict = {}
    for _ in range(2):                  # a name may be assigned from another one later in the file
        for n in ast.walk(tree):
            if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name):
                names[n.targets[0].id] = names.get(n.targets[0].id) or _starts_with_shebang(n.value, names)
    ok = {a.asname or a.name for n in ast.walk(tree)
          if isinstance(n, ast.ImportFrom) and n.module == "tests.stand_in" for a in n.names}
    # a helper of the file that hands its text to the stand-in helper is fine too
    defs = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    for name, d in defs.items():
        if any(isinstance(c, ast.Call) and getattr(c.func, "id", "") in ok for c in ast.walk(d)):
            ok.add(name)
    bad = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        if isinstance(n.func, ast.Attribute) and n.func.attr in ("write_text", "write_bytes", "write",
                                                                  "writelines"):
            if n.args and _starts_with_shebang(n.args[0], names):
                bad.append(n.lineno)
        elif isinstance(n.func, ast.Name) and n.func.id not in ok and n.func.id in defs:
            if any(_starts_with_shebang(a, names) for a in n.args[1:]):
                bad.append(n.lineno)    # a helper of its own that writes the file past it
    return bad


def test_every_stand_in_command_is_written_by_the_helper():
    bad = {p.relative_to(TESTS).as_posix(): at for p in TESTS.rglob("*.py")
           if (at := _written_past_it(p.read_text(encoding="utf-8")))}
    assert bad == {}, "use tests/stand_in.py: without the executable bit Linux runs the real command"


def test_the_look_finds_the_ways_it_was_done():
    for src in ('p.write_bytes(b"#!/bin/bash\\nexit 22\\n")', 'p.write_text(f"#!/bin/sh\\necho {x}\\n")',
                'p.write_bytes(("#!/bin/bash\\n" + body).encode())', 'F = "#!/bin/sh\\n"\np.write_bytes(F.encode())',
                'f.write("#!/bin/sh\\nexit 1\\n")',
                'def t():\n    body = "#!/bin/sh\\n"\n    p.write_text(body)',
                'p.write_text(textwrap.dedent("""#!/bin/sh\n    exit 1\n"""))',
                'p.write_text("\\n".join(["#!/bin/sh", "exit 1"]))',
                'def _write(p, t):\n    p.write_text(t)\n_write(p, "#!/bin/sh\\n")'):
        assert _written_past_it(src), src
    assert _written_past_it('p.write_text("plain")\nstand_in(p, "#!/bin/sh\\n")') == []
    assert _written_past_it('from tests.stand_in import stand_in\n'
                            'def _w(p, t):\n    stand_in(p, t)\n_w(p, "#!/bin/sh\\n")') == []


def test_a_stand_in_runs_before_the_real_command(tmp_path):
    p = stand_in(tmp_path / "curl", "#!/bin/sh\necho stand-in\n")
    assert p.read_bytes() == b"#!/bin/sh\necho stand-in\n"                       # LF on Windows too
    assert stand_in(tmp_path / "data", b"x\r\n").read_bytes() == b"x\r\n"
    if sys.platform == "win32":
        pytest.skip("Windows has no executable bit")
    assert os.access(p, os.X_OK) and not os.access(tmp_path / "data", os.X_OK)
    sh = shutil.which("bash") or "/bin/sh"
    r = subprocess.run([sh, "-c", "curl"], capture_output=True, text=True,
                       env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"})
    assert r.stdout == "stand-in\n", r.stderr
