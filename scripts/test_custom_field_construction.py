"""A custom field refuses a value where every other field refuses one.

A ``CustomField`` writes down what it accepts once, in ``validate``, and that one
declaration reached the table as a column type and reached nothing else.
``create_field`` stored the field on the ``FieldInfo``; the model metaclass read
``custom_field`` only to pick the column's SQL type. ``convert_to_db`` — the one
function that calls ``validate`` — is an integration helper that no production
code path calls at all, so on the ORM path the rule a custom field states was
never evaluated.

What that produced is two kinds of decimal column that disagree about WHEN they
refuse. ``Field(max_digits=38, decimal_places=18)`` refuses at construction, by
name. ``create_field(MoneyField(max_digits=38, decimal_places=18))`` constructed
anything at all and was refused — if at all — by PostgreSQL on INSERT, as a
driver error raised from three layers down, naming a column rather than the rule
that was broken. For the rules no column type can express — a hex colour, an
E.164 number, an allowed URL scheme, a UUID version, a member of a choice set —
nothing refused at any point: the value was simply stored.

The custom field's own ``validate`` is now the field's construction check, so the
two halves of a custom field cannot say different things, and the refusal carries
the field's own message. ``validate`` returns the CLEANED value and that value is
what the instance keeps, so the attribute an instance holds is the one the row
would hold.

Every check below either constructs a value that passes the engine's type check
and breaks the custom field's own rule — so nothing but this fix can refuse it —
or asserts the cleaned form the field promises. The live half then writes a valid
row through the ordinary ORM path and reads back what each column holds, because
a value that is stored wrongly raises nothing. With the projection reverted every
refusal check fails (the value constructs), every normalization check fails (the
raw value survives), and the two-doors check fails on the ``create_field`` half
while the plain-``Field`` half keeps passing — which is the disagreement itself.

# hyper-test: db_isolated
"""

