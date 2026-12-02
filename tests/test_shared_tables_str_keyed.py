"""Validation gate: the tables a request reads are keyed by a pinned string.

A process-wide dictionary that a request path reads by name is the platform's
most common shared-state shape — the compiled-SQL cache, the settings tables,
the route map, the status-string table a metric label comes out of. On the
free-threaded interpreter this platform targets, whether such a read scales
with threads is decided by two properties of the table, and neither of them is
visible at the call site.

The first is the one this file is named for. CPython reads a dictionary whose
keys are ALL strings through a specialised lookup; a table holding a key of any
other type falls back to the general path, which calls rich comparison. The
second is the one that turned out to matter more:

**the key a table STORES must be immortal.** A lookup that does not land on the
identity fast path reference-counts the stored key on the way to comparing it
against the one it was handed, and on this interpreter that count is a write to
a cache line every thread shares.
``scripts/bench_per_thread_primitives_scaling.py`` measures one shared table
under four key types, with and without that pin, against a machine control of
6.00x at eight threads and 8.22x at twenty-four:

    shared_dict_str_key             0.60x / 0.46x      keys not pinned
    shared_dict_str_key_pinned      5.42x / 5.65x      keys pinned
    shared_dict_tuple_key           0.68x / 0.60x
    shared_dict_tuple_key_pinned    5.89x / 6.19x
    shared_dict_int_key_small       5.19x / 5.94x      CPython pins these itself
    shared_dict_int_key_big         0.76x / 0.64x
    shared_dict_int_key_big_pinned  6.03x / 11.08x

So this gate holds two things, and they are separate checks because they fail
for separate reasons.

**The declared tables.** :data:`REQUEST_PATH_TABLES` names the module-level
tables a request reads, and each is warmed — driven through the code that fills
it — and then walked. A table is pinned WHOLE, which is three separate things
and three separate checks: the dictionary itself (reached by name before a key
is hashed), every key it STORES (reference-counted on the way to the
comparison), and every value (reference-counted on the way out). On top of
that, every key must be a ``str`` unless the row says otherwise. A table that
was keyed by a string and started being keyed by a tuple, or one whose store
path stopped pinning half of what it stores, regresses a measured scaling
result while staying perfectly correct, which is exactly the kind of regression
nothing else here would notice.

**The source scan.** A module on the scaling registry's per-request list may not
declare a module-level ``dict[tuple[...], ...]`` table without saying why. Two
reasons are admitted, on the line before or at the end of the annotation:
``# str-keyed-elsewhere: <why>`` for a table that is addressed by a string
somewhere that matters and holds tuples for another purpose, and
``# not-request-path: <why>`` for a table a request never reads. The marker is a
sentence in a diff, which is the point: the cost is invisible, so the decision
has to be written down.

Adding a table is one row in :data:`REQUEST_PATH_TABLES`: the module, the
attribute, an optional callable that fills it, and whether non-string keys are
admitted with a reason.

Reverting the fix fails this: make the compiled-SQL cache or the native-JSON
column cache tuple-keyed again and its row fails on key type AND the scan names
the declaration; drop the ``immortal(...)`` from where either stores its key or
its value and the matching pin row fails; declare the table without
``immortal({})`` and the first row fails; drop the marker from a ``dict[tuple``
in a hot module and the scan names the file and the line.
"""

import importlib
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from hyperdjango.auth.permissions import publish_org_generation
from hyperdjango.immortal import is_immortal

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from _scaling_required import REQUIRED_MODULES  # noqa: E402

_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Warm-ups — each drives the code that FILLS a table, so the walk below has
# something to walk. A table checked empty is a gate that asserts nothing.
# ---------------------------------------------------------------------------


def _warm_compiled_sql() -> None:
    from hyperdjango.expressions import Q
    from hyperdjango.mixins import TimestampMixin
    from hyperdjango.models import Field, Model

    class _StrKeyGateRow(TimestampMixin, Model):
        class Meta:
            table = "str_key_gate_row"

        id: int = Field(primary_key=True, auto=True)
        title: str = Field(max_length=80)
        score: int = Field(default=0)

    _StrKeyGateRow.objects.filter(score__gte=1).order_by("id").to_sql()
    _StrKeyGateRow.objects.filter(Q(score__lt=3) | Q(title="x")).limit(5).to_sql()
    _StrKeyGateRow.objects.values("id", "title").distinct().to_sql()
    _StrKeyGateRow.objects.filter(id=1).to_sql(
        kind="update", update_values={"score": 2}
    )
    _StrKeyGateRow.objects.filter(id=1).to_sql(kind="delete")
    _StrKeyGateRow.objects.filter(score__gte=1)._build_count()


