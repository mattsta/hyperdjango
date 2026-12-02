"""Validation gate: nothing asks the native extension what it can do.

The platform requires the native extension and says so in its own conventions:
no fallbacks, fail hard if it is not built. A symbol probe —
``hasattr(_native, "x")`` with a Python branch below it, or a per-call
``getattr(_native, name, None)`` — quietly converts that into "whatever this
build happens to export", and the branch it guards is what actually runs when
the answer is no.

That is not a style point. The branches this gate was written to keep out gave
DIFFERENT ANSWERS from the native calls they stood in for: a Python int-range
fallback accepted ``1.5`` as a bounded integer, and an email regex fallback
refused addresses the SIMD scanner accepts. An extension built without one
symbol would have changed what a whole surface means, with nothing anywhere
saying it had — which is exactly the failure a probe is supposed to prevent and
precisely the one it causes.

Three shapes are checked:

* ``hasattr``/``getattr`` against the native module — never allowed. A missing
  symbol must fail at the import that names it.
* a ``try``-wrapped import of ``_hyperdjango_native`` with an ``except
  ImportError`` — allowed only in the files listed below, each of which cannot
  do its job any other way and says so in its own docstring. The list is the
  point: one stated set of carve-outs, rather than a handful of unstated ones
  that each looked locally reasonable.
* an import of ``_hyperdjango_native`` INSIDE a function — the deferred form of
  the same question. A module that names its native symbols in its header
  declares what it needs of the extension where anything reading the file can
  see it; one that imports inside a call defers the failure to whichever call
  path runs first, re-runs the import machinery per call, and is one
  ``except ImportError`` away from becoming a probe. The regex carve-out list
  above governs this one too: a file allowed to guard its import is allowed to
  defer it.

The carve-out list is deliberately shared. Both remaining shapes are ways of
saying "maybe the extension is not there", so a file that genuinely cannot
assume it is named once.
"""

import ast
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from _treescan import shipped  # noqa: E402

_PACKAGE = Path(__file__).resolve().parent.parent / "hyperdjango"

# `hasattr(_native, ...)` / `getattr(_hyperdjango_native, ...)` and friends —
# any reflective question put to the native module.
_REFLECTION = re.compile(
    r"\b(?:hasattr|getattr)\s*\(\s*(?:_native|_hyperdjango_native|"
    r"hyperdjango\._hyperdjango_native)\b"
)

_NATIVE_IMPORT = re.compile(r"^\s*(?:from|import)\s+.*_hyperdjango_native")

# Files permitted to guard a native import with `except ImportError`, and why.
# A new entry needs a reason of the same kind: the file must be unable to do its
# job with a hard import, not merely more convenient without one.
_IMPORT_GUARD_ALLOWED = {
    # Sits on the import spine of `hyper-build`, which PRODUCES the extension,
    # and of the test runner and the source-only gates. It must import before
    # the artifact exists.
    "logging/_native_compat.py",
    # This function IS the preflight probe: a hard import would abort the CLI
    # with a raw ImportError before anything could turn it into the build
    # command the user needs.
    "services_runner.py",
    # The doctor's own probe, for the same reason one step earlier: a hard
    # import here aborts `import hyperdjango.doctor`, so `hyper doctor
    # --category build` — the command that exists to report a missing build —
    # could not start on the checkout that has one. Its outcome selects which
    # checks are REGISTERED; it is not a fallback inside any of them.
    "doctor/_native.py",
    # On the same spine as logging: the logger's writer is a platform thread
    # and the test runner maps over a ContextIsolatingExecutor, and every such
    # thread marks itself per-op with the driver. With no extension there is
    # no pool and no connection to pin, so the no-op it binds instead is the
    # same contract; `hyperdjango.database` hard-imports the symbol, so an
    # extension without it still fails wherever the database is used.
    "threadstart.py",
}


def _sources() -> list[Path]:
    return sorted(p for p in shipped(_PACKAGE, "*.py"))


def _relative(path: Path) -> str:
    return str(path.relative_to(_PACKAGE))


def test_nothing_probes_the_native_module_for_a_symbol():
    offenders = []
    for path in _sources():
        for lineno, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            if _REFLECTION.search(line):
                offenders.append(f"{_relative(path)}:{lineno}: {line.strip()}")
    assert not offenders, (
        "the native extension is required, so a symbol it exports is imported "
        "by name and a symbol it does not export is an import error. Asking "
        "whether it has one implies a branch for when it does not:\n\n"
        + "\n".join(offenders)
    )


def test_a_guarded_native_import_is_one_of_the_stated_carve_outs():
    offenders = []
    for path in _sources():
        relative = _relative(path)
        if relative in _IMPORT_GUARD_ALLOWED:
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        for lineno, line in enumerate(lines, start=1):
            if not _NATIVE_IMPORT.match(line):
                continue
            # A guarded import is one whose enclosing block is a `try` with an
            # `except ImportError`. Look back for the `try:` and forward for the
            # handler, within the small window such a guard occupies.
            window_back = lines[max(0, lineno - 6) : lineno]
            window_forward = lines[lineno : lineno + 8]
            in_try = any(stripped.strip() == "try:" for stripped in window_back)
            handles = any("except ImportError" in ahead for ahead in window_forward)
            if in_try and handles:
                offenders.append(f"{relative}:{lineno}: {line.strip()}")
    assert not offenders, (
        "a native import guarded by `except ImportError` is a fallback path. "
        "Either the file belongs on the stated carve-out list in this gate, "
        "with the reason it cannot use a hard import, or the import is "
        "unconditional:\n\n" + "\n".join(offenders)
    )


def _native_imports_inside_functions(tree: ast.Module) -> list[ast.stmt]:
    """Every ``_hyperdjango_native`` import statement nested inside a function."""
    found: list[ast.stmt] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for sub in ast.walk(node):
            if isinstance(sub, ast.ImportFrom):
                if sub.module and "_hyperdjango_native" in sub.module:
                    found.append(sub)
            elif isinstance(sub, ast.Import) and any(
                "_hyperdjango_native" in alias.name for alias in sub.names
            ):
                found.append(sub)
    return found


def test_no_native_import_is_deferred_into_a_function():
    """A module declares what it needs of the extension in its header.

    The deferred form is the same question as a probe, asked later: the failure
    lands on whichever call path runs first rather than at import, the import
    machinery re-runs per call, and the file's header no longer says what native
    surface it depends on. It is also where a guard grows — one of the two
    offenders this was written against had already acquired an
    ``except ImportError`` that this gate's window was too short to see, and it
    silently skipped registering the hstore and vector type OIDs.
    """
    offenders = []
    for path in _sources():
        relative = _relative(path)
        if relative in _IMPORT_GUARD_ALLOWED:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        offenders.extend(
            f"{relative}:{node.lineno}"
            for node in _native_imports_inside_functions(tree)
        )
    assert not offenders, (
        "the native extension is required, so the symbols a module uses are "
        "imported by name at its top. An import inside a function defers the "
        "failure to a call path and hides the dependency from the file's "
        "header:\n\n" + "\n".join(offenders)
    )


def test_the_carve_out_list_names_only_files_that_exist():
    """A stale entry silently re-opens the rule for a path that moved."""
    missing = [
        name for name in _IMPORT_GUARD_ALLOWED if not (_PACKAGE / name).is_file()
    ]
    assert not missing, f"carve-out list names files that do not exist: {missing}"
