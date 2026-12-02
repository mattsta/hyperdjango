"""Which CPython C-API symbols does the native extension import outside abi3t?

PEP 803's abi3t is the stable ABI of free-threaded builds: on a free-threaded
3.15, ``Py_LIMITED_API >= 0x030f0000`` selects it (``pyabi.h``), and it also
makes ``PyObject`` opaque (``_Py_OPAQUE_PYOBJECT``). An extension built for it
loads on every later free-threaded CPython; one built per interpreter does not.

This lists every ``Py*``/``_Py*`` symbol the built extension imports (``nm -u``)
and checks each against what the pinned interpreter's own headers declare when
preprocessed for abi3t — a symbol no abi3t header names is one an abi3t build
could not use. For each, the Zig sources that name it.

    uv run python scripts/check_abi3t_symbols.py
    uv run python scripts/check_abi3t_symbols.py --json logs/abi3t_symbols.json
"""

import argparse
import json
import re
import subprocess
import sys
import sysconfig
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXTENSION = ROOT / "hyperdjango" / "_hyperdjango_native.cpython-315t-darwin.so"
ABI3T_VERSION = "0x030f0000"
_NAME = re.compile(r"\b_?Py[A-Za-z0-9_]*\b")


@dataclass(frozen=True, slots=True)
class Symbol:
    name: str
    in_abi3t: bool
    zig_files: list[str]


def imported_symbols(extension: Path) -> list[str]:
    out = subprocess.run(
        ["nm", "-u", str(extension)], capture_output=True, text=True, check=True
    ).stdout
    # nm prefixes every C symbol with one underscore on darwin: strip exactly one.
    names = {line.strip().removeprefix("_") for line in out.splitlines()}
    return sorted(n for n in names if _NAME.fullmatch(n))


def abi3t_names(include: str) -> set[str]:
    """Every Py/_Py identifier the headers mention preprocessed for abi3t."""
    done = subprocess.run(
        [
            "cc",
            "-E",
            "-P",
            f"-DPy_LIMITED_API={ABI3T_VERSION}",
            f"-I{include}",
            "-x",
            "c",
            "-",
        ],
        input="#include <Python.h>\n",
        capture_output=True,
        text=True,
        check=True,
    )
    return set(_NAME.findall(done.stdout))


def zig_users(name: str) -> list[str]:
    hits = subprocess.run(
        ["grep", "-rlw", name, str(ROOT / "zig" / "src")],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    return sorted(Path(p).name for p in hits.split())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--extension", type=Path, default=EXTENSION)
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args()
    include = sysconfig.get_paths()["include"]
    allowed = abi3t_names(include)
    symbols = [
        Symbol(name, name in allowed, [] if name in allowed else zig_users(name))
        for name in imported_symbols(args.extension)
    ]
    outside = [s for s in symbols if not s.in_abi3t]
    print(f"{len(symbols)} C-API symbols imported; {len(outside)} outside abi3t:")
    for s in outside:
        print(
            f"  {s.name:<42} {', '.join(s.zig_files) or '(inline / macro expansion)'}"
        )
    if args.json is not None:
        args.json.write_text(json.dumps([asdict(s) for s in symbols], indent=2) + "\n")
        print(f"→ {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