def _warm_status_strings() -> None:
    from hyperdjango.telemetry.middleware import _status_str

    for code in (200, 404, 500):
        _status_str(code)


def _warm_method_labels() -> None:
    from hyperdjango.telemetry.middleware import _METHOD_LABEL

    assert _METHOD_LABEL.get("GET") == "GET"


def _warm_client_scripts() -> None:
    from hyperdjango.versioning import get_client_script

    for action in ("prompt", "reload", "warn", "ignore"):
        get_client_script(action, True)
        get_client_script(action, False)


def _warm_settings() -> None:
    from hyperdjango.conf import get_setting

    get_setting("APPEND_SLASH")
    get_setting("CACHE_KEY_PREFIX")


def _warm_renderer_singletons() -> None:
    from hyperdjango.rest import CSVRenderer, JSONRenderer, _renderer_instance

    for renderer_cls in (JSONRenderer, CSVRenderer):
        _renderer_instance(renderer_cls)


def _warm_native_columns_sql() -> None:
    """Drive the native-JSON column memo the way a list response drives it."""
    from hyperdjango.mixins import TimestampMixin
    from hyperdjango.models import Field, Model
    from hyperdjango.rest import ModelSerializer, ViewSet, _native_columns_sql

    class _StrKeyGateBook(TimestampMixin, Model):
        class Meta:
            table = "str_key_gate_book"

        id: int = Field(primary_key=True, auto=True)
        title: str = Field(max_length=80)
        pages: int = Field(default=0)

    class _StrKeyGateBookSerializer(ModelSerializer):
        class Meta:
            model = _StrKeyGateBook
            fields = ("id", "title", "pages")

    class _StrKeyGateBookViewSet(ViewSet):
        model = _StrKeyGateBook
        serializer_class = _StrKeyGateBookSerializer

    _native_columns_sql(_StrKeyGateBookViewSet())


@dataclass(frozen=True, slots=True)
class SharedTable:
    """One module-level table a request path reads, and how to fill it."""

    module: str
    attribute: str
    why: str
    warm: Callable[[], None] | None = None
    #: A reason non-string keys are admitted for THIS table. Empty means the
    #: keys must all be strings. The immortality requirement is not waivable:
    #: it is what decides whether the read scales.
    non_str_keys_because: str = ""
    #: Keys this table holds that the platform did not put there and cannot pin
    #: — none today; the field exists so a future row can be honest rather than
    #: quietly dropped from the list.
    exempt_keys: frozenset[object] = field(default_factory=frozenset)


def _warm_org_generations() -> None:
    publish_org_generation(4_000_000_001, 7)


REQUEST_PATH_TABLES: tuple[SharedTable, ...] = (
    SharedTable(
        module="hyperdjango.auth.permissions",
        attribute="_org_generations",
        why=(
            "read once per organization a session carries, on every request "
            "that session makes"
        ),
        warm=_warm_org_generations,
        non_str_keys_because=(
            "the session hands each organization's id over as the int its "
            "JSON decoded to, and a string key would be one allocation per "
            "entry per request; every key and value is pinned on insert"
        ),
    ),
    SharedTable(
        module="hyperdjango.query",
        attribute="_compiled_sql_cache",
        why="read on every ORM SELECT, UPDATE and DELETE that reaches PostgreSQL",
        warm=_warm_compiled_sql,
    ),
    SharedTable(
        module="hyperdjango.query",
        attribute="_compiled_count_cache",
        why="read on every ORM COUNT",
        warm=_warm_compiled_sql,
    ),
    SharedTable(
        module="hyperdjango.telemetry.middleware",
        attribute="_STATUS_STR_CACHE",
        why="read once per request to label the HTTP counter vector",
        warm=_warm_status_strings,
        non_str_keys_because=(
            "the caller holds an HTTP status as an int and converting it to a "
            "string first is the allocation this table exists to avoid; the "
            "keys are a closed set fixed at import, and pinned"
        ),
    ),
    SharedTable(
        module="hyperdjango.telemetry.middleware",
        attribute="_METHOD_LABEL",
        why="read once per request to bound the method label's cardinality",
        warm=_warm_method_labels,
    ),
    SharedTable(
        module="hyperdjango.versioning",
        attribute="_script_cache",
        why="read on every HTML response the version middleware injects into",
        warm=_warm_client_scripts,
    ),
    SharedTable(
        module="hyperdjango.conf",
        attribute="DEFAULTS",
        why="get_setting reads it several times per request",
        warm=_warm_settings,
    ),
    SharedTable(
        module="hyperdjango.rest",
        attribute="_NATIVE_COLUMNS_SQL_CACHE",
        why="read on every native-JSON list response",
        warm=_warm_native_columns_sql,
    ),
    SharedTable(
        module="hyperdjango.rest",
        attribute="_RENDERER_SINGLETONS",
        why="read once per renderer class per content negotiation",
        warm=_warm_renderer_singletons,
        non_str_keys_because=(
            "the caller holds the renderer CLASS, so the probe key is the "
            "stored object itself and the lookup lands on the identity fast "
            "path; a string key would have to be built per negotiation, which "
            "is the allocation this memo exists to avoid. The keys are a "
            "closed set — the renderer classes an application declares — and "
            "each is pinned on insert with its class dict"
        ),
    ),
)


