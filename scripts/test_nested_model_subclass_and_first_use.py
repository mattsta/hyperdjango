#!/usr/bin/env python3
# hyper-test: unit
"""A nested model field takes its model or any subclass of it, in every engine,
and the first nested construction is safe from any number of threads at once.

Subclasses. The native constructor (``validateNestedModel`` in
``zig/src/model_validator.zig``) passed a nested value through only when its
type WAS the field's model — one pointer compare — so an instance of a
subclass fell to "Expected Inner or dict, got SubInner", while the Python
validator's ``isinstance`` took the same instance. Which answer a caller got
depended on which engine its class landed on. Now both engines take an
instance of the model or of a subclass as it is (it was validated when it was
built, and a subclass carries every field the model declares) and refuse
anything else with the same message. Proved here for a class on the
ultra-fast native constructor, one on the hybrid constructor and one on the
Python path, through ``cls(**kw)``, ``model_validate`` and the batch
validator: the subclass instance is kept (the very object), a ``list[Inner]``
keeps a subclass element, an unrelated model instance is refused with one
message everywhere, and a mapping read through ``json_loads_model`` builds the
same nested model the constructor builds.

First use. The native nested-model paths passed their mapping to
``PyObject_Call`` with a module-global empty tuple that the FIRST constructing
thread created and stored with a plain unsynchronised write — two threads
building their first nested model at once both saw it missing, both created
one, and one store was lost (a data race on a global, and a leaked tuple).
Now no tuple exists: the model is called with the mapping as keywords and no
positional arguments at all (``PyObject_VectorcallDict``). Proved here in a
fresh interpreter (so the race is on the true first use), with 24 threads
released together from a barrier, each building a nested model, a list of
them and a union of them from mappings: every result is the right model with
the right values. The subprocess inherits ``HYPER_NATIVE_BUILD``, so under
``hyper-test --build=debug`` the race runs on the Debug build. And the shape
is gated: no module-level global in ``zig/src`` is created by "if it is null,
create it" outside the module-exec slot.

Measured peak RSS: 122 MB (run JSON peak_rss_mb).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

from hyperdjango import _hyperdjango_native as native
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import (
    BaseModel,
    Field,
    ValidationError,
    ValidationErrors,
    field_validator,
)
from hyperdjango.validation.core.batch import validate_model_batch

ROOT = Path(__file__).resolve().parent.parent
RACE_THREADS = 24


class Inner(BaseModel):
    email: str = Field(min_length=3)


class SubInner(Inner):
    """A subclass: every field Inner declares, and one more."""

    label: str = "sub"


class Other(BaseModel):
    """A model with the same field that is NOT an Inner."""

    email: str = "other"


class Native(BaseModel):
    """Every field native: the ultra-fast constructor."""

    inner: Inner
    items: list[Inner] = []


class Hybrid(BaseModel):
    """An optional nested model: the hybrid constructor."""

    inner: Inner | None = None
    items: list[Inner] = []


class PythonPath(BaseModel):
    """A field validator puts the class on the Python path."""

    inner: Inner
    items: list[Inner] = []
    name: str = ""

    @field_validator("name")
    @classmethod
    def _keep(cls, value: str) -> str:
        return value


ENGINES: tuple[type[BaseModel], ...] = (Native, Hybrid, PythonPath)


def _refusal(build) -> dict[str, list[str]] | BaseModel:
    try:
        return build()
    except ValidationErrors as exc:
        out: dict[str, list[str]] = {}
        for e in exc.errors:
            out.setdefault(e.field, []).append(e.message)
        return out
    except ValidationError as exc:
        return {exc.field: [exc.message]}


def _subclass_instances() -> None:
    print("\n── a subclass instance, every engine ──")
    check(
        "Native is on the ultra-fast native constructor",
        Native.__dhi_use_ultra_fast__,
    )
    for cls in ENGINES:
        name = cls.__name__
        sub = SubInner(email="abcd", label="kept")
        for how, build in (
            ("kw", lambda cls=cls, sub=sub: cls(inner=sub)),
            ("mv", lambda cls=cls, sub=sub: cls.model_validate({"inner": sub})),
        ):
            built = _refusal(build)
            check(
                f"{name} ({how}): a subclass instance is taken as it is",
                isinstance(built, cls) and built.inner is sub,
                built,
            )
        exact = Inner(email="wxyz")
        built = _refusal(lambda cls=cls, exact=exact: cls(inner=exact))
        check(
            f"{name}: an instance of the model itself is taken as it is",
            isinstance(built, cls) and built.inner is exact,
            built,
        )
        built = _refusal(
            lambda cls=cls, sub=sub: cls(inner=Inner(email="abcd"), items=[sub])
        )
        check(
            f"{name}: a list element that is a subclass instance is kept",
            isinstance(built, cls) and built.items[0] is sub,
            built,
        )
        batch = validate_model_batch([{"inner": sub}], cls)
        check(
            f"{name}: the batch validator accepts the subclass instance",
            batch == [None],
            batch,
        )
        got = _refusal(lambda cls=cls: cls(inner=Other()))
        expected = (
            "Expected Inner, dict, or None, got Other"
            if cls is Hybrid
            else "Expected Inner or dict, got Other"
        )
        check(
            f"{name}: an unrelated model instance is refused by name",
            got == {"inner": [expected]},
            got,
        )


def _json_loads_model_parity() -> None:
    print("\n── json_loads_model builds what the constructor builds ──")
    body = {"inner": {"email": "abcd"}, "items": [{"email": "efgh"}]}
    instance = object.__new__(Native)
    errors = native.json_loads_model(
        json.dumps(body).encode(), instance, Native.__dhi_compiled_specs__, 0
    )
    built = Native(**body)
    check(
        "a mapping read from JSON builds the same nested models",
        errors is None
        and type(instance.inner) is Inner
        and instance.inner.email == built.inner.email
        and [i.email for i in instance.items] == [i.email for i in built.items],
        errors,
    )
    instance = object.__new__(Native)
    errors = native.json_loads_model(
        json.dumps({"inner": 5}).encode(), instance, Native.__dhi_compiled_specs__, 0
    )
    check(
        "and refuses a non-mapping as the constructor does",
        errors is not None
        and [tuple(e) for e in errors]
        == [("inner", "Expected Inner or dict, got int")],
        errors,
    )


# ── First use from many threads at once ──────────────────────────────────────


class Choice(BaseModel):
    """A union of models: the union-of-models path."""

    pick: Inner | Other


def _race_child() -> int:
    """In a fresh interpreter: every thread builds its FIRST nested models at once.

    Printed as one JSON line: the count of results that were right.
    """
    barrier = threading.Barrier(RACE_THREADS)
    right = [0] * RACE_THREADS

    def build(slot: int) -> None:
        email = f"user{slot}@example.com"
        barrier.wait()
        a = Native(inner={"email": email}, items=[{"email": email}, {"email": email}])
        b = Choice(pick={"email": email})
        ok = (
            type(a.inner) is Inner
            and a.inner.email == email
            and [type(i) for i in a.items] == [Inner, Inner]
            and all(i.email == email for i in a.items)
            and type(b.pick) is Inner
            and b.pick.email == email
        )
        right[slot] = 1 if ok else 0

    threads = [
        threading.Thread(target=build, args=(slot,)) for slot in range(RACE_THREADS)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print(json.dumps({"right": sum(right)}))
    return 0


def _first_use_race() -> None:
    print("\n── first nested construction, racing ──")
    rounds = 3
    for round_no in range(rounds):
        # A fresh interpreter each round: the race is on the true first use.
        proc = subprocess.run(
            [sys.executable, __file__, "--first-use-race"],
            capture_output=True,
            text=True,
            timeout=120,
            env=os.environ.copy(),
            cwd=ROOT,
        )
        line = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
        try:
            right = json.loads(line)["right"]
        except ValueError, KeyError:
            right = -1
        check(
            f"round {round_no}: {RACE_THREADS} threads' first nested models are all right",
            proc.returncode == 0 and right == RACE_THREADS,
            f"rc={proc.returncode} out={proc.stdout[-300:]!r} err={proc.stderr[-600:]!r}",
        )


# A module-level optional global created by the first caller that finds it
# null: `if (NAME == null) { ... NAME = ... }`. Written by whichever thread
# gets there first, with no synchronisation. The module-exec slot is the one
# place that shape is safe (it runs once, before any entry point), and says so
# with a `// module-exec:` line directly above the test. The class is a Python
# object held by a global (a construction path reaches it per call); the
# server's route tables are a different discipline — built by registration and
# forced into existence by server configuration before any worker starts —
# and are not what this reads.
_GLOBAL_DECL = re.compile(
    r"^(?:pub )?var (\w+): \?\*(?:c\.|py\.)?PyObject = null;", re.MULTILINE
)


def _lazy_global_sites() -> list[str]:
    found: list[str] = []
    for path in sorted((ROOT / "zig" / "src").rglob("*.zig")):
        text = path.read_text(encoding="utf-8")
        names = set(_GLOBAL_DECL.findall(text))
        if not names:
            continue
        lines = text.splitlines()
        for i, line in enumerate(lines):
            m = re.match(r"\s*if \((\w+) == null\)", line)
            if m is None or m.group(1) not in names:
                continue
            name = m.group(1)
            window = "\n".join(lines[i + 1 : i + 6])
            if not re.search(rf"^\s*{name} = ", window, re.MULTILINE):
                continue
            if i > 0 and "// module-exec:" in lines[i - 1]:
                continue
            found.append(f"{path.relative_to(ROOT)}:{i + 1}: {name}")
    return found


def _no_lazy_globals() -> None:
    print("\n── no global is created by its first caller ──")
    sites = _lazy_global_sites()
    check(
        "no zig/src global is created lazily outside module exec",
        sites == [],
        sites,
    )


def main() -> bool:
    _subclass_instances()
    _json_loads_model_parity()
    _first_use_race()
    _no_lazy_globals()
    return finish()


if __name__ == "__main__":
    if sys.argv[1:] == ["--first-use-race"]:
        sys.exit(_race_child())
    run_main(main)
