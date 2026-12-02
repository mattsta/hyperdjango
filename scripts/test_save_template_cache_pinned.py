#!/usr/bin/env python3
"""``save()``'s write-SQL memo tables are pinned whole, and still write the same rows.

# hyper-test: db_isolated

Run: uv run hyper-test save_template_cache_pinned

What was wrong
--------------
Every ``save()`` resolves an SQL statement before it reaches PostgreSQL: an
INSERT keyed by the column subset the row supplies, or an UPDATE keyed by the
model's writable columns. Both memo tables live on the model's ``TableMeta``,
so both are read by all twenty-four server threads, and the metaclass pinned
the two DICTS while deliberately leaving their keys and entries ordinary.

That is the half that does not work. A lookup in a shared table
reference-counts the key the TABLE holds on its way to comparing it against the
one the caller built, and a hit reference-counts the entry it hands back;
unpacking that entry reference-counts the statement and the column tuple
inside it. Every one of those is a write to a cache line all twenty-four
threads share, and the whole lookup measured **16 % of this machine's own
control across twenty-four threads, 17 % across eight** — extra threads were
taking work away. Pinning the dict and nothing in it bought none of it back.

The fix pins each entry WHOLE as it is stored — the key tuple and its column
names, the entry pair, the statement string, and the read-back or SET-clause
column tuple and its names — under a ceiling stated per model. After it the
same lookup measures 102 % of control at twenty-four threads and 87 % at
eight: 3.5 M to 23.7 M operations per second, and unchanged on one thread.

What this proves
----------------
Three things, and each alone would be a trap:

* **The pin is real and reaches every part.** After a write, the key the table
  holds, each column name in it, the entry, the statement and the column tuple
  the entry carries all answer ``is_immortal`` — asserted on objects read back
  OUT of the table, never on a literal spelled here, because a literal in
  module text is already immortal as a code constant and would pass with the
  fix removed.
* **The ceiling is a bound, not a hope.** Driving one model past
  ``_WRITE_SQL_PIN_MAX`` distinct column shapes, the entries stored after the
  ceiling are ordinary; the counter never falls; and what those shapes compile
  to is unchanged, because being past the ceiling costs contention and never
  correctness.
* **The rows are identical.** Against a real database: a first save and a
  second save of the same shape hand back the very same entry object, an
  INSERT omits a ``db_default`` column and reads it back, an enum goes out as
  its value and comes back as its member, a custom field round-trips through
  its own translation, an ``only()``-narrowed UPDATE writes only the columns
  it loaded and caches beside the full statement, and ``bulk_create`` — which
  shares ``_prepare_insert_values`` with ``save()`` and therefore the same
  INSERT memo key — produces a row identical to the one ``save()`` produces.

Reverting the fix fails this: make ``_pin_write_template`` a no-op body (or
point ``_store_write_template`` back at a plain ``cache[key] = entry``) and
every pin check fails naming the part of the entry that is no longer pinned,
while every row and statement check stays green. That the rows do not move is
the other half of the proof: pinning is not allowed to change what is written.

Measured peak RSS: 131 MB. One interpreter, no threads, one isolated database.
"""

import asyncio
import enum
import itertools
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango.database import Database, get_db, set_db  # noqa: E402
from hyperdjango.fields import ColorField, create_field  # noqa: E402
from hyperdjango.immortal import is_immortal  # noqa: E402
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import (  # noqa: E402
    DatabaseDefault,
    Field,
    Model,
    create_table_for_model,
    insert_template,
    update_template,
    write_template_cache_stats,
)
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)

DB_URL = isolated_database_url()

WHY = (
    "every save() reads this table, so while the entry it stores is an "
    "ordinary object each of those reads is a reference count all "
    "twenty-four request threads write to the same cache line"
)


class Tier(enum.StrEnum):
    FREE = "free"
    PRO = "pro"


class SaveTplAccount(TimestampMixin, Model):
    """Enum column, a literal db_default and an expression db_default."""

    class Meta:
        table = "save_tpl_accounts"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100)
    tier: Tier = Field(default=Tier.FREE)
    credits: int = Field(db_default=100)
    joined_at: object = Field(db_default=DatabaseDefault("now()"))


class SaveTplSwatch(TimestampMixin, Model):
    """Carries a custom field, so the write path translates on its way out."""

    class Meta:
        table = "save_tpl_swatches"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(max_length=40)
    shade: str = create_field(ColorField(), default="#000000")