def _table(row: SharedTable) -> dict[object, object]:
    module = importlib.import_module(row.module)
    # dynamic-attr: the row under test IS a module name and an attribute name
    # read from data, which is what makes adding a table one line. There is no
    # static spelling of "every entry in this list".
    return getattr(module, row.attribute)


@pytest.mark.parametrize("row", REQUEST_PATH_TABLES, ids=lambda r: r.attribute)
def test_table_is_populated(row: SharedTable) -> None:
    """A gate over an empty table asserts nothing at all."""
    if row.warm is not None:
        row.warm()
    assert _table(row), (
        f"{row.module}.{row.attribute} is empty after its warm-up, so the "
        f"checks below assert nothing. Fix the warm-up in this file — do not "
        f"remove the row."
    )


@pytest.mark.parametrize("row", REQUEST_PATH_TABLES, ids=lambda r: r.attribute)
def test_the_table_itself_is_pinned(row: SharedTable) -> None:
    """A table is pinned WHOLE: the dictionary is the first third of that."""
    assert is_immortal(_table(row)), (
        f"{row.module}.{row.attribute} is not immortal. It is {row.why}, and "
        f"reaching it by name takes a reference count every request thread "
        f"shares before any key is even hashed. Pin it where it is created — "
        f"`_TABLE: dict[str, X] = immortal({{}})`."
    )


@pytest.mark.parametrize("row", REQUEST_PATH_TABLES, ids=lambda r: r.attribute)
def test_keys_are_strings(row: SharedTable) -> None:
    if row.warm is not None:
        row.warm()
    if row.non_str_keys_because:
        pytest.skip(
            f"{row.attribute} admits non-string keys: {row.non_str_keys_because}"
        )
    offenders = sorted(
        {type(key).__name__ for key in _table(row) if not isinstance(key, str)}
    )
    assert not offenders, (
        f"{row.module}.{row.attribute} holds keys of type {offenders}. It is "
        f"{row.why}, and a table whose keys are all strings is read through "
        f"CPython's specialised lookup while one holding anything else is not. "
        f"Make the key a string, or give the row a non_str_keys_because "
        f"saying why the other type is the right one here."
    )


@pytest.mark.parametrize("row", REQUEST_PATH_TABLES, ids=lambda r: r.attribute)
def test_stored_keys_are_immortal(row: SharedTable) -> None:
    if row.warm is not None:
        row.warm()
    ordinary = [
        key
        for key in _table(row)
        if key not in row.exempt_keys and not is_immortal(key)
    ]
    assert not ordinary, (
        f"{row.module}.{row.attribute} stores {len(ordinary)} key(s) that are "
        f"not immortal, the first being {ordinary[0]!r}. It is {row.why}, and "
        f"a lookup reference-counts the key the table STORES on the way to "
        f"comparing it — a write to one cache line from every request thread. "
        f"Pin the key where it is stored, the way the value is pinned."
    )


@pytest.mark.parametrize("row", REQUEST_PATH_TABLES, ids=lambda r: r.attribute)
def test_stored_values_are_immortal(row: SharedTable) -> None:
    """The last third: what the lookup HANDS BACK.

    A hit takes a reference on the value on its way out of the table, so a
    pinned dictionary with pinned keys and ordinary values still puts one
    contended write on the path per read.
    """
    if row.warm is not None:
        row.warm()
    ordinary = [value for value in _table(row).values() if not is_immortal(value)]
    assert not ordinary, (
        f"{row.module}.{row.attribute} stores {len(ordinary)} value(s) that "
        f"are not immortal, the first being {ordinary[0]!r}. It is {row.why}, "
        f"and the read hands that object back — one reference count per hit, "
        f"shared by every request thread. Pin the value where it is stored."
    )


