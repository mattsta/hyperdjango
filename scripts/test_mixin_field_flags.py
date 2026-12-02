"""A flag on a mixin's field declaration belongs to every model that inherits it.

An abstract model contributes its FIELDS to a concrete subclass. The per-field
flags attached to those declarations have to come with them, or a mixin cannot
state anything about its own columns — and the two flags that matter most are
exactly the ones a mixin is the right place for.

``Field(exclude=True)`` is the model author's hard "never serialize" marker.
``to_dict()`` honours it, every generic class-based view serializes through
``to_dict()``, and every ``ModelSerializer`` reads the same precomputed set. The
platform's own signing mixins use it to keep two credentials in the process: the
raw session reference a cookie is signed FROM — anyone holding it can be
re-signed into a valid session — and the hash an API key is verified against.

Both were being emitted. The precomputed sets looked each declaration up in the
class's own ``__dict__``, which holds only what that class declared itself, so
every flag carried by a mixin was dropped on the way down. Marking the field on
the mixin had no effect, which is why neither mixin had the marker: adding it
would have changed nothing.

Run: uv run hyper-test mixin_field_flags
"""

# hyper-test: unit

from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, VectorField
from hyperdjango.signing import SignedAPIKeyMixin, SignedSessionMixin, SigningKey
from hyperdjango.testkit import check, finish, run_main


class ProbeSession(SignedSessionMixin, TimestampMixin):
    """A session model declaring nothing but its table and its secrets."""

    class Meta:
        table = "probe_mixin_flag_sessions"

    class TokenConfig:
        keys = [SigningKey(secret="mixin-field-flag-secret-0123456789", version=1)]

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(default=0)


class ProbeAPIKey(SignedAPIKeyMixin, TimestampMixin):
    """Likewise for keys — everything asserted comes from the mixin."""

    class Meta:
        table = "probe_mixin_flag_keys"

    class TokenConfig:
        keys = [SigningKey(secret="mixin-field-flag-secret-0123456789", version=1)]
        key_display_prefix = "sk_probe_"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(default="")


class _SecretMixin(Model):
    """A bare mixin, to test the mechanism rather than a particular model."""

    class Meta:
        abstract = True

    secret: str = Field(default="", exclude=True)
    public: str = Field(default="")
    embedding: list[float] | None = VectorField(dimensions=3)


class Inheritor(_SecretMixin, TimestampMixin):
    class Meta:
        table = "probe_mixin_flag_inheritor"

    id: int = Field(primary_key=True, auto=True)


class Overrider(_SecretMixin, TimestampMixin):
    """Re-declares the field WITHOUT the marker — the subclass must win."""

    class Meta:
        table = "probe_mixin_flag_overrider"

    id: int = Field(primary_key=True, auto=True)
    secret: str = Field(default="")


def test_a_mixin_can_mark_its_own_field_excluded() -> None:
    """The mechanism: the flag survives the trip to the concrete subclass."""
    check(
        "an inherited Field(exclude=True) reaches the subclass",
        "secret" in Inheritor._meta.excluded_fields,
        f"excluded={sorted(Inheritor._meta.excluded_fields)} — a mixin cannot "
        "state anything about its own columns",
    )
    check(
        "an unmarked inherited field is not excluded",
        "public" not in Inheritor._meta.excluded_fields,
    )
    row = Inheritor(id=1, secret="s3cret", public="fine")
    emitted = row.to_dict()
    check(
        "to_dict() omits the marked field",
        "secret" not in emitted,
        str(sorted(emitted)),
    )
    check("and keeps the unmarked one", emitted.get("public") == "fine")


def test_a_subclass_can_override_the_marker() -> None:
    """Resolution follows attribute lookup, so the nearest declaration wins."""
    check(
        "re-declaring the field without the marker un-excludes it",
        "secret" not in Overrider._meta.excluded_fields,
        f"excluded={sorted(Overrider._meta.excluded_fields)}",
    )


def test_vector_columns_are_inherited_too() -> None:
    """The same lookup feeds the write path's pgvector conversion."""
    check(
        "a VectorField declared on a mixin reaches vector_columns",
        "embedding" in Inheritor._meta.vector_columns,
        f"vector_columns={sorted(Inheritor._meta.vector_columns)} — the write "
        "path would send a Python list where pgvector expects bracket format",
    )


def test_the_session_reference_never_serializes() -> None:
    """The credential a cookie is signed from stays in the process."""
    check(
        "SignedSessionMixin.token is excluded",
        "token" in ProbeSession._meta.excluded_fields,
        f"excluded={sorted(ProbeSession._meta.excluded_fields)}",
    )
    row = ProbeSession(id=1, user_id=7, token="9f3c1d7ae4b28c05f1d6ab93e77c4410")
    emitted = row.to_dict()
    check(
        "to_dict() does not hand out the session reference",
        "token" not in emitted,
        f"emitted={sorted(emitted)} — anyone holding this value can be "
        "re-signed into a valid cookie by the same engine",
    )


def test_the_key_hash_never_serializes() -> None:
    """What a presented key is verified against stays in the process."""
    check(
        "SignedAPIKeyMixin.key_hash is excluded",
        "key_hash" in ProbeAPIKey._meta.excluded_fields,
        f"excluded={sorted(ProbeAPIKey._meta.excluded_fields)}",
    )
    row = ProbeAPIKey(id=1, key_hash="2b4c9d1e8f07a6b5", key_prefix="sk_probe_ab")
    emitted = row.to_dict()
    check("to_dict() does not hand out the key hash", "key_hash" not in emitted)
    check(
        "but the display prefix, which exists to be shown, survives",
        emitted.get("key_prefix") == "sk_probe_ab",
        "over-excluding would break every key-listing page",
    )


def main() -> bool:
    print("\n── the mechanism ──")
    test_a_mixin_can_mark_its_own_field_excluded()
    test_a_subclass_can_override_the_marker()
    test_vector_columns_are_inherited_too()
    print("\n── the two credentials it was hiding ──")
    test_the_session_reference_never_serializes()
    test_the_key_hash_never_serializes()
    return finish()


if __name__ == "__main__":
    run_main(main)
