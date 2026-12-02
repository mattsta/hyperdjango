"""A timestamped save touches nothing every saving thread shares, and stamps the same.

# hyper-test: unit

Run: uv run hyper-test timestamp_save_scales

What was wrong
--------------
Every model in the platform lists ``TimestampMixin`` and every write runs its
``save``, which read at a third of this machine's no-shared-state control while
the identical hop through ``PublicIDMixin.save`` read above it. Three shared
objects were on the path, each an ordinary object every saving thread took a
reference count on:

* **the compiled hook's qualified name.** The mixin's ``save`` is compiled once
  per model class (``hyperdjango/mrobind.py``) and given the qualified name
  ``"<Model>.save"``, built at run time — so, unlike a name a class body
  declares, it was an ordinary string. Calling an ``async def`` builds a
  coroutine, and a coroutine takes a reference on its function's qualified name
  and drops it when it finishes. By far the largest of the three: the compiled
  hook read at 58 % of control where the identical body defined in a module
  read 142-161 %, and pinning that one string moved the hook to 106-112 %. The
  per-class guard ``dispatch`` of the class-based-view auth mixins
  (``hyperdjango/views.py``) was built the same way and ran once per guarded
  request.
* **the native UTC clock**, an extension function bound straight off the
  extension and never pinned — an extension function is not
  deferred-reference-counted the way a Python one is.
* **two builtins**: ``isinstance`` (asked from the second save on whether a
  datetime is a ``FieldInfo``) and ``setattr`` (the route ``owned_store`` hands
  back for every model that is not frozen). Builtin function objects are
  ordinary on this interpreter.

What the scaling ledger blamed — datetime's MRO tuple, walked by the False
``isinstance`` — is not on the list: the ``datetime``, ``date`` and ``time``
MROs are immortal before any platform code runs (the first check below holds
that, so the reasoning is not rediscovered).

What this proves
----------------
The OBJECTS: the compiled ``save`` of a timestamped model and the compiled
guard ``dispatch`` of a ``LoginRequiredMixin`` view carry immortal qualified
names that still read ``"<Class>.save"`` / ``"<Class>.dispatch"``; the native
clock is immortal; ``FieldInfo`` refuses a subclass, which is what makes the
exact ``type(value) is FieldInfo`` test in the stamp equivalent to the
``isinstance`` it replaced.

The ANSWERS, which pinning and the new branch must not move: a new row gets two
equal timestamps; a second stamp keeps ``created_at`` and moves
``updated_at``; a row whose ``created_at`` is the unset declaration (the class
``FieldInfo``, reached when nothing was stored) is stamped; a model that
validates on assignment is stamped and still refuses a bad value; a frozen
model — which refuses a caller's assignment — is still stamped, through the
framework's own route.

Measured peak RSS: the file finishes in about a third of a second, before the
runner's sampler takes a sample (``peak_rss_mb`` 0.0 in the run JSON). One
interpreter, no threads, a handful of model classes and instances.
"""

import asyncio
import datetime
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango._hyperdjango_native import _time_utc_datetime  # noqa: E402

from hyperdjango.immortal import is_immortal  # noqa: E402
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field, Model  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.validation.core.config import ConfigDict  # noqa: E402
from hyperdjango.validation.core.fields import FieldInfo  # noqa: E402
from hyperdjango.validation.core.validator import ValidationError  # noqa: E402
from hyperdjango.views import LoginRequiredMixin, View  # noqa: E402

#: A timestamp no clock read will produce, so "kept" is distinguishable from
#: "re-stamped with the same instant".
_EARLIER = datetime.datetime(2001, 2, 3, 4, 5, 6, tzinfo=datetime.UTC)


class _StubbedBase(Model):
    """A base whose ``save`` writes nothing, so a save is the stamp and the hop."""

    class Meta:
        abstract = True

    async def save(self, db=None, *, update_fields=None, _using=None):
        return self


class StampedRow(TimestampMixin, _StubbedBase):
    class Meta:
        table = "timestamp_save_scales_rows"

    id: int = Field(primary_key=True)
    title: str = Field(default="", max_length=40)


class CheckedRow(TimestampMixin, Model):
    """Validates on assignment: the plain store must still enter the override."""

    model_config = ConfigDict(validate_assignment=True)

    class Meta:
        table = "timestamp_save_scales_checked"

    id: int = Field(primary_key=True)
    count: int = Field(default=0)


class FrozenRow(TimestampMixin, Model):
    """Refuses a caller's assignment; the mixin's two columns are still written."""

    model_config = ConfigDict(frozen=True)

    class Meta:
        table = "timestamp_save_scales_frozen"

    id: int = Field(primary_key=True)


class GuardedView(LoginRequiredMixin, View):
    async def get(self, request):
        return None


def _drive(coro) -> object:
    """Run a coroutine that never suspends to its value."""
    return asyncio.run(coro)


def check_datetime_mros_were_never_the_cause() -> None:
    for cls in (datetime.datetime, datetime.date, datetime.time):
        check(
            f"{cls.__name__}.__mro__ is immortal before anything pins it",
            is_immortal(cls.__mro__),
            "a False isinstance on this type walks an ordinary tuple — the "
            "ledger's hypothesis would hold after all",
        )