def test_an_ordinary_object_is_not_immortal() -> None:
    """The reader distinguishes; it does not answer True for everything.

    Without this, a broken ``is_immortal`` that always answered True would make
    every row above pass while asserting nothing.
    """
    assert is_immortal("".join(["not", "-interned-", "at-all"])) is False


# ---------------------------------------------------------------------------
# The source scan
# ---------------------------------------------------------------------------


#: The modules a request runs through, taken from the scaling registry's own
#: list so the two cannot drift apart.
def _hot_modules() -> tuple[str, ...]:
    return REQUIRED_MODULES


#: A module-level (unindented) annotation declaring a tuple-keyed dict.
_TUPLE_KEYED = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\s*:\s*dict\[\s*tuple\[")

_MARKERS = ("# str-keyed-elsewhere:", "# not-request-path:")

#: Declarations this scan has found and that the package owning the file has to
#: close — a file being rewritten by another package in the same round, where
#: the marker cannot be added here without colliding with it. EMPTY, and the
#: intended state: every hot module is scanned. An entry needs the reason it is
#: an entry rather than a fix, and removing one is the follow-up.
DEFERRED: tuple[tuple[str, str], ...] = ()
_DEFERRED_MODULES = frozenset(module for module, _ in DEFERRED)


@dataclass(frozen=True, slots=True)
class TupleKeyedDeclaration:
    module: str
    line_number: int
    text: str


def _unmarked_tuple_keyed_tables() -> list[TupleKeyedDeclaration]:
    found: list[TupleKeyedDeclaration] = []
    for relative in _hot_modules():
        if relative in _DEFERRED_MODULES:
            continue
        path = _ROOT / relative
        if not path.is_file():
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            if not _TUPLE_KEYED.match(line):
                continue
            previous = lines[index - 1].strip() if index else ""
            if any(
                marker in line or previous.startswith(marker) for marker in _MARKERS
            ):
                continue
            found.append(
                TupleKeyedDeclaration(
                    module=relative, line_number=index + 1, text=line.strip()
                )
            )
    return found


def test_the_hot_module_list_is_not_empty() -> None:
    modules = _hot_modules()
    assert modules, (
        "the scaling registry's REQUIRED_MODULES is empty, so the scan below "
        "reads nothing."
    )


def test_no_unexplained_tuple_keyed_table_in_a_hot_module() -> None:
    offenders = _unmarked_tuple_keyed_tables()
    listing = "\n".join(f"  {d.module}:{d.line_number}  {d.text}" for d in offenders)
    assert not offenders, (
        "a module on the per-request path declares a module-level "
        "tuple-keyed table without saying why:\n"
        f"{listing}\n\n"
        "A shared table read per request should be keyed by a string, and the "
        "key it stores must be pinned. If this one is right as it is, put "
        "`# str-keyed-elsewhere: <why>` or `# not-request-path: <why>` on the "
        "line before it or at the end of it, and add it to "
        "REQUEST_PATH_TABLES in this file if a request does read it."
    )


def test_every_deferral_names_a_real_module_and_a_reason() -> None:
    """A deferral that names nothing is a hole rather than a debt."""
    for module, reason in DEFERRED:
        assert (_ROOT / module).is_file(), (
            f"{module} is deferred by this gate but does not exist. Delete the "
            f"entry — the scan covers the file again the moment it is gone."
        )
        assert len(reason) > 40, (
            f"the deferral for {module} does not say why. A skipped module "
            f"needs a sentence a reader can act on."
        )


def test_the_scan_would_notice() -> None:
    """The pattern matches the shape it is looking for, and the markers clear it.

    Without this, a regex that matched nothing would make the scan above pass
    over a module full of tuple-keyed tables.
    """
    assert _TUPLE_KEYED.match("_cache: dict[tuple[str, int], str] = {}")
    assert _TUPLE_KEYED.match("_cache : dict[ tuple[str], str] = {}")
    assert not _TUPLE_KEYED.match("    _cache: dict[tuple[str, int], str] = {}")
    assert not _TUPLE_KEYED.match("_cache: dict[str, tuple[int, int]] = {}")
