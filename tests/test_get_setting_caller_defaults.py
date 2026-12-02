"""Gate: no caller states a default for a registered setting.

What was wrong. ``get_setting(name, default)`` resolves Django → env →
``DEFAULTS`` → the caller's default, so for a name in ``DEFAULTS`` the caller's
default never applies. Sixty-odd call sites passed one anyway — most restating
the registered value (harmless until the two drift), some stating a different
one that silently lost: semantic_search's ``EMBEDDINGS_API_URL`` fallback
``https://api.openai.com/v1`` was overridden by the registered ``""`` (every
embedding call went to ``/embeddings``), hyperai's ``CORS_ORIGINS`` ``["*"]``
was dead, every ``__main__`` ``get_setting("PORT", 86xx)`` returned 8000.

What the fix is. ``get_setting`` refuses a caller default for a registered
name (``TypeError`` naming it); a service whose default differs from the
platform's states it in the ``DEFAULTS`` tier, the way it states
``DATABASE_URL``.

What this holds: no call under ``hyperdjango/``, ``services/``, ``scripts/`` or
``tests/`` passes
``get_setting`` (or ``_get_setting``) a default for a name in ``DEFAULTS``.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402

from hyperdjango.conf import DEFAULTS, get_setting  # noqa: E402

_READERS = frozenset({"get_setting", "_get_setting"})


@dataclass(frozen=True, slots=True)
class StatedDefault:
    """A ``get_setting(NAME, default)`` call for a registered NAME."""

    path: str
    line: int
    name: str
    #: The default as written, and the registered value that wins over it.
    stated: str
    registered: str


def stated_defaults_in(source: str, path: str) -> list[StatedDefault]:
    found: list[StatedDefault] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = (
            func.id
            if isinstance(func, ast.Name)
            else func.attr
            if isinstance(func, ast.Attribute)
            else ""
        )
        if name not in _READERS or not node.args:
            continue
        first = node.args[0]
        has_default = len(node.args) > 1 or any(
            kw.arg == "default" for kw in node.keywords
        )
        if (
            has_default
            and isinstance(first, ast.Constant)
            and isinstance(first.value, str)
            and first.value in DEFAULTS
        ):
            stated = (
                node.args[1]
                if len(node.args) > 1
                else next(kw.value for kw in node.keywords if kw.arg == "default")
            )
            found.append(
                StatedDefault(
                    path=path,
                    line=node.lineno,
                    name=first.value,
                    stated=ast.unparse(stated),
                    registered=repr(DEFAULTS[first.value]),
                )
            )
    return found


def test_no_caller_default_for_a_registered_setting() -> None:
    tracked = repo_files(REPO_ROOT)
    offenders: list[str] = []
    for tree in ("hyperdjango", "services", "scripts", "tests"):
        for path in sorted(shipped((REPO_ROOT / tree), "*.py")):
            # conf.py defines the reader; this file calls it with a default on
            # purpose, to prove the refusal.
            if path not in tracked or path.name == "conf.py" or path == Path(__file__):
                continue
            source = read_source(path)
            if source is None:
                continue
            rel = path.relative_to(REPO_ROOT).as_posix()
            offenders.extend(
                f"{d.path}:{d.line}: {d.name} (stated {d.stated}, registered "
                f"{d.registered})"
                for d in stated_defaults_in(source, rel)
            )
    assert offenders == [], (
        "a caller default for a registered setting never applies (DEFAULTS "
        "wins): drop it, or state a service's own value in DEFAULTS:\n  "
        + "\n  ".join(offenders)
    )


def test_get_setting_refuses_one_at_runtime() -> None:
    try:
        get_setting("DEBUG", True)
    except TypeError as exc:
        assert "DEBUG" in str(exc)
    else:
        raise AssertionError("get_setting accepted a default for DEBUG")
    # An unregistered name still takes the caller's default.
    assert get_setting("NOT_A_REGISTERED_SETTING_X", 7) == 7


def test_the_detector_fires() -> None:
    hit = stated_defaults_in('x = get_setting("PORT", 8600)\n', "x.py")
    keyword = stated_defaults_in('x = _get_setting("DEBUG", default=1)\n', "x.py")
    bare = stated_defaults_in('x = get_setting("PORT")\n', "x.py")
    foreign = stated_defaults_in('x = get_setting("NOT_REGISTERED_Y", 1)\n', "x.py")
    assert [d.name for d in hit] == ["PORT"]
    assert [d.name for d in keyword] == ["DEBUG"]
    assert bare == [] and foreign == []
