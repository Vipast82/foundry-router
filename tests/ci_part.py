"""ci_part.py K N: the test files of part K of N, one per line (.github/workflows/tests-linux.yml).

The whole suite no longer fits one GitHub job, so N jobs share it. Every test file is in exactly one
part (tests/test_sign_sums_r2a_v358.py holds that): a file nobody lists would let a release be signed
without its tests. The biggest files are dealt out first, each to the part with the least so far."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def files(root: Path = ROOT) -> list:
    """Every file pytest collects from tests/ (its two default names)."""
    return sorted({p.relative_to(root).as_posix() for name in ("test_*.py", "*_test.py")
                   for p in (root / "tests").rglob(name)})


def part(k: int, n: int, root: Path = ROOT) -> list:
    if not 1 <= k <= n:
        raise SystemExit(f"part {k} of {n}: there is no such part")
    size = {f: (root / f).stat().st_size for f in files(root)}
    parts, load = [[] for _ in range(n)], [0] * n
    for f in sorted(size, key=lambda f: (-size[f], f)):
        i = load.index(min(load))
        parts[i].append(f)
        load[i] += size[f]
    if not parts[k - 1]:
        raise SystemExit(f"part {k} of {n} has no test file")
    return sorted(parts[k - 1])


if __name__ == "__main__":
    print("\n".join(part(int(sys.argv[1]), int(sys.argv[2]))))
