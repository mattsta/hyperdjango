# hyper-test: unit
"""An extended write authority reaches every class on the table.

What was wrong. ``Meta.write_authority`` is a table option: a proxy and a
single-table child take their parent's value when they are built, each into
its own ``_meta``. ``extend_write_authority(model, service)`` — how an opt-in
package (the organization layer) adds itself as a writer of a core table —
replaced the declaration on the ONE class it was handed. A proxy or a
single-table child defined before the extension kept the old declaration, so
the extending service's handle on it, ``authority_objects(Child, Service)``,
was refused as "not the write authority", and the admin, REST and loaddata
derivations read a writer list that disagreed with the table's owner.
Extending through a child left the owner and its siblings unextended.

What the fix is. The extension resolves the table's owner (the furthest
concrete ancestor on the same table) and writes the extended declaration onto
it and every proxy and single-table descendant.

What this proves, with no database (the handle is a queryset object; nothing
is executed): after extending the owner, the owner, a proxy, an STI child and
an STI grandchild all name the new service, and the service's handle is
granted on each; extending through a child reaches the owner and the sibling;
a child defined after the extension is born with it; a model on another table
is untouched; and the extension stays idempotent.

Run: uv run hyper-test write_authority_extension
"""

from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.write_authority import (
    WriteAuthorityError,
    authority_objects,
    extend_write_authority,
)


class WaxOwnerService:
    """The table's declared writer."""


class WaxLateService:
    """An opt-in package's writer, added by extension."""


class WaxSecondService:
    """A second extension, made through a child."""


class WaxDoc(TimestampMixin, Model):
    class Meta:
        table = "wax_docs"
        write_authority = WaxOwnerService

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="waxdoc")
    name: str = Field(default="")


class WaxDocProxy(WaxDoc):
    class Meta:
        proxy = True


class WaxMemo(WaxDoc):
    class Meta:
        sti = True
        sti_type = "memo"


class WaxUrgentMemo(WaxMemo):
    class Meta:
        sti = True
        sti_type = "urgent"


class WaxNote(WaxDoc):
    class Meta:
        sti = True
        sti_type = "note"


class WaxOther(TimestampMixin, Model):
    class Meta:
        table = "wax_other"
        write_authority = WaxOwnerService

    id: int = Field(primary_key=True, auto=True)


def granted(model: type, service: type) -> bool:
    try:
        authority_objects(model, service)
    except WriteAuthorityError:
        return False
    return True


def main() -> bool:
    family = (WaxDoc, WaxDocProxy, WaxMemo, WaxUrgentMemo, WaxNote)
    check(
        "before the extension the late service's handle is refused on every class",
        not any(granted(cls, WaxLateService) for cls in family),
    )

    extend_write_authority(WaxDoc, WaxLateService)
    for cls in family:
        check(
            f"{cls.__name__} names the extending service",
            WaxLateService.__qualname__ in cls._meta.write_authority.label,
            cls._meta.write_authority.label,
        )
        check(
            f"the extending service's handle is granted on {cls.__name__}",
            granted(cls, WaxLateService),
        )
        check(
            f"the owner's service is still granted on {cls.__name__}",
            granted(cls, WaxOwnerService),
        )
    check(
        "a model on another table is untouched",
        not granted(WaxOther, WaxLateService),
        WaxOther._meta.write_authority.label,
    )

    extend_write_authority(WaxMemo, WaxSecondService)
    for cls in family:
        check(
            f"extending through a child reaches {cls.__name__}",
            granted(cls, WaxSecondService),
        )

    class WaxLateChild(WaxDoc):
        class Meta:
            sti = True
            sti_type = "late"

    check(
        "a child defined after the extensions is born with them",
        granted(WaxLateChild, WaxLateService)
        and granted(WaxLateChild, WaxSecondService),
    )

    before = {cls: cls._meta.write_authority for cls in family}
    extend_write_authority(WaxNote, WaxLateService)
    check(
        "extending with a service already declared changes nothing",
        all(cls._meta.write_authority is before[cls] for cls in family),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
