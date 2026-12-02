"""Native code that walks a dict or list the caller still holds survives the
caller's own Python changing it mid-walk, and never invents a value.

# hyper-test: unit

Run: uv run hyper-test native_shared_containers

What was wrong
--------------
Under free threading one C-API call on a dict or list is atomic, but a
BORROWED reference it returns is not protected once it returns, and a walk
whose length was read once does not notice the container changing. The
native JSON writer, the template engine, the model validator and the
model dump read the caller's containers that way while running Python of the
caller's (a value's ``model_dump``, ``isoformat``, ``__str__``, a key's
``__eq__``). The deterministic form of the race is that Python mutating the
very container being walked:

* a LIST that shrank under the JSON writer was read past its new end, the
  IndexError left pending and the missing item written as ``null`` — an item
  the caller never had, in place of the one it lost (and a list that grew lost
  its new items without a word); the model writer asserted on the null item;
* a dict walked by ``|xmlattr`` while a value's ``__str__`` deleted that very
  entry left the attribute name's UTF-8 slice pointing into a freed key;
* the extra-keys walk of ``model_validate(d)`` compared keys by ``__eq__`` —
  Python — between borrowed ``PyDict_Next`` steps over the CALLER's dict.

What this proves
----------------
* JSON (response writer, ``fast_json_dumps``): a list whose element's
  ``model_dump`` / ``isoformat`` / ``_value_`` shrinks or grows that list is
  refused with ``RuntimeError: list changed size during JSON serialization``,
  never written with a ``null`` in it; a dict whose value's hook deletes or
  adds entries in the dict being written still produces valid JSON.
* Model dump: a ``list`` field whose element's ``model_dump`` shrinks it is
  refused by name, as is a list a model's JSON form walks.
* Templates: ``|xmlattr`` and ``|tojson`` over a dict whose value's
  ``__str__`` deletes its own (non-interned) key render that attribute with
  its name intact.
* ``model_validate(d)`` with ``extra`` handling, given a key whose ``__eq__``
  mutates ``d`` during the extra-keys walk, answers (an instance or a
  validation error) without crashing — under the Debug build too.

Peak RSS: under 100 MB — every container holds a handful of items.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date

from hyperdjango.native import fast_json_dumps
from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import (
    BaseModel,
    Field,
    ValidationErrors,
)

ENGINE = TemplateEngine()


def _raises(
    fn: Callable[[], object], kind: type[BaseException], text: str
) -> tuple[bool, str]:
    """Whether calling ``fn`` raised ``kind`` with ``text`` in its message."""
    try:
        got = fn()
    except kind as exc:
        return text in str(exc), f"{type(exc).__name__}: {exc}"
    except BaseException as exc:  # noqa: BLE001 — the detail names it
        return False, f"{type(exc).__name__}: {exc}"
    return False, f"returned {got!r}"


# ── JSON writer: a list that changes size under the walk ─────────────────────


class ShrinksOnDump:
    """An element whose ``model_dump`` empties the list it sits in."""

    def __init__(self, home: list[object]) -> None:
        self.home = home

    def model_dump(self) -> dict[str, int]:
        self.home.clear()
        return {"dumped": 1}


class GrowsOnDump:
    """An element whose ``model_dump`` appends to the list it sits in."""

    def __init__(self, home: list[object]) -> None:
        self.home = home

    def model_dump(self) -> dict[str, int]:
        self.home.append("late")
        return {"dumped": 1}


class ShrinksOnIsoformat:
    """A date-like element whose ``isoformat`` truncates the list it sits in."""

    def __init__(self, home: list[object]) -> None:
        self.home = home

    def isoformat(self) -> str:
        del self.home[1:]
        return "2026-10-09"


class ShrinksOnValue:
    """An enum-like element whose ``_value_`` lookup truncates its list."""

    def __init__(self, home: list[object]) -> None:
        self.home = home

    @property
    def _value_(self) -> str:
        del self.home[1:]
        return "v"


def json_refuses_a_list_that_changed_size() -> None:
    for kind in (ShrinksOnDump, ShrinksOnIsoformat, ShrinksOnValue):
        home: list[object] = []
        home.extend([kind(home), 1, 2, 3])
        ok, detail = _raises(
            lambda home=home: fast_json_dumps(home),
            RuntimeError,
            "list changed size during JSON serialization",
        )
        check(
            f"a list shrunk by its element's hook is refused ({kind.__name__})",
            ok,
            detail,
        )

    grow: list[object] = []
    grow.extend([GrowsOnDump(grow), 1])
    ok, detail = _raises(
        lambda: fast_json_dumps(grow),
        RuntimeError,
        "list changed size during JSON serialization",
    )
    check("a list grown by its element's hook is refused", ok, detail)

    nested: list[object] = []
    nested.extend([ShrinksOnDump(nested), 1, 2])
    ok, detail = _raises(
        lambda: fast_json_dumps({"rows": nested}),
        RuntimeError,
        "list changed size",
    )
    check("a nested list that shrank is refused, not written with null", ok, detail)

    plain: list[object] = [1, date(2026, 10, 9), "x"]
    check(
        "an unchanged list is written as before",
        json.loads(fast_json_dumps(plain)) == [1, "2026-10-09", "x"],
    )


# ── JSON writer: a dict changed by its own value's hook ──────────────────────


class DeletesItsEntry:
    """A value whose ``model_dump`` deletes every entry of the dict holding it
    and adds new ones — the dict the writer is walking."""

    def __init__(self, home: dict[str, object]) -> None:
        self.home = home

    def model_dump(self) -> dict[str, int]:
        self.home.clear()
        for i in range(32):
            self.home["".join(["added", str(i)])] = i
        return {"dumped": 1}


def json_survives_a_dict_changed_mid_walk() -> None:
    home: dict[str, object] = {}
    home["".join(["fi", "rst"])] = DeletesItsEntry(home)
    home["".join(["sec", "ond"])] = 2
    try:
        text = fast_json_dumps(home)
    except Exception as exc:  # noqa: BLE001 — the detail names it
        check("a dict changed by its value's hook is written", False, repr(exc))
        return
    parsed = json.loads(text)
    check(
        "a dict changed by its value's hook is written as valid JSON",
        isinstance(parsed, dict) and parsed.get("first") == {"dumped": 1},
        text.decode("utf-8", "replace") if isinstance(text, bytes) else repr(text),
    )


# ── Model dump: a list field that changes under the walk ─────────────────────


class Evil(BaseModel):
    """A model the native dump cannot walk (an excluded field), so its own
    ``model_dump`` — which empties the list it sits in — is called."""

    x: int
    secret: str = Field(default="s", exclude=True)

    def model_dump(self, **kwargs: object) -> dict[str, object]:
        HOME.clear()
        return {"x": self.x}


HOME: list[object] = []


class Holder(BaseModel):
    # A bare `list`, deliberately: it is the one list annotation the validator
    # stores as the caller's own list object (`list[object]` copies it), and
    # the shared object is what this detector needs the dump to walk.
    items: list = Field(default_factory=list)


def model_dump_refuses_a_list_that_changed_size() -> None:
    HOME.clear()
    HOME.extend([Evil(x=1), Evil(x=2), Evil(x=3)])
    holder = Holder(items=HOME)
    check(
        "the holder keeps the caller's list (the walk reads the shared list)",
        holder.items is HOME,
        repr(type(holder.items)),
    )
    ok, detail = _raises(
        holder.model_dump, RuntimeError, "list changed size during model_dump"
    )
    check("model_dump refuses a list its element's dump shrank", ok, detail)


# ── Templates ─────────────────────────────────────────────────────────────────


class StrDeletesItsKey:
    """A value whose ``__str__`` deletes its own entry — the only reference to
    a key built at run time — from the dict being rendered."""

    def __init__(self, home: dict[str, object], key: str) -> None:
        self.home = home
        self.key = key

    def __str__(self) -> str:
        self.home.pop(self.key, None)
        self.key = ""
        return "v"


def templates_survive_a_dict_changed_mid_walk() -> None:
    attrs: dict[str, object] = {}
    name = "".join(["data", "-", "x"])
    attrs[name] = StrDeletesItsKey(attrs, name)
    attrs["".join(["i", "d"])] = "n"
    del name
    got = ENGINE.render_string("<p{{ d|xmlattr }}>", {"d": attrs})
    check(
        "|xmlattr writes an attribute whose value's __str__ deleted its key",
        'data-x="v"' in got,
        repr(got),
    )

    rows: list[object] = []
    rows.extend([ShrinksOnDump(rows), 1, 2])
    try:
        got = ENGINE.render_string("{{ r|tojson }}", {"r": rows})
    except RuntimeError as exc:
        check("|tojson over a list that shrank refuses or re-reads it", True, str(exc))
    else:
        check(
            "|tojson over a list that shrank writes no invented null",
            "null" not in got,
            repr(got),
        )


# ── model_validate: a key whose __eq__ mutates the caller's dict ─────────────


class Strict(BaseModel):
    model_config = {"extra": "forbid"}
    a: int = 0


class Loose(BaseModel):
    model_config = {"extra": "allow"}
    a: int = 0


class MutatingKey(str):
    """A str key whose ``__eq__`` rewrites the dict it is a key of."""

    home: dict[object, object]

    def __hash__(self) -> int:
        return str.__hash__(self)

    def __eq__(self, other: object) -> bool:
        target = self.home
        target.clear()
        for i in range(16):
            target["".join(["k", str(i)])] = i
        return str.__eq__(self, other)


def model_validate_survives_a_mutating_key() -> None:
    for model in (Strict, Loose):
        data: dict[object, object] = {"a": 1}
        key = MutatingKey("zzz")
        key.home = data
        data[key] = 2
        try:
            model.model_validate(data)
        except ValidationErrors:
            answered = True
        except Exception as exc:  # noqa: BLE001 — anything but a crash answers
            answered = isinstance(exc, (TypeError, ValueError, RuntimeError))
        else:
            answered = True
        check(
            f"model_validate answers through a mutating key ({model.__name__})",
            answered,
        )


def main() -> bool:
    json_refuses_a_list_that_changed_size()
    json_survives_a_dict_changed_mid_walk()
    model_dump_refuses_a_list_that_changed_size()
    templates_survive_a_dict_changed_mid_walk()
    model_validate_survives_a_mutating_key()
    return finish()


if __name__ == "__main__":
    run_main(main)