import asyncio
import sys
import uuid
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from hyperdjango.database import get_db
from hyperdjango.fields import (
    ChoiceField,
    CIDRField,
    ColorField,
    CustomField,
    DurationField,
    EmailField,
    IPAddressField,
    JSONField,
    MoneyField,
    PercentField,
    PhoneField,
    SlugField,
    URLField,
    UUIDField,
    create_field,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core.validator import ValidationErrors

_TABLE = "probe_custom_field_construction"

# A v1 UUID: well-formed, and not the version the field declares.
_V1 = uuid.UUID("2c1b2f0a-0000-11ef-9d1a-0242ac120002")
_V4 = uuid.UUID("7b0f1c2e-9c5f-4f7a-bb6e-9d1f2a3b4c5d")


class Catalogue(TimestampMixin, Model):
    """One column per constrained built-in, declared the documented way.

    Nothing here states a constraint twice: each column's rule is whatever its
    custom field says it is, which is the point — everything this test asserts
    can only have come from the field declaration.
    """

    class Meta:
        table = _TABLE

    id: int = Field(primary_key=True, auto=True)
    price: Decimal = create_field(
        MoneyField(max_digits=10, decimal_places=2), default=Decimal(0)
    )
    share: Decimal = create_field(PercentField(), default=Decimal(0))
    colour: str = create_field(ColorField(), default="#000000")
    contact: str = create_field(EmailField(), default="ops@example.com")
    homepage: str = create_field(URLField(), default="https://example.com")
    slug: str = create_field(SlugField(max_length=20), default="probe")
    phone: str = create_field(PhoneField(), default="+14155551234")
    host: str = create_field(IPAddressField(protocol="ipv4"), default="10.0.0.1")
    network: str = create_field(CIDRField(), default="10.0.0.0/8")
    external_id: uuid.UUID = create_field(UUIDField(version=4), default=_V4)
    plan: str = create_field(
        ChoiceField(choices=frozenset({"free", "pro"})), default="free"
    )
    retention: timedelta = create_field(DurationField(), default=timedelta(days=1))
    payload: dict[str, int] = create_field(JSONField(), default_factory=dict)


class Plain(TimestampMixin, Model):
    """The other door onto the same decimal constraint."""

    class Meta:
        table = "probe_custom_field_plain"

    id: int = Field(primary_key=True, auto=True)
    price: Decimal = Field(default=Decimal(0), max_digits=10, decimal_places=2)


def _refused(label: str, column: str, value: object, wording: str) -> None:
    """Assert the model refuses ``value`` at CONSTRUCTION, in the field's words."""
    try:
        Catalogue(**{column: value})
    except ValidationErrors as exc:
        text = str(exc)
        check(
            label,
            column in text and wording in text,
            f"refused, but not in the field's own words: {text!r}",
        )
        return
    check(label, False, f"{column}={value!r} constructed — nothing refused it")


def _accepted(label: str, column: str, value: object, cleaned: object) -> None:
    """Assert a valid value constructs, in the cleaned form the field promises."""
    row = Catalogue(**{column: value})
    got = getattr(row, column)  # dynamic-attr: the column under test is the parameter
    check(label, got == cleaned, f"got {got!r}, the field promises {cleaned!r}")


# ── Every constrained built-in refuses at construction ────────────────────


def test_money() -> None:
    _refused(
        "money.more decimal places than the column's scale",
        "price",
        Decimal("1.234"),
        "decimal places",
    )
    _refused(
        "money.wider than the column's integer digits",
        "price",
        Decimal(99999999999),
        "exceeds maximum",
    )
    _refused(
        "money.negative where the field forbids it",
        "price",
        Decimal(-1),
        "non-negative",
    )
    _accepted(
        "money.a storable amount survives", "price", Decimal("19.99"), Decimal("19.99")
    )


def test_percent() -> None:
    _refused("percent.above one hundred", "share", Decimal(150), "between 0 and 100")
    _refused("percent.below zero", "share", Decimal(-1), "between 0 and 100")
    _accepted("percent.in range survives", "share", Decimal("12.50"), Decimal("12.50"))


def test_colour() -> None:
    _refused("colour.not a hex triplet", "colour", "nope", "Invalid color format")
    _refused("colour.three-digit shorthand", "colour", "#fff", "Invalid color format")
    _accepted(
        "colour.is lower-cased, as the row would hold it",
        "colour",
        "#FF5733",
        "#ff5733",
    )


def test_email() -> None:
    _refused("email.no at sign", "contact", "not-an-email", "Invalid email address")
    _refused(
        "email.carries a control character",
        "contact",
        "ops@example.com\n",
        "control character",
    )
    _accepted("email.surrounding space is stripped", "contact", "  a@b.co  ", "a@b.co")


def test_url() -> None:
    _refused(
        "url.scheme the field does not allow", "homepage", "ftp://x/y", "not allowed"
    )
    _refused("url.no scheme at all", "homepage", "example.com/x", "missing scheme")
    _refused("url.no host", "homepage", "https:///path", "missing host")
    _accepted(
        "url.an allowed one survives",
        "homepage",
        "https://example.com/a",
        "https://example.com/a",
    )


def test_slug() -> None:
    _refused("slug.spaces and capitals", "slug", "Not A Slug", "Invalid slug")
    _refused(
        "slug.a dot is not slug punctuation", "slug", "zig-0.15-notes", "Invalid slug"
    )
    _refused("slug.longer than the column", "slug", "a" * 21, "exceeds maximum length")
    _accepted("slug.a real slug survives", "slug", "a-real-slug", "a-real-slug")


def test_phone() -> None:
    _refused("phone.not E.164", "phone", "555-1234", "Expected E.164")
    _accepted(
        "phone.separators are removed, as the row would hold it",
        "phone",
        "+1 (415) 555-1234",
        "+14155551234",
    )


def test_ip_and_cidr() -> None:
    _refused("ip.not an address", "host", "999.1.1.1", "Invalid IP address")
    _refused(
        "ip.wrong family for the declared protocol", "host", "::1", "Expected IPv4"
    )
    _accepted("ip.a v4 address survives", "host", "192.168.1.1", "192.168.1.1")
    _refused("cidr.not a network", "network", "not/a/network", "Invalid CIDR network")
    # An address with host bits set is not a network; masking them would store
    # a different value, so it is refused.
    _refused(
        "cidr.host bits set are refused, not masked",
        "network",
        "10.1.2.3/24",
        "Invalid CIDR network",
    )
    _accepted("cidr.a network survives", "network", "10.1.2.0/24", "10.1.2.0/24")


def test_uuid_version() -> None:
    _refused("uuid.wrong version", "external_id", _V1, "Expected UUID version 4")
    _accepted("uuid.the declared version survives", "external_id", _V4, _V4)


def test_choice() -> None:
    _refused("choice.not a member", "plan", "enterprise", "Invalid choice")
    _accepted("choice.a member survives", "plan", "pro", "pro")


def test_duration() -> None:
    _refused("duration.unparseable", "retention", "next tuesday", "Invalid duration")
    _accepted(
        "duration.a number of seconds becomes a timedelta",
        "retention",
        90,
        timedelta(seconds=90),
    )


def test_a_user_defined_field_gets_the_same_treatment() -> None:
    """The mechanism is the base class, not a list of the shipped fields."""

    class Temperature(CustomField):
        def db_type(self) -> str:
            return "numeric(5,2)"

        def validate(self, value: object) -> object:
            celsius = float(value)  # type: ignore[arg-type]
            if celsius < -273.15:
                raise ValueError(f"Temperature {celsius} is below absolute zero")
            return celsius

    class Reading(TimestampMixin, Model):
        class Meta:
            table = "probe_custom_field_reading"

        id: int = Field(primary_key=True, auto=True)
        celsius: float = create_field(Temperature(), default=0.0)

    try:
        Reading(celsius=-300.0)
        check(
            "user.a user's own field refuses at construction too", False, "constructed"
        )
    except ValidationErrors as exc:
        check(
            "user.a user's own field refuses at construction too",
            "below absolute zero" in str(exc),
            str(exc),
        )
    check("user.and accepts what it allows", Reading(celsius=21.5).celsius == 21.5)


def test_the_two_doors_now_agree() -> None:
    """The disagreement the fix is about, stated directly.

    Both columns are NUMERIC(10, 2). Before the projection the plain ``Field``
    refused a three-place amount at construction and the ``create_field`` one
    did not — same declared constraint, two different moments.
    """
    plain_refused = False
    try:
        Plain(price=Decimal("1.234"))
    except ValidationErrors:
        plain_refused = True
    check(
        "doors.a plain Field(decimal_places=) refuses at construction",
        plain_refused,
        "the control half of the comparison",
    )

    custom_refused = False
    try:
        Catalogue(price=Decimal("1.234"))
    except ValidationErrors:
        custom_refused = True
    check(
        "doors.and so does create_field(MoneyField(decimal_places=))",
        custom_refused,
        "two kinds of decimal column, refusing at different moments",
    )


# ── A valid row still reaches the table, through the ordinary path ────────


async def _run_db() -> None:
    db = get_db()
    await create_table_for_model(Catalogue, db=db, drop=True)

    row = Catalogue(
        price=Decimal("19.99"),
        share=Decimal("12.50"),
        colour="#FF5733",
        contact="  Ops@Example.com  ",
        homepage="https://example.com/docs",
        slug="a-real-slug",
        phone="+1 (415) 555-1234",
        host="192.168.1.1",
        network="10.1.2.0/24",
        external_id=_V4,
        plan="pro",
        retention=timedelta(hours=36),
        payload={"seats": 3},
    )
    await row.save()

    stored = await db.query_one(
        f"SELECT price, share, colour, contact, homepage, slug, phone, "
        f"host(host) AS host, network::text AS network, external_id, plan, "
        f"retention, payload FROM {_TABLE} WHERE id = $1",
        row.id,
    )
    check("db.the row was written", stored is not None, "no row")
    if stored is None:
        return

    check("db.money", stored["price"] == Decimal("19.99"), repr(stored["price"]))
    check("db.percent", stored["share"] == Decimal("12.50"), repr(stored["share"]))
    check(
        "db.the colour column holds the cleaned value, not the typed one",
        stored["colour"] == "#ff5733",
        repr(stored["colour"]),
    )
    check(
        "db.email is stripped",
        stored["contact"].strip() == stored["contact"],
        repr(stored["contact"]),
    )
    check(
        "db.url",
        stored["homepage"] == "https://example.com/docs",
        repr(stored["homepage"]),
    )
    check("db.slug", stored["slug"] == "a-real-slug", repr(stored["slug"]))
    check(
        "db.the phone column holds the separator-free form",
        stored["phone"] == "+14155551234",
        repr(stored["phone"]),
    )
    check("db.ip", stored["host"] == "192.168.1.1", repr(stored["host"]))
    check(
        "db.the cidr column holds the network form",
        stored["network"] == "10.1.2.0/24",
        repr(stored["network"]),
    )
    check(
        "db.uuid", str(stored["external_id"]) == str(_V4), repr(stored["external_id"])
    )
    check("db.choice", stored["plan"] == "pro", repr(stored["plan"]))
    check(
        "db.duration",
        stored["retention"] == timedelta(hours=36),
        repr(stored["retention"]),
    )
    check("db.jsonb", stored["payload"] == {"seats": 3}, repr(stored["payload"]))

    await db.execute(f"DROP TABLE IF EXISTS {_TABLE} CASCADE")


def main() -> bool:
    print("\n── every constrained built-in refuses at construction ──")
    test_money()
    test_percent()
    test_colour()
    test_email()
    test_url()
    test_slug()
    test_phone()
    test_ip_and_cidr()
    test_uuid_version()
    test_choice()
    test_duration()
    print("\n── the mechanism, not a list of shipped fields ──")
    test_a_user_defined_field_gets_the_same_treatment()
    print("\n── the disagreement itself ──")
    test_the_two_doors_now_agree()
    print("\n── a valid row still reaches the table ──")
    asyncio.run(_run_db())
    return finish()


if __name__ == "__main__":
    run_main(main)
