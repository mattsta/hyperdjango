"""Validation gate: request-path modules render dates and durations natively.

Two standard-library calls do not scale across the serving threads, and both
had crept into per-request code where a rendered value calls them once each:

``timedelta.total_seconds()``
    divides the microsecond count by a constant it fetches from the datetime
    module's state per call — shared objects every thread that asks reaches.
    Measured alone: 30 % of the machine's control at 8 threads, 17 % at 24.
    Use ``hyperdjango.timedeltas.delta_seconds(delta)``: the same float, bit
    for bit, from the timedelta's fields.

``strftime`` — ``dt.strftime(spec)``, ``time.strftime(spec)``,
``format(dt, spec)``, an f-string ``{dt:%Y-%m-%d}``
    builds a time tuple, finds ``time.strftime`` through the import system and
    runs libc ``strftime`` per call: ~3 % of control at width. Use
    ``hyperdjango.timeformat.strftime_text(value, spec)``, which writes the
    numeric, C-locale-name and ``%z`` directives natively (``time_ops``) and is
    the ONE place that falls back to the object for anything else.

The scanned set is ``scripts/_scaling_required.py``'s ``REQUIRED_MODULES``
— the platform's per-request modules — plus the date renderers a request
reaches that are not on it (feeds, sitemaps, the version endpoint). The
builtin ``format()`` with a spec that is not a constant is refused on these
modules, since whether its first argument is a datetime is not visible in the
source; a constant spec with no directive (``format(h, "x")``, ``{r:.1%}``)
passes.

Detection is by syntax tree, so prose — a docstring describing what was
replaced — is not a use. An exemption names the module and the enclosing
function and says why that call is not on a request path; an exemption whose
call has gone is removed, which the second test enforces.
"""

import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _scaling_required import REQUIRED_MODULES  # noqa: E402
from _treescan import read_source  # noqa: E402

#: Date renderers a request reaches that are not on the scaling registry's list.
EXTRA_MODULES: tuple[str, ...] = (
    "hyperdjango/sitemaps.py",
    "hyperdjango/syndication.py",
    "hyperdjango/versioning.py",
)

#: ``(module, enclosing function)`` → why that call is not on a request path.
_ALLOWED: dict[tuple[str, str], str] = {
    ("hyperdjango/timeformat.py", "strftime_text"): (
        "the one sanctioned fallback: format(value, spec) runs only for a value "
        "or spec the native formatter declines, so every spec answers or "
        "raises exactly as before"
    ),
    ("hyperdjango/logging/_handler.py", "render_template"): (
        "the logging package's own fallback behind the same native formatter, "
        "reached only for a value or spec _time_strftime declines; logging sits "
        "on the bootstrap import spine and cannot import hyperdjango.timeformat, "
        "which requires the compiled extension"
    ),
}

#: A strftime directive: ``%`` then a letter, ``%`` or ``:`` (``%:z``). A
#: numeric spec's trailing percent (``.1%``) is not one.
_DIRECTIVE = re.compile(r"%[A-Za-z%:]")


def _scanned() -> list[str]:
    return [rel for rel in (*REQUIRED_MODULES, *EXTRA_MODULES) if rel.endswith(".py")]


def _is_percent_spec(node: ast.expr | None) -> bool:
    """A constant format spec that is a strftime spec (it carries a ``%``)."""
    if node is None:
        return False
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return _DIRECTIVE.search(node.value) is not None
    if isinstance(node, ast.JoinedStr):
        return any(
            isinstance(part, ast.Constant)
            and isinstance(part.value, str)
            and _DIRECTIVE.search(part.value) is not None
            for part in node.values
        )
    return False


def _is_strftime_format(call: ast.Call) -> bool:
    """``format(value, spec)`` whose spec is, or may be, a strftime spec.

    A constant spec is judged by its text (``format(n, "x")`` is not); any
    other spec cannot be told apart from a date spec in the source, so it is
    refused.
    """
    spec = call.args[1]
    if isinstance(spec, ast.Constant):
        return isinstance(spec.value, str) and _DIRECTIVE.search(spec.value) is not None
    return True


def _uses(tree: ast.AST) -> list[tuple[int, str, str]]:
    """``(line, enclosing function, what)`` for every refused call."""
    found: list[tuple[int, str, str]] = []

    def walk(node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = scope
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = child.name
            if isinstance(child, ast.Call):
                func = child.func
                if isinstance(func, ast.Attribute) and func.attr in (
                    "strftime",
                    "total_seconds",
                ):
                    found.append((child.lineno, inner, f".{func.attr}()"))
                elif (
                    isinstance(func, ast.Name)
                    and func.id == "format"
                    and len(child.args) >= 2
                    and _is_strftime_format(child)
                ):
                    found.append((child.lineno, inner, "format(value, spec)"))
            elif isinstance(child, ast.FormattedValue) and _is_percent_spec(
                child.format_spec
            ):
                found.append((child.lineno, inner, "f-string {value:%...}"))
            walk(child, inner)

    walk(tree, "<module>")
    return found


def _module_uses(rel: str) -> list[tuple[int, str, str]] | None:
    text = read_source(REPO_ROOT / rel)
    if text is None:
        return None  # a file another test removed mid-scan
    return _uses(ast.parse(text))


def test_no_stdlib_time_formatting_on_a_request_path():
    offenders: list[str] = []
    for rel in _scanned():
        for line, scope, what in _module_uses(rel) or ():
            if (rel, scope) in _ALLOWED:
                continue
            offenders.append(f"{rel}:{line} in {scope}: {what}")
    assert not offenders, (
        "timedelta.total_seconds() and strftime/format(dt, spec) do not scale "
        "across serving threads (17-30 % and ~3 % of control). Use "
        "hyperdjango.timedeltas.delta_seconds and "
        "hyperdjango.timeformat.strftime_text:\n\n" + "\n".join(offenders)
    )


def test_the_allowlist_only_shrinks():
    stale = [
        f"{rel} {scope}"
        for rel, scope in _ALLOWED
        if not any(s == scope for _line, s, _what in _module_uses(rel) or ())
    ]
    assert not stale, f"no longer make the call — drop them from _ALLOWED: {stale}"


def test_every_allowlist_entry_carries_a_reason():
    thin = [key for key, why in _ALLOWED.items() if len(why.split()) < 12]
    assert not thin, f"an exemption needs a reason saying why it is cold: {thin}"


def test_the_detector_sees_every_spelling():
    """Each refused spelling is found, and prose about it is not."""
    source = (
        '"""dt.strftime("%Y") in a docstring is prose."""\n'
        "def a(dt, td, spec):\n"
        "    dt.strftime('%Y')\n"
        "    td.total_seconds()\n"
        "    format(dt, spec)\n"
        "    return f'{dt:%Y-%m-%d}'\n"
        "def b(n, ratio):\n"
        "    return f'{n:02d}{ratio:.1%}' + format(n) + format(n, 'x')\n"
    )
    whats = sorted(what for _line, _scope, what in _uses(ast.parse(source)))
    assert whats == [
        ".strftime()",
        ".total_seconds()",
        "f-string {value:%...}",
        "format(value, spec)",
    ], whats


def test_the_gate_reads_the_hot_modules():
    scanned = _scanned()
    assert len(scanned) >= 20
    missing = [rel for rel in scanned if not (REPO_ROOT / rel).is_file()]
    assert not missing, missing
