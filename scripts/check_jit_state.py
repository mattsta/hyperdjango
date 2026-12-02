"""Is CPython's JIT built into this interpreter, and is it on in this process?

The experimental JIT (``PYTHON_JIT=1``) is a build-time option as well as a
runtime switch: an interpreter built without it ignores the variable. Before
measuring what the JIT does to a workload, ask whether it can run at all.

Prints the interpreter, whether it is free-threaded, and ``sys._jit``'s
``is_available()`` (built in) and ``is_enabled()`` (on in this process).

Usage:
    uv run python scripts/check_jit_state.py
    PYTHON_JIT=1 uv run python scripts/check_jit_state.py
"""

import os
import sys
import sysconfig


def main() -> int:
    jit = sys._jit  # noqa: SLF001 — CPython's one reading of the JIT's state
    print(f"python {sys.version.split()[0]}  ({sys.executable})")
    print(f"free-threaded build: {bool(sysconfig.get_config_var('Py_GIL_DISABLED'))}")
    print(f"PYTHON_JIT={os.environ.get('PYTHON_JIT', '(unset)')}")
    print(f"jit available (built in): {jit.is_available()}")
    print(f"jit enabled (this process): {jit.is_enabled()}")
    config = sysconfig.get_config_var("CONFIG_ARGS") or ""
    flags = [arg for arg in config.split() if "jit" in arg.lower()]
    print(f"configure flags naming the jit: {flags or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