class SaveTplWide(TimestampMixin, Model):
    """Eight writable columns — enough distinct subsets to cross the ceiling."""

    class Meta:
        table = "save_tpl_wide"

    id: int = Field(primary_key=True, auto=True)
    c1: str = Field(max_length=10, default="")
    c2: str = Field(max_length=10, default="")
    c3: str = Field(max_length=10, default="")
    c4: str = Field(max_length=10, default="")
    c5: str = Field(max_length=10, default="")
    c6: str = Field(max_length=10, default="")
    c7: str = Field(max_length=10, default="")
    c8: str = Field(max_length=10, default="")


# ---------------------------------------------------------------------------
# The pin
# ---------------------------------------------------------------------------


def _stored_pair(cache: dict, probe: tuple[str, ...]) -> tuple[tuple[str, ...], object]:
    """The key object the table HOLDS for ``probe``, and the entry beside it.

    The caller's probe is equal to the stored key and is a different object; a
    dictionary keeps the key it was first given, so asserting on the probe
    would assert on the wrong object and would pass with the fix removed.
    """
    for key, entry in cache.items():
        if key == probe:
            return key, entry
    raise AssertionError(f"no entry for {probe!r} in a table of {len(cache)}")


def check_entry_parts_are_pinned(label: str, key: tuple[str, ...], entry) -> None:
    check(f"pinned: {label} key", is_immortal(key), WHY)
    for name in key:
        check(f"pinned: {label} key column {name!r}", is_immortal(name), WHY)
    check(f"pinned: {label} entry", is_immortal(entry), WHY)
    for member in entry:
        if member is None:
            continue
        check(
            f"pinned: {label} entry member {type(member).__name__}",
            is_immortal(member),
            WHY,
        )
        if isinstance(member, tuple):
            for name in member:
                check(f"pinned: {label} entry column {name!r}", is_immortal(name), WHY)


def check_written_templates_are_pinned() -> None:
    """The shapes a real save() produced, read back out of the tables."""
    for model in (SaveTplAccount, SaveTplSwatch):
        meta = model._meta
        name = model.__name__
        check(
            f"{name}: the INSERT memo holds what a save() compiled",
            len(meta._insert_sql_cache) >= 1,
            f"{len(meta._insert_sql_cache)} entries",
        )
        check(
            f"{name}: the UPDATE memo holds what a save() compiled",
            len(meta._update_sql_cache) >= 1,
            f"{len(meta._update_sql_cache)} entries",
        )
        for key, entry in meta._insert_sql_cache.items():
            check_entry_parts_are_pinned(f"{name} INSERT", key, entry)
        for key, entry in meta._update_sql_cache.items():
            check_entry_parts_are_pinned(f"{name} UPDATE", key, entry)


def check_a_fresh_probe_finds_the_pinned_key() -> None:
    """The key a later save() builds is equal to the pinned one, not identical.

    ``tuple()`` over a tuple hands back the argument, so the fresh key is built
    the way ``_prepare_insert_values`` builds it — over a list — which is the
    only way to get the comparison the real lookup makes. The probe copies a
    key a real save() stored: an UPDATE is keyed by the columns that changed,
    not by every writable column.
    """
    meta = SaveTplAccount._meta
    saved = next(iter(meta._update_sql_cache))
    probe = tuple(list(saved))
    stored_key, _entry = _stored_pair(meta._update_sql_cache, probe)
    check(
        "the UPDATE key the table holds is pinned",
        is_immortal(stored_key),
        WHY,
    )
    check(
        "a freshly built equal probe is a different object",
        probe is not stored_key and probe == stored_key,
        f"{probe!r}",
    )
    check(
        "and it reaches the pinned entry",
        meta._update_sql_cache[probe] is meta._update_sql_cache[stored_key],
        "an equal key found a different entry",
    )


def check_an_unstored_tuple_is_not_immortal() -> None:
    """The control: an equal tuple this test just built is ordinary.

    Without it every pin check above could be passing because a tuple of
    interned strings is immortal by construction, which it is not.
    """
    meta = SaveTplAccount._meta
    fresh = tuple(list(meta.writable_columns))
    check(
        "control: a tuple built here is ordinary until something pins it",
        not is_immortal(fresh),
        "a fresh tuple answered is_immortal; the pin checks prove nothing",
    )


# ---------------------------------------------------------------------------
# The ceiling
# ---------------------------------------------------------------------------