def check_compiled_hook_name_is_pinned() -> None:
    save = StampedRow.__dict__.get("save")
    check(
        "the timestamped model carries its own compiled save",
        save is not None and save is not TimestampMixin.__dict__["save"],
        f"StampedRow.__dict__['save'] = {save!r}",
    )
    check(
        "the compiled save keeps its qualified name",
        StampedRow.save.__qualname__ == "StampedRow.save",
        repr(StampedRow.save.__qualname__),
    )
    check(
        "the compiled save's qualified name is immortal",
        is_immortal(StampedRow.save.__qualname__),
        "every save builds a coroutine that takes a reference on this string; "
        "while it is ordinary, every saving thread writes the same count",
    )


def check_guard_dispatch_name_is_pinned() -> None:
    # What a registration of the view hands every request to: the guard
    # compiled for this class, recorded on it by the mixin's class hook.
    dispatch = GuardedView._login_required_compiled_dispatch
    check(
        "the guarded view carries its own compiled dispatch",
        dispatch is not None,
        "LoginRequiredMixin compiled no dispatch for the view",
    )
    if dispatch is None:
        return
    check(
        "the compiled dispatch keeps its qualified name",
        dispatch.__qualname__ == "GuardedView.dispatch",
        repr(dispatch.__qualname__),
    )
    check(
        "the compiled dispatch's qualified name is immortal",
        is_immortal(dispatch.__qualname__),
        "every guarded request builds a coroutine that takes a reference on it",
    )


def check_clock_is_pinned() -> None:
    check(
        "the native UTC clock is immortal",
        is_immortal(_time_utc_datetime),
        "every save loads it; an ordinary extension function is a shared count",
    )


def check_fieldinfo_refuses_subclasses() -> None:
    refused = False
    try:

        class _Sub(FieldInfo):  # noqa: F841 — the class statement is the probe
            pass

    except TypeError as exc:
        refused = "cannot be subclassed" in str(exc)
    check(
        "FieldInfo refuses a subclass, naming why",
        refused,
        "a FieldInfo subclass would be an unset declaration the exact-type "
        "test in TimestampMixin does not recognise",
    )
    check(
        "Field() still builds an exact FieldInfo",
        type(Field(default=None)) is FieldInfo,
        repr(type(Field(default=None))),
    )


def check_new_row_gets_equal_stamps() -> None:
    row = StampedRow(id=1)
    returned = _drive(row.save())
    check("save hands on to the base and returns its answer", returned is row)
    check(
        "a first save sets created_at",
        type(row.created_at) is datetime.datetime,
        repr(row.created_at),
    )
    check(
        "a first save sets both columns to the same instant",
        row.created_at == row.updated_at,
        f"{row.created_at!r} vs {row.updated_at!r}",
    )
    check(
        "the stamp is UTC",
        row.updated_at.tzinfo is datetime.UTC,
        repr(row.updated_at.tzinfo),
    )


def check_second_save_keeps_created_moves_updated() -> None:
    row = StampedRow(id=2)
    row.created_at = _EARLIER
    row.updated_at = _EARLIER
    _drive(row.save())
    check(
        "a later save keeps created_at",
        row.created_at == _EARLIER,
        repr(row.created_at),
    )
    check(
        "a later save moves updated_at",
        row.updated_at > _EARLIER,
        repr(row.updated_at),
    )


def check_unset_declaration_is_stamped() -> None:
    # Every constructor stores the declared default (None) for a column the
    # caller omitted — no instance holds its class's FieldInfo — so "never
    # stamped" is None, and that is what the stamp replaces.
    row = StampedRow(id=3)
    check(
        "a constructed row that omitted created_at holds None, not the declaration",
        row.created_at is None and type(row.created_at) is not FieldInfo,
        repr(row.created_at),
    )
    row._stamp_managed_columns()
    check(
        "the unset column is replaced by a timestamp",
        type(row.created_at) is datetime.datetime,
        repr(row.created_at),
    )
    check(
        "and the two columns agree",
        row.created_at == row.updated_at,
        f"{row.created_at!r} vs {row.updated_at!r}",
    )


def check_validated_model_is_stamped_and_still_validates() -> None:
    row = CheckedRow(id=3)
    row._stamp_managed_columns()
    check(
        "a validate-on-assignment model is stamped",
        type(row.updated_at) is datetime.datetime and row.created_at == row.updated_at,
        f"{row.created_at!r} / {row.updated_at!r}",
    )
    refused = False
    try:
        row.count = "not a number"
    except ValidationError:
        refused = True
    check(
        "and still refuses a bad value on assignment",
        refused and row.count == 0,
        f"count={row.count!r}",
    )


def check_frozen_model_is_stamped() -> None:
    row = FrozenRow(id=4)
    row._stamp_managed_columns()
    check(
        "a frozen model is stamped through the framework's own route",
        type(row.created_at) is datetime.datetime and row.created_at == row.updated_at,
        f"{row.created_at!r} / {row.updated_at!r}",
    )
    refused = False
    try:
        row.id = 5
    except TypeError, AttributeError, ValidationError:
        refused = True
    check("and still refuses a caller's assignment", refused and row.id == 4)


def main() -> bool:
    print("=" * 70)
    print("TimestampMixin.save: nothing shared on the path; stamps unchanged")
    print("=" * 70)
    check_datetime_mros_were_never_the_cause()
    check_compiled_hook_name_is_pinned()
    check_guard_dispatch_name_is_pinned()
    check_clock_is_pinned()
    check_fieldinfo_refuses_subclasses()
    check_new_row_gets_equal_stamps()
    check_second_save_keeps_created_moves_updated()
    check_unset_declaration_is_stamped()
    check_validated_model_is_stamped_and_still_validates()
    check_frozen_model_is_stamped()
    return finish()


if __name__ == "__main__":
    run_main(main)
