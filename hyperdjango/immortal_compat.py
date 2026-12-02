"""Pinning for the modules on the bootstrap import spine.

``hyperdjango.conf`` is imported by ``hyperdjango.logging``, which is imported
by the build front-end that PRODUCES the native extension (``hyper-build``), by
the test runner, and by the source-invariant gates — all of which must import
in an environment where no compiled extension can exist: a fresh checkout, the
CI lint job, an sdist build. ``hyperdjango.immortal`` reaches the extension for
``_immortalize``, so a module on that spine cannot import it directly without
recreating the chicken-and-egg failure ``tests/test_no_native_bootstrap.py``
exists to prevent.

This is the same boundary ``hyperdjango.logging._native_compat`` draws, for the
same spine and the same reason, and it is drawn once here rather than at each
call site: the choice is made at import, never per call.

When the extension is importable these names ARE
:func:`hyperdjango.immortal.immortal`, :func:`~hyperdjango.immortal.immortalize_values`,
:func:`~hyperdjango.immortal.pin_constants` and
:func:`~hyperdjango.immortal.pin_class` — same objects, same rules,
read that module before adding a call. When it is not, they are identity and
no-op: nothing is pinned, every table stays an ordinary object, and the process
doing the importing is a build or lint tool that will exit long before it
serves a request.

``is_immortal`` is deliberately NOT mirrored here. A caller asking whether a
table was actually pinned must be told the truth or be unable to ask at all; a
fallback answering False would read as "the pin was dropped" and one answering
True would hide exactly the regression the gate exists to catch. Tests import
it from :mod:`hyperdjango.immortal`, which requires the extension, as every
test on this platform does.
"""

from typing import TypeVar

try:
    from hyperdjango.immortal import (
        immortal,
        immortalize_values,
        pin_class,
        pin_constants,
    )
except ImportError, AttributeError:
    # No usable compiled extension: a bootstrap tool is importing us. Two
    # shapes reach here and they are the same situation. No extension at all
    # (a fresh checkout, the lint job) raises ImportError. An extension that
    # EXISTS but was built from older source raises AttributeError when
    # hyperdjango.native binds a name the old file does not export — and that
    # is precisely the state hyper-build is in the moment before it replaces
    # the file. The tool that produces the extension must not need the one it
    # is about to produce.

    _T = TypeVar("_T")

    def immortal[T](obj: _T) -> _T:
        """Return ``obj`` unchanged — nothing can be pinned without the
        extension, and a build tool has no per-request path to pin for."""
        return obj

    def immortalize_values(mapping: dict[str, object]) -> None:
        """Pin nothing; mirrors the real signature so call sites are identical."""

    def pin_class(cls: type) -> None:
        """Pin nothing; mirrors the real signature so call sites are identical."""

    def pin_constants(namespace: dict[str, object], names: tuple[str, ...]) -> None:
        """Pin nothing, but still refuse a name that does not exist.

        The typo check is source-invariant — it is about the module's own text,
        not about the interpreter — so it holds on this side of the boundary
        too, and a misspelled constant fails in the lint job rather than
        silently pinning nothing in the serving process.
        """
        for name in names:
            if name not in namespace:
                raise KeyError(
                    f"pin_constants: {name!r} is not defined in this namespace. "
                    f"Pin names that exist — a name that does not pins nothing, "
                    f"silently, and reads as if it had worked."
                )