def check_the_ceiling_bounds_what_is_pinned() -> None:
    """Past the stated ceiling, entries are stored ordinary and still correct."""
    meta = SaveTplWide._meta
    columns = meta.writable_columns
    ceiling = write_template_cache_stats(meta).pin_ceiling

    subsets: list[tuple[str, ...]] = []
    for size in range(len(columns), 0, -1):
        subsets.extend(itertools.combinations(columns, size))
        if len(subsets) > ceiling + 8:
            break
    check(
        "the wide model offers more column shapes than the ceiling allows",
        len(subsets) > ceiling,
        f"only {len(subsets)} shapes against a ceiling of {ceiling}",
    )

    statements: list[str] = []
    for subset in subsets:
        sql, _return_cols = insert_template(meta, subset)
        statements.append(sql)

    stats = write_template_cache_stats(meta)
    check(
        "the ceiling stopped the pinning exactly where it says",
        stats.pinned == ceiling,
        f"pinned {stats.pinned} of a ceiling of {ceiling}",
    )
    check(
        "the table went on holding every shape past the ceiling",
        stats.insert_entries == len(subsets),
        f"{stats.insert_entries} entries for {len(subsets)} shapes",
    )
    check(
        "pinning is closed once the ceiling is reached",
        not stats.pinning_is_open,
        f"{stats.pinned} of {stats.pin_ceiling}",
    )

    early_key, early_entry = _stored_pair(meta._insert_sql_cache, subsets[0])
    check("under the ceiling: the key is pinned", is_immortal(early_key), WHY)
    check("under the ceiling: the entry is pinned", is_immortal(early_entry), WHY)

    late_key, late_entry = _stored_pair(meta._insert_sql_cache, subsets[-1])
    check(
        "past the ceiling: the key is stored ordinary",
        not is_immortal(late_key),
        "an entry past the stated ceiling was pinned anyway; the bound is not a bound",
    )
    check(
        "past the ceiling: the entry is stored ordinary",
        not is_immortal(late_entry),
        "an entry past the stated ceiling was pinned anyway; the bound is not a bound",
    )

    check(
        "every shape compiled a statement naming its own columns",
        all(
            all(f'"{col}"' in sql for col in subset)
            for subset, sql in zip(subsets, statements, strict=True)
        ),
        "a compiled INSERT did not name the columns it was asked for",
    )
    check(
        "a shape past the ceiling is served from the table like any other",
        insert_template(meta, subsets[-1])[0] is late_entry[0],
        "a re-lookup past the ceiling recompiled instead of hitting the memo",
    )


def check_the_counter_only_rises() -> None:
    meta = SaveTplWide._meta
    before = write_template_cache_stats(meta).pinned
    update_template(meta, meta.writable_columns)
    insert_template(meta, meta.writable_columns)
    after = write_template_cache_stats(meta).pinned
    check(
        "the pin counter never falls",
        after >= before,
        f"{before} then {after}",
    )


def check_a_concurrent_second_compile_keeps_the_pinned_entry() -> None:
    """The entry already in the table wins, so a pin is never overwritten.

    Two threads writing a model for the first time can both miss and both
    compile. If the second one's ordinary entry replaced the first one's
    pinned entry, the table would be unpinned for the life of the process and
    every statement check would still pass.
    """
    meta = SaveTplAccount._meta
    key, stored = _stored_pair(
        meta._update_sql_cache, next(iter(meta._update_sql_cache))
    )
    again = update_template(meta, tuple(list(key)))
    check(
        "a second compile of a stored shape hands back the stored entry",
        again is stored,
        "a re-compile replaced the entry the table already held",
    )
    check(
        "and that entry is still the pinned one",
        is_immortal(again),
        WHY,
    )


# ---------------------------------------------------------------------------
# The rows
# ---------------------------------------------------------------------------


async def check_rows_are_unchanged() -> None:
    db = get_db()

    insert_cache = SaveTplAccount._meta._insert_sql_cache
    first = SaveTplAccount(name="first", tier=Tier.PRO)
    await first.save()
    after_first = dict(insert_cache)
    check(
        "row: the first save compiled exactly one INSERT shape",
        len(after_first) == 1,
        f"{list(after_first)!r}",
    )
    second = SaveTplAccount(name="second", tier=Tier.FREE)
    await second.save()
    after_second = dict(insert_cache)
    check(
        "row: the second save of a shape was served the first save's entry",
        list(after_second.values()) == list(after_first.values())
        and all(
            b is a
            for a, b in zip(after_first.values(), after_second.values(), strict=True)
        ),
        "the memo handed back a different object for the same shape",
    )
    check(
        "row: the db_default columns were left out of the INSERT key",
        "credits" not in next(iter(after_first))
        and "joined_at" not in next(iter(after_first)),
        f"{next(iter(after_first))!r}",
    )

    check(
        "row: the db_default column was omitted and read back",
        first.credits == 100 and first.joined_at is not None,
        f"credits={first.credits!r} joined_at={first.joined_at!r}",
    )
    check(
        "row: TimestampMixin stamped both managed columns",
        first.created_at is not None and first.updated_at is not None,
        f"{first.created_at!r} {first.updated_at!r}",
    )

    stored = await db.query_one(
        "SELECT name, tier, credits FROM save_tpl_accounts WHERE id = $1", first.id
    )
    check(
        "row: the enum went to the wire as its value",
        stored["tier"] == "pro" and stored["name"] == "first",
        f"{stored!r}",
    )

    reread = await SaveTplAccount.objects.get(id=first.id)
    check(
        "row: the enum came back as its member",
        reread.tier is Tier.PRO,
        f"{reread.tier!r}",
    )

    first.name = "renamed"
    first.credits = 250
    await first.save()
    after_update = await db.query_one(
        "SELECT name, credits FROM save_tpl_accounts WHERE id = $1", first.id
    )
    check(
        "row: the UPDATE wrote every writable column it held",
        after_update["name"] == "renamed" and after_update["credits"] == 250,
        f"{after_update!r}",
    )


