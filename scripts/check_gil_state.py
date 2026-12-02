"""
Is the GIL actually off — and if it came back, which import brought it?

A free-threaded build does not guarantee a GIL-free process. Importing a C
extension that does not declare `Py_mod_gil = Py_MOD_GIL_NOT_USED` makes
CPython re-enable the GIL at runtime, silently: nothing raises, nothing warns
on stderr by default, and every thread in the process starts serializing. A
concurrency benchmark run in that state measures scheduling, not scaling.

This imports candidate modules one at a time and reports the first one after
which `sys._is_gil_enabled()` flips, which names the offender directly instead
of leaving it to be guessed at.

Usage:
    uv run --no-sync python scripts/check_gil_state.py
    uv run --no-sync python scripts/check_gil_state.py --modules numpy,torch
"""

import argparse
import importlib
import sys
from dataclasses import dataclass

# Ordered cheapest-first. The framework's own extension leads, since a GIL
# re-enabled by our own build is a bug we own rather than one we inherit.
DEFAULT_MODULES: tuple[str, ...] = (
    "hyperdjango._hyperdjango_native",
    "hyperdjango",
    "jinja2",
    "numpy",
    "regex",
    "tokenizers",
    "safetensors",
    "huggingface_hub",
    "transformers",
)


@dataclass(slots=True, frozen=True)
class ImportProbe:
    """What one import did to the GIL."""

    module: str
    imported: bool
    gil_after: bool
    error: str = ""


def gil_enabled() -> bool:
    """True when the interpreter is serializing threads.

    Absent on a non-free-threaded build, where the GIL is unconditionally on.
    """
    probe = sys._is_gil_enabled  # noqa: SLF001 — the only way to read this
    return bool(probe())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--modules",
        default="",
        help="comma-separated module list (default: framework + HF stack)",
    )
    args = parser.parse_args()
    modules = (
        tuple(m.strip() for m in args.modules.split(",") if m.strip())
        or DEFAULT_MODULES
    )

    free_threaded = not sys._is_gil_enabled.__doc__ is None  # attribute exists
    print(f"python {sys.version.split()[0]}  free-threaded build: {free_threaded}")
    start = gil_enabled()
    print(f"GIL at startup: {'ENABLED' if start else 'disabled'}\n")

    if start:
        print(
            "The GIL is on before any import — this is not a free-threaded "
            "interpreter, or it was forced on via PYTHON_GIL/-X gil."
        )
        return 1

    print(f"{'module':<38}{'imported':>10}{'GIL after':>12}")
    probes: list[ImportProbe] = []
    for name in modules:
        try:
            importlib.import_module(name)
            probes.append(ImportProbe(name, True, gil_enabled()))
        except Exception as exc:
            probes.append(
                ImportProbe(name, False, gil_enabled(), f"{type(exc).__name__}: {exc}")
            )
        p = probes[-1]
        state = "ENABLED" if p.gil_after else "off"
        note = "" if p.imported else "  (not installed / failed)"
        print(f"{p.module:<38}{str(p.imported):>10}{state:>12}{note}")

    culprits = [p for p in probes if p.gil_after]
    print()
    if not culprits:
        print("GIL stayed off through every import — threads run in parallel.")
        return 0

    first = culprits[0]
    print(f"GIL re-enabled by: {first.module}")
    print(
        "Every thread in this process now serializes. Any concurrency "
        "measurement taken after this import is measuring the GIL."
    )
    print("\nFix options, in order of preference:")
    print("  1. Upgrade the module to a version that declares free-threading support.")
    print("  2. Avoid importing it in the serving process.")
    print(
        "  3. If it is ours, add Py_mod_gil = Py_MOD_GIL_NOT_USED to the "
        "module definition — only after auditing it for shared mutable state."
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