async def check_a_custom_field_round_trips() -> None:
    swatch = SaveTplSwatch(label="sky", shade="#00ff00")
    await swatch.save()
    reread = await SaveTplSwatch.objects.get(id=swatch.id)
    check(
        "row: a custom field round-tripped through its own translation",
        reread.shade == "#00ff00" and reread.label == "sky",
        f"{reread.shade!r} {reread.label!r}",
    )
    reread.shade = "#0000ff"
    await reread.save()
    again = await SaveTplSwatch.objects.get(id=swatch.id)
    check(
        "row: an UPDATE put the custom field back through the same translation",
        again.shade == "#0000ff",
        f"{again.shade!r}",
    )


async def check_a_narrowed_update_caches_beside_the_full_one() -> None:
    """``only()`` writes a narrower SET clause under its own memo key."""
    full = SaveTplAccount(name="narrow", tier=Tier.FREE)
    await full.save()

    meta = SaveTplAccount._meta
    keys_before = len(meta._update_sql_cache)
    partial = await SaveTplAccount.objects.only("id", "name").get(id=full.id)
    partial.name = "narrowed"
    await partial.save()

    check(
        "row: the narrowed UPDATE took a memo key of its own",
        len(meta._update_sql_cache) == keys_before + 1,
        f"{keys_before} then {len(meta._update_sql_cache)} keys",
    )
    for key, entry in meta._update_sql_cache.items():
        check_entry_parts_are_pinned("SaveTplAccount narrowed UPDATE", key, entry)

    db = get_db()
    row = await db.query_one(
        "SELECT name, tier, credits FROM save_tpl_accounts WHERE id = $1", full.id
    )
    check(
        "row: the narrowed UPDATE wrote its column and left the rest alone",
        row["name"] == "narrowed" and row["tier"] == "free" and row["credits"] == 100,
        f"{row!r}",
    )


async def check_bulk_create_matches_save() -> None:
    """``bulk_create`` shares the INSERT column tuple, so it shares the memo."""
    saved = SaveTplAccount(name="by-save", tier=Tier.PRO)
    await saved.save()
    bulked = SaveTplAccount(name="by-bulk", tier=Tier.PRO)
    await SaveTplAccount.objects.bulk_create([bulked])

    db = get_db()
    rows = await db.query(
        "SELECT name, tier, credits, joined_at IS NOT NULL AS stamped, "
        "created_at IS NOT NULL AS made "
        "FROM save_tpl_accounts WHERE name = ANY($1) ORDER BY name",
        ["by-bulk", "by-save"],
    )
    check(
        "row: bulk_create and save produced the same column values",
        len(rows) == 2
        and rows[0]["tier"] == rows[1]["tier"] == "pro"
        and rows[0]["credits"] == rows[1]["credits"] == 100
        and rows[0]["stamped"]
        and rows[1]["stamped"]
        and rows[0]["made"]
        and rows[1]["made"],
        f"{rows!r}",
    )
    check(
        "row: bulk_create marked its instance persisted",
        bulked.id is not None,
        f"{bulked.id!r}",
    )


async def run() -> bool:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(SaveTplAccount, db=db, drop=True)
        await create_table_for_model(SaveTplSwatch, db=db, drop=True)

        print("=" * 70)
        print("save()'s write-SQL memo tables are pinned whole; the rows hold")
        print("=" * 70)

        await check_rows_are_unchanged()
        await check_a_custom_field_round_trips()
        await check_a_narrowed_update_caches_beside_the_full_one()
        await check_bulk_create_matches_save()

        check_written_templates_are_pinned()
        check_a_fresh_probe_finds_the_pinned_key()
        check_an_unstored_tuple_is_not_immortal()
        check_a_concurrent_second_compile_keeps_the_pinned_entry()
        check_the_ceiling_bounds_what_is_pinned()
        check_the_counter_only_rises()
        return finish()
    finally:
        for table in ("save_tpl_accounts", "save_tpl_swatches"):
            await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        await db.disconnect()


def main() -> bool:
    return asyncio.run(run())


if __name__ == "__main__":
    run_main(main)
